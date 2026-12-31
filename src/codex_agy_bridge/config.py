"""Configuration, device identity, remote sync settings, and Git repo fingerprinting."""

from __future__ import annotations

import base64
import json
import os
import platform
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

_GIT_CONTEXT_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_GIT_CONTEXT_LOCK = threading.Lock()


def clear_git_context_cache() -> None:
    """Clear the in-process Git metadata TTL cache."""
    with _GIT_CONTEXT_LOCK:
        _GIT_CONTEXT_CACHE.clear()


def _expand(path_str: str) -> Path:
    return Path(os.path.expanduser(path_str)).resolve()


def normalize_workspace_path(raw: Optional[str]) -> str:
    """Normalize a local path or file:// URI into a canonical POSIX path."""
    if not raw:
        return ""
    value = raw.strip()
    if value.startswith("file://"):
        parsed = urllib.parse.urlparse(value)
        value = urllib.parse.unquote(parsed.path)
    if len(value) > 1 and value.endswith("/"):
        value = value.rstrip("/")
    try:
        p = Path(os.path.expanduser(value))
        if p.exists():
            return str(p.resolve())
        return os.path.normpath(str(p))
    except OSError:
        return value


def normalize_git_remote(url: str) -> str:
    """Normalize SSH/HTTPS Git remote URLs into a portable cross-machine repo fingerprint."""
    u = (url or "").strip()
    if not u:
        return ""
    if u.endswith(".git"):
        u = u[:-4]
    # git@github.com:org/repo -> github.com/org/repo
    if "@" in u and ":" in u and not u.startswith(("http://", "https://", "ssh://")):
        after_at = u.split("@", 1)[1]
        host, path = after_at.split(":", 1)
        return f"{host}/{path.lstrip('/')}".lower()
    parsed = urllib.parse.urlparse(u)
    if parsed.hostname:
        return f"{parsed.hostname}/{parsed.path.lstrip('/')}".lower()
    return u.lower()


def detect_git_context(
    workspace_path: str,
    use_cache: bool = True,
    ttl_sec: float = 45.0,
) -> Dict[str, Any]:
    """Best-effort fast Git metadata probe (branch, head SHA, dirty count, repo fingerprint)."""
    norm = normalize_workspace_path(workspace_path)
    empty = {"repo_fingerprint": "", "git_branch": "", "git_sha": "", "git_dirty": 0}
    if not norm or not os.path.isdir(norm):
        return dict(empty)

    now_mono = time.monotonic()
    if use_cache and ttl_sec > 0:
        with _GIT_CONTEXT_LOCK:
            cached = _GIT_CONTEXT_CACHE.get(norm)
            if cached is not None and (now_mono - cached[0]) < ttl_sec:
                return dict(cached[1])

    def _git(*args: str) -> str:
        try:
            proc = subprocess.run(
                ["git", "-C", norm, *args],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except Exception:
            return ""

    top = _git("rev-parse", "--show-toplevel")
    if not top:
        if use_cache and ttl_sec > 0:
            with _GIT_CONTEXT_LOCK:
                _GIT_CONTEXT_CACHE[norm] = (now_mono, dict(empty))
        return dict(empty)

    remote = _git("config", "--get", "remote.origin.url")
    fingerprint = normalize_git_remote(remote)
    if not fingerprint:
        root_commit = _git("rev-list", "--max-parents=0", "HEAD")
        if root_commit:
            fingerprint = f"git-root:{root_commit.splitlines()[0][:16]}"
        else:
            fingerprint = f"dir:{os.path.basename(top)}"

    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    sha = _git("rev-parse", "--short=8", "HEAD")
    porcelain = _git("status", "--porcelain")
    dirty = len([ln for ln in porcelain.splitlines() if ln.strip()]) if porcelain else 0
    result = {
        "repo_fingerprint": fingerprint,
        "git_branch": branch,
        "git_sha": sha,
        "git_dirty": dirty,
    }
    if use_cache and ttl_sec > 0:
        with _GIT_CONTEXT_LOCK:
            _GIT_CONTEXT_CACHE[norm] = (now_mono, dict(result))
    return result


def find_executable(
    names: tuple[str, ...],
    extra_dirs: tuple[str, ...] = (),
    env_override: Optional[str] = None,
) -> Optional[str]:
    """Locate an executable even under restricted GUI/Sidecar PATH."""
    if env_override:
        override = os.environ.get(env_override, "").strip()
        if override and os.path.isfile(override) and os.access(override, os.X_OK):
            return override

    for name in names:
        found = shutil.which(name)
        if found:
            return found

    search_dirs = list(extra_dirs) + [
        os.path.expanduser("~/.local/bin"),
        os.path.expanduser("~/.gemini/antigravity/bin"),
        os.path.expanduser("~/.gemini/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/Applications/Antigravity.app/Contents/Resources/bin",
    ]
    for directory in search_dirs:
        if not directory or not os.path.isdir(directory):
            continue
        for name in names:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


@dataclass
class RemoteSyncConfig:
    """Cross-device sync configuration stored in ~/.codex-agy-bridge/remote.json."""

    mode: str = "standalone"  # "standalone" | "hub" | "spoke"
    hub_host: str = "127.0.0.1"
    hub_port: int = 7788
    hub_url: str = ""
    sync_token: str = ""
    ssh_host: str = ""
    sync_dir: str = ""  # Optional iCloud / Syncthing folder for append-only JSONL sync
    sync_interval_sec: float = 5.0
    offline_lock_policy: str = "local_fallback"  # "local_fallback" | "fail_closed"
    mirror_codex_native: bool = True
    agy_live_push: bool = True
    agy_live_push_mode: str = "initial_only"  # "initial_only" (0 blue dots on updates) | "always" | "off"
    auto_sync: bool = False
    auto_sync_interval_sec: float = 20.0
    auto_sync_max_projects: int = 12
    auto_sync_max_per_project: int = 15
    auto_sync_recent_hours: float = 24.0
    auto_sync_only_shared_projects: bool = True
    pointer_only_events: bool = True
    codex_sections_enabled: bool = False
    agy_group_ids: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "hub_host": self.hub_host,
            "hub_port": self.hub_port,
            "hub_url": self.hub_url,
            "sync_token": self.sync_token,
            "ssh_host": self.ssh_host,
            "sync_dir": self.sync_dir,
            "sync_interval_sec": self.sync_interval_sec,
            "offline_lock_policy": self.offline_lock_policy,
            "mirror_codex_native": self.mirror_codex_native,
            "agy_live_push": self.agy_live_push,
            "agy_live_push_mode": self.agy_live_push_mode,
            "auto_sync": self.auto_sync,
            "auto_sync_interval_sec": self.auto_sync_interval_sec,
            "auto_sync_max_projects": self.auto_sync_max_projects,
            "auto_sync_max_per_project": self.auto_sync_max_per_project,
            "auto_sync_recent_hours": self.auto_sync_recent_hours,
            "auto_sync_only_shared_projects": self.auto_sync_only_shared_projects,
            "pointer_only_events": self.pointer_only_events,
            "codex_sections_enabled": self.codex_sections_enabled,
            "agy_group_ids": dict(self.agy_group_ids or {}),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RemoteSyncConfig":
        raw_groups = data.get("agy_group_ids")
        groups = {str(k): str(v) for k, v in raw_groups.items() if v} if isinstance(raw_groups, dict) else {}
        live_push_bool = bool(data.get("agy_live_push", True))
        raw_mode = str(data.get("agy_live_push_mode") or "").strip().lower()
        if raw_mode not in ("initial_only", "always", "off"):
            raw_mode = "initial_only" if live_push_bool else "off"
        return cls(
            mode=str(data.get("mode") or "standalone"),
            hub_host=str(data.get("hub_host") or "127.0.0.1"),
            hub_port=int(data.get("hub_port") or 7788),
            hub_url=str(data.get("hub_url") or "").rstrip("/"),
            sync_token=str(data.get("sync_token") or ""),
            ssh_host=str(data.get("ssh_host") or ""),
            sync_dir=str(data.get("sync_dir") or ""),
            sync_interval_sec=float(data.get("sync_interval_sec") or 5.0),
            offline_lock_policy=str(data.get("offline_lock_policy") or "local_fallback"),
            mirror_codex_native=bool(data.get("mirror_codex_native", True)),
            agy_live_push=raw_mode != "off",
            agy_live_push_mode=raw_mode,
            auto_sync=bool(data.get("auto_sync", False)),
            auto_sync_interval_sec=max(5.0, float(data.get("auto_sync_interval_sec") or 20.0)),
            auto_sync_max_projects=max(1, int(data.get("auto_sync_max_projects") or 12)),
            auto_sync_max_per_project=max(1, int(data.get("auto_sync_max_per_project") or 15)),
            auto_sync_recent_hours=max(0.0, float(data.get("auto_sync_recent_hours", 24.0))),
            auto_sync_only_shared_projects=bool(data.get("auto_sync_only_shared_projects", True)),
            pointer_only_events=bool(data.get("pointer_only_events", True)),
            codex_sections_enabled=bool(data.get("codex_sections_enabled", False)),
            agy_group_ids=groups,
        )


@dataclass
class BridgeConfig:
    """Resolved runtime configuration, device identity, and storage paths."""

    bridge_home: Path = field(
        default_factory=lambda: _expand(
            os.environ.get("CODEX_AGY_BRIDGE_HOME", "~/.codex-agy-bridge")
        )
    )
    codex_home: Path = field(
        default_factory=lambda: _expand(os.environ.get("CODEX_HOME", "~/.codex"))
    )
    agy_home: Path = field(
        default_factory=lambda: _expand(
            os.environ.get("ANTIGRAVITY_HOME", "~/.gemini/antigravity")
        )
    )
    agy_config_home: Path = field(
        default_factory=lambda: _expand(
            os.environ.get("ANTIGRAVITY_CONFIG_HOME", "~/.gemini/config")
        )
    )
    lease_ttl_ms: int = field(
        default_factory=lambda: int(
            os.environ.get("CODEX_AGY_BRIDGE_LEASE_TTL_MS", "300000")
        )
    )
    sync_char_budget: int = field(
        default_factory=lambda: int(
            os.environ.get("CODEX_AGY_BRIDGE_SYNC_BUDGET", "48000")
        )
    )
    daemon_port: int = field(
        default_factory=lambda: int(os.environ.get("CODEX_AGY_BRIDGE_PORT", "0"))
    )
    codex_bin: Optional[str] = field(
        default_factory=lambda: find_executable(
            ("codex",), env_override="CODEX_AGY_BRIDGE_CODEX_BIN"
        )
    )
    agentapi_bin: Optional[str] = field(
        default_factory=lambda: find_executable(
            ("agentapi",),
            extra_dirs=(
                os.path.expanduser("~/.gemini/antigravity/bin"),
                os.path.expanduser("~/.gemini/antigravity-ide/bin"),
                os.path.expanduser("~/.gemini/antigravity-cli/bin"),
            ),
            env_override="CODEX_AGY_BRIDGE_AGENTAPI_BIN",
        )
    )
    device_id_override: Optional[str] = None
    device_name_override: Optional[str] = None
    mirror_codex_native_override: Optional[bool] = None
    agy_live_push_override: Optional[bool] = None
    auto_sync_override: Optional[bool] = None
    pointer_only_events_override: Optional[bool] = None

    @property
    def pointer_only_events(self) -> bool:
        """When True (default), local events store only lightweight raw_ref pointers in bridge.sqlite."""
        if self.pointer_only_events_override is not None:
            return self.pointer_only_events_override
        env_val = os.environ.get("CODEX_AGY_BRIDGE_POINTER_ONLY", "").strip().lower()
        if env_val in ("0", "false", "no", "off"):
            return False
        if env_val in ("1", "true", "yes", "on"):
            return True
        return self.load_remote_config().pointer_only_events

    @property
    def auto_sync_enabled(self) -> bool:
        if self.auto_sync_override is not None:
            return self.auto_sync_override
        env_val = os.environ.get("CODEX_AGY_BRIDGE_AUTO_SYNC", "").strip().lower()
        if env_val in ("1", "true", "yes", "on"):
            return True
        if env_val in ("0", "false", "no", "off"):
            return False
        return self.load_remote_config().auto_sync

    @property
    def mirror_codex_native(self) -> bool:
        if self.mirror_codex_native_override is not None:
            return self.mirror_codex_native_override
        env_val = os.environ.get("CODEX_AGY_BRIDGE_MIRROR_CODEX", "").strip().lower()
        if env_val in ("0", "false", "no", "off"):
            return False
        if env_val in ("1", "true", "yes", "on"):
            return True
        return self.load_remote_config().mirror_codex_native

    @property
    def agy_live_push_mode(self) -> str:
        """Antigravity hydration policy: 'initial_only' (0 blue dots on updates), 'always', or 'off'."""
        if self.agy_live_push_override is True:
            return "always"
        if self.agy_live_push_override is False:
            return "off"
        env_mode = os.environ.get("CODEX_AGY_BRIDGE_AGY_LIVE_PUSH_MODE", "").strip().lower()
        if env_mode in ("initial_only", "always", "off"):
            return env_mode
        env_val = os.environ.get("CODEX_AGY_BRIDGE_AGY_LIVE_PUSH", "").strip().lower()
        if env_val in ("0", "false", "no", "off"):
            return "off"
        if env_val in ("1", "true", "yes", "on"):
            return "always"
        return self.load_remote_config().agy_live_push_mode

    @property
    def agy_live_push(self) -> bool:
        return self.agy_live_push_mode != "off"

    @property
    def db_path(self) -> Path:
        return self.bridge_home / "bridge.sqlite"

    @property
    def locks_dir(self) -> Path:
        return self.bridge_home / "locks"

    @property
    def runtime_file(self) -> Path:
        return self.bridge_home / "runtime.json"

    @property
    def device_file(self) -> Path:
        return self.bridge_home / "device.json"

    @property
    def remote_file(self) -> Path:
        return self.bridge_home / "remote.json"

    @property
    def logs_dir(self) -> Path:
        return self.bridge_home / "logs"

    @property
    def icon_cache_dir(self) -> Path:
        return self.bridge_home / "icon-cache"

    def resolve_local_app_icon_png(self, app_kind: str) -> Optional[bytes]:
        """Extract and cache a 48x48 PNG from the locally installed macOS Codex / Antigravity app bundle.

        Strictly reads the user's own installed .app icons at runtime via macOS `sips` so the
        open-source repository never ships proprietary brand rasters (falls back cleanly to SVG).
        """
        if app_kind not in ("codex", "antigravity"):
            return None
        cache_file = self.icon_cache_dir / f"{app_kind}.png"
        if cache_file.is_file() and cache_file.stat().st_size > 100:
            try:
                return cache_file.read_bytes()
            except OSError:
                pass
        if platform.system() != "Darwin":
            return None

        if app_kind == "antigravity":
            candidates = (
                "/Applications/Antigravity.app/Contents/Resources/icon.icns",
                os.path.expanduser("~/Applications/Antigravity.app/Contents/Resources/icon.icns"),
                "/Applications/CodexBar.app/Contents/Resources/Brand-ProviderIcon-antigravity.png",
            )
        else:
            candidates = (
                "/Applications/Codex.app/Contents/Resources/AppIcon.icns",
                "/Applications/Codex.app/Contents/Resources/icon.icns",
                os.path.expanduser("~/Applications/Codex.app/Contents/Resources/AppIcon.icns"),
                "/Applications/CodexBar.app/Contents/Resources/Brand-ProviderIcon-codex.png",
                "/Applications/ChatGPT.app/Contents/Resources/AppIcon.icns",
            )
        src = next((p for p in candidates if os.path.isfile(p)), None)
        if not src:
            return None

        sips_bin = shutil.which("sips") or "/usr/bin/sips"
        if not os.path.isfile(sips_bin):
            return None
        try:
            self.icon_cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_out = self.icon_cache_dir / f"{app_kind}.tmp.png"
            proc = subprocess.run(
                [sips_bin, "-s", "format", "png", "-Z", "48", src, "--out", str(tmp_out)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 100:
                os.replace(tmp_out, cache_file)
                return cache_file.read_bytes()
            if tmp_out.exists():
                tmp_out.unlink()
        except Exception:
            return None
        return None

    def get_local_app_icon_data_urls(self) -> Dict[str, str]:
        """Return compact base64 data URLs for locally installed Codex & Antigravity icons."""
        out: Dict[str, str] = {}
        for kind in ("codex", "antigravity"):
            raw = self.resolve_local_app_icon_png(kind)
            if raw:
                out[kind] = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
        return out

    @property
    def codex_state_db(self) -> Path:
        return self.codex_home / "state_5.sqlite"

    @property
    def codex_history_db(self) -> Path:
        return self.codex_home / "thread_history_1.sqlite"

    @property
    def codex_writer_locks_dir(self) -> Path:
        return self.codex_home / "thread-writer-locks"

    @property
    def agy_summaries_db(self) -> Path:
        return self.agy_home / "conversation_summaries.db"

    @property
    def agy_brain_dir(self) -> Path:
        return self.agy_home / "brain"

    @property
    def agy_presence_dir(self) -> Path:
        return self.agy_home / "presence"

    def ensure_dirs(self) -> None:
        self.bridge_home.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.bridge_home, 0o700)
        except OSError:
            pass

    def append_daemon_log(
        self,
        level: str,
        message: str,
        max_bytes: int = 1_048_576,
    ) -> None:
        """Append a timestamped log entry to `logs/daemon.log` with automatic 1 MB rotation."""
        try:
            self.ensure_dirs()
            log_file = self.logs_dir / "daemon.log"
            if log_file.is_file() and log_file.stat().st_size >= max_bytes:
                rotated = self.logs_dir / "daemon.log.1"
                os.replace(log_file, rotated)
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            line = f"[{ts_str}] [{level.upper()}] {message.rstrip()}\n"
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Persistent Local Device Identity (MBP / Mac mini / etc.)
    # ------------------------------------------------------------------

    def get_device_identity(self) -> Dict[str, str]:
        self.ensure_dirs()
        saved: Dict[str, str] = {}
        if self.device_file.is_file():
            try:
                loaded = json.loads(self.device_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    saved = {str(k): str(v) for k, v in loaded.items()}
            except Exception:
                pass

        env_name = os.environ.get("CODEX_AGY_BRIDGE_DEVICE_NAME", "").strip()
        default_host = socket.gethostname().removesuffix(".local") if hasattr(str, "removesuffix") else socket.gethostname().replace(".local", "")
        did = self.device_id_override or saved.get("device_id") or str(uuid.uuid4())
        dname = self.device_name_override or env_name or saved.get("device_name") or default_host or "local-mac"
        plat = f"{platform.system().lower()}-{platform.machine().lower()}"

        ident = {"device_id": did, "device_name": dname, "platform": plat}
        if not self.device_file.is_file() or saved.get("device_id") != did:
            self._write_private_json(self.device_file, ident)
        return ident

    def set_device_name(self, name: str) -> Dict[str, str]:
        ident = self.get_device_identity()
        ident["device_name"] = name.strip() or ident["device_name"]
        self._write_private_json(self.device_file, ident)
        return ident

    def load_remote_config(self) -> RemoteSyncConfig:
        if self.remote_file.is_file():
            try:
                data = json.loads(self.remote_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return RemoteSyncConfig.from_dict(data)
            except Exception:
                pass
        return RemoteSyncConfig()

    def save_remote_config(self, remote: RemoteSyncConfig) -> None:
        self.ensure_dirs()
        self._write_private_json(self.remote_file, remote.to_dict())

    @staticmethod
    def _write_private_json(path: Path, data: Dict[str, Any]) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, path)
