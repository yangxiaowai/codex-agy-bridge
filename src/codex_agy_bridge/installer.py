"""Idempotent, backup-first installer, uninstaller, and diagnostics for codex-agy-bridge.

Design guardrails:
- Never modifies Antigravity's ~/.gemini/config/config.json (guides user via Plugins UI).
- Always creates timestamped backups before updating ~/.codex/hooks.json or ~/.codex/config.toml.
- Preserves all unrelated user hooks and TOML settings.
- Sets Interrupt hook timeout to 3s to match Codex CLI 0.175.0 clamping with zero warnings.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import APP_NAME, __version__
from .config import BridgeConfig
from .daemon import DaemonClient, _find_ui_html, compute_code_fingerprint
from .locks import is_pid_alive

TOML_BEGIN = "# >>> codex-agy-bridge managed block >>>"
TOML_END = "# <<< codex-agy-bridge managed block <<<"
HOOK_MARKER = "codex-agy-bridge"


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _timestamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def _backup_file(path: Path, max_backups: int = 1) -> Optional[Path]:
    if not path.exists():
        return None
    backup = path.with_name(f"{path.name}.bak-{APP_NAME}-{_timestamp()}")
    shutil.copy2(path, backup)
    # Prune redundant older bridge backups for the same file so ~/.codex stays clutter-free
    if max_backups > 0 and path.parent.is_dir():
        existing_baks = sorted(
            path.parent.glob(f"{path.name}.bak-{APP_NAME}-*"),
            key=lambda p: p.stat().st_mtime_ns if p.exists() else 0,
            reverse=True,
        )
        for old_bak in existing_baks[max_backups:]:
            try:
                old_bak.unlink()
            except OSError:
                pass
    return backup


def _sync_dir_in_place(src_dir: Path, dst_dir: Path) -> None:
    """Sync directory contents while preserving existing directory inodes (keeps Sidecar cwd valid)."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    skip_names = {"__pycache__", ".DS_Store"}
    src_entries = {p.name: p for p in src_dir.iterdir() if p.name not in skip_names and not p.name.endswith(".pyc")}

    for existing in list(dst_dir.iterdir()):
        if existing.name not in src_entries:
            if existing.is_dir() and not existing.is_symlink():
                shutil.rmtree(existing)
            else:
                existing.unlink()

    for name, sp in src_entries.items():
        dp = dst_dir / name
        if sp.is_dir() and not sp.is_symlink():
            if dp.exists() and (dp.is_symlink() or not dp.is_dir()):
                dp.unlink()
            _sync_dir_in_place(sp, dp)
        else:
            if dp.is_dir() and not dp.is_symlink():
                shutil.rmtree(dp)
            shutil.copy2(sp, dp)


def _copy_plugin_tree(src: Path, dst: Path) -> None:
    """Copy only runtime plugin assets while preserving Sidecar working-directory inodes."""
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    dst.mkdir(parents=True, exist_ok=True)

    keep_files = ("plugin.json", "mcp_config.json", "hooks.json", "README.md", "LICENSE")
    keep_dirs = ("src", "bin", "ui", "rules", "skills", "sidecars", "assets")
    allowed_top = set(keep_files) | set(keep_dirs)

    for existing in list(dst.iterdir()):
        if existing.name not in allowed_top:
            if existing.is_dir() and not existing.is_symlink():
                shutil.rmtree(existing)
            else:
                existing.unlink()

    for fname in keep_files:
        s = src / fname
        if s.is_file():
            shutil.copy2(s, dst / fname)

    for dname in keep_dirs:
        s = src / dname
        if s.is_dir():
            _sync_dir_in_place(s, dst / dname)


def reload_running_daemon(
    config: BridgeConfig,
    expected_pkg_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Gracefully reload any running BridgeDaemon so newly installed plugin code takes effect immediately."""
    client = DaemonClient(config)
    info = client._load_runtime()
    if not info:
        return {"reloaded": False, "reason": "daemon_not_running"}

    old_pid = int(info.get("pid") or 0)
    target_fp = compute_code_fingerprint(expected_pkg_dir)
    if info.get("code_fingerprint") and info.get("code_fingerprint") == target_fp:
        return {"reloaded": False, "reason": "already_up_to_date", "pid": old_pid, "code_fingerprint": target_fp}

    res = client.request("POST", "/api/reload", body={}, timeout=2.0)
    if res and res.get("reloading"):
        return {"reloaded": True, "via": "api_reload", "old_pid": old_pid, "target_fingerprint": target_fp}

    # Older pre-0.2.1 daemons lack /api/reload: send SIGTERM so BridgeDaemon stops cleanly
    # and Antigravity Sidecar (restart_policy="always") immediately respawns the fresh binary.
    if old_pid > 0 and is_pid_alive(old_pid):
        try:
            os.kill(old_pid, signal.SIGTERM)
            for _ in range(15):
                time.sleep(0.1)
                if not is_pid_alive(old_pid):
                    break
            return {"reloaded": True, "via": "sigterm_sidecar_respawn", "old_pid": old_pid, "target_fingerprint": target_fp}
        except OSError as exc:
            return {"reloaded": False, "reason": str(exc), "old_pid": old_pid}
    return {"reloaded": False, "reason": "no_live_pid"}


def install_antigravity_plugin(
    config: BridgeConfig,
    source_root: Optional[Path] = None,
    dev_symlink: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    src = (source_root or repo_root()).resolve()
    plugins_dir = config.agy_config_home / "plugins"
    target = plugins_dir / APP_NAME

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "mode": "symlink" if dev_symlink else "copy",
            "source": str(src),
            "target": str(target),
        }

    plugins_dir.mkdir(parents=True, exist_ok=True)
    if dev_symlink:
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        os.symlink(str(src), str(target))
    else:
        _copy_plugin_tree(src, target)

    installed_pkg = (src if dev_symlink else target) / "src" / "codex_agy_bridge"
    daemon_reload = reload_running_daemon(config, expected_pkg_dir=installed_pkg)

    return {
        "ok": True,
        "mode": "symlink" if dev_symlink else "copy",
        "target": str(target),
        "daemon_reload": daemon_reload,
        "note": (
            "Antigravity discovers ~/.gemini/config/plugins/codex-agy-bridge automatically. "
            "Open Plugins > Installed in Antigravity App to verify the plugin & Sidecar are enabled."
        ),
    }


def _build_codex_hook_entries(hook_bin: Path, python_exe: str) -> Dict[str, List[Dict[str, Any]]]:
    cmd_base = f'"{python_exe}" "{hook_bin}"'
    return {
        "SessionStart": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{cmd_base} --event SessionStart",
                        "timeout": 10,
                    }
                ]
            }
        ],
        "UserPromptSubmit": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{cmd_base} --event UserPromptSubmit",
                        "timeout": 10,
                        "statusMessage": "Session Bridge: checking lock & syncing peer context...",
                    }
                ]
            }
        ],
        "Stop": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{cmd_base} --event Stop",
                        "timeout": 10,
                    }
                ]
            }
        ],
        "Interrupt": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{cmd_base} --event Interrupt",
                        "timeout": 3,
                    }
                ]
            }
        ],
    }


def _is_our_hook_group(group: Any) -> bool:
    if not isinstance(group, dict):
        return False
    for h in group.get("hooks", []):
        if isinstance(h, dict) and HOOK_MARKER in str(h.get("command", "")):
            return True
    return False


def install_codex_integration(
    config: BridgeConfig,
    install_root: Optional[Path] = None,
    python_exe: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    root = (install_root or repo_root()).resolve()
    py = python_exe or "/usr/bin/python3"
    if not os.path.isfile(py):
        py = sys.executable
    hook_bin = root / "bin" / "hook-codex"
    mcp_bin = root / "bin" / "bridge-mcp"

    hooks_path = config.codex_home / "hooks.json"
    toml_path = config.codex_home / "config.toml"

    # 1. Prepare merged hooks.json
    existing_hooks_doc: Dict[str, Any] = {"hooks": {}}
    if hooks_path.is_file():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_hooks_doc = loaded
        except json.JSONDecodeError:
            pass
    hooks_map = existing_hooks_doc.setdefault("hooks", {})
    if not isinstance(hooks_map, dict):
        hooks_map = {}
        existing_hooks_doc["hooks"] = hooks_map

    desired = _build_codex_hook_entries(hook_bin, py)
    for event_name, groups in desired.items():
        current_groups = hooks_map.get(event_name)
        if not isinstance(current_groups, list):
            current_groups = []
        cleaned = [g for g in current_groups if not _is_our_hook_group(g)]
        cleaned.extend(groups)
        hooks_map[event_name] = cleaned

    # 2. Prepare managed block in ~/.codex/config.toml
    managed_block = "\n".join(
        [
            TOML_BEGIN,
            "[mcp_servers.codex_agy_bridge]",
            f'command = "{py}"',
            f'args = ["{mcp_bin}"]',
            f'env = {{ CODEX_AGY_BRIDGE_HOME = "{config.bridge_home}" }}',
            TOML_END,
        ]
    )
    current_toml = toml_path.read_text(encoding="utf-8") if toml_path.is_file() else ""
    block_re = re.compile(
        re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END),
        re.DOTALL,
    )
    if block_re.search(current_toml):
        new_toml = block_re.sub(managed_block, current_toml)
    else:
        sep = "\n\n" if current_toml and not current_toml.endswith("\n\n") else ("\n" if current_toml and not current_toml.endswith("\n") else "")
        new_toml = current_toml + sep + managed_block + "\n"

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "hooks_path": str(hooks_path),
            "toml_path": str(toml_path),
            "hooks_preview": existing_hooks_doc,
            "toml_block": managed_block,
        }

    config.codex_home.mkdir(parents=True, exist_ok=True)
    new_hooks_txt = json.dumps(existing_hooks_doc, indent=2, ensure_ascii=False) + "\n"
    old_hooks_txt = hooks_path.read_text(encoding="utf-8") if hooks_path.is_file() else None
    hooks_bak: Optional[Path] = None
    if old_hooks_txt != new_hooks_txt:
        hooks_bak = _backup_file(hooks_path)
        hooks_path.write_text(new_hooks_txt, encoding="utf-8")

    toml_bak: Optional[Path] = None
    if current_toml != new_toml:
        toml_bak = _backup_file(toml_path)
        toml_path.write_text(new_toml, encoding="utf-8")

    return {
        "ok": True,
        "hooks_path": str(hooks_path),
        "hooks_backup": str(hooks_bak) if hooks_bak else None,
        "toml_path": str(toml_path),
        "toml_backup": str(toml_bak) if toml_bak else None,
        "note": (
            "Codex hooks registered. On your next Codex launch, approve the "
            "'Hooks need review' prompt once to trust codex-agy-bridge hooks."
        ),
    }


def uninstall_all(
    config: BridgeConfig,
    purge_data: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    actions: List[str] = []
    plugin_target = config.agy_config_home / "plugins" / APP_NAME
    if plugin_target.is_symlink() or plugin_target.exists():
        actions.append(f"remove {plugin_target}")
        if not dry_run:
            if plugin_target.is_symlink() or plugin_target.is_file():
                plugin_target.unlink()
            else:
                shutil.rmtree(plugin_target)

    hooks_path = config.codex_home / "hooks.json"
    if hooks_path.is_file():
        try:
            doc = json.loads(hooks_path.read_text(encoding="utf-8"))
            hooks_map = doc.get("hooks") if isinstance(doc, dict) else None
            if isinstance(hooks_map, dict):
                changed = False
                for ev in list(hooks_map.keys()):
                    if isinstance(hooks_map[ev], list):
                        filtered = [g for g in hooks_map[ev] if not _is_our_hook_group(g)]
                        if len(filtered) != len(hooks_map[ev]):
                            changed = True
                            if filtered:
                                hooks_map[ev] = filtered
                            else:
                                del hooks_map[ev]
                if changed:
                    actions.append(f"clean hooks in {hooks_path}")
                    if not dry_run:
                        _backup_file(hooks_path)
                        hooks_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            pass

    toml_path = config.codex_home / "config.toml"
    if toml_path.is_file():
        txt = toml_path.read_text(encoding="utf-8")
        block_re = re.compile(
            r"\n*" + re.escape(TOML_BEGIN) + r".*?" + re.escape(TOML_END) + r"\n*",
            re.DOTALL,
        )
        if block_re.search(txt):
            actions.append(f"remove managed block from {toml_path}")
            if not dry_run:
                _backup_file(toml_path)
                cleaned = block_re.sub("\n", txt).strip() + "\n"
                toml_path.write_text(cleaned, encoding="utf-8")

    if purge_data and config.bridge_home.exists():
        actions.append(f"purge {config.bridge_home}")
        if not dry_run:
            shutil.rmtree(config.bridge_home)

    return {"ok": True, "dry_run": dry_run, "actions": actions}


def run_doctor(config: BridgeConfig) -> Dict[str, Any]:
    daemon_health = DaemonClient(config).request("GET", "/api/health", timeout=1.5)
    ui_html = _find_ui_html()
    agy_plugin_dir = config.agy_config_home / "plugins" / APP_NAME
    codex_hooks = config.codex_home / "hooks.json"
    codex_hooks_installed = False
    if codex_hooks.is_file():
        try:
            codex_hooks_installed = HOOK_MARKER in codex_hooks.read_text(encoding="utf-8")
        except OSError:
            pass

    codex_toml = config.codex_home / "config.toml"
    codex_mcp_installed = False
    if codex_toml.is_file():
        try:
            codex_mcp_installed = TOML_BEGIN in codex_toml.read_text(encoding="utf-8")
        except OSError:
            pass

    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "bridge_home": str(config.bridge_home),
        "db_exists": config.db_path.is_file(),
        "ui_bundle": str(ui_html) if ui_html else None,
        "codex": {
            "home": str(config.codex_home),
            "binary": config.codex_bin,
            "state_db_readable": config.codex_state_db.is_file(),
            "history_db_readable": config.codex_history_db.is_file(),
            "hooks_registered": codex_hooks_installed,
            "mcp_registered": codex_mcp_installed,
        },
        "antigravity": {
            "home": str(config.agy_home),
            "agentapi": config.agentapi_bin,
            "summaries_db_readable": config.agy_summaries_db.is_file(),
            "plugin_installed": agy_plugin_dir.exists() or agy_plugin_dir.is_symlink(),
            "plugin_path": str(agy_plugin_dir),
        },
        "daemon": {
            "online": bool(daemon_health),
            "info": daemon_health,
        },
    }
