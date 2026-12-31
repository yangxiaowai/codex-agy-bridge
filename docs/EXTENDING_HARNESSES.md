# Extending `codex-agy-bridge` with Custom Agent Harnesses

`codex-agy-bridge` (v0.3.0+) includes a zero-dependency **Multi-Harness Adapter SPI (`HarnessAdapter` / `BaseHarnessAdapter`)** and runtime **`HarnessRegistry`**, enabling contributors and users to synchronize sessions with additional coding-agent harnesses — such as **Claude Code**, **Gemini CLI**, **Cursor**, **Windsurf**, **Aider**, or **OpenCode** — without modifying core bridge code.

---

## 1. Architecture Overview

```mermaid
flowchart LR
  subgraph Harnesses["Registered Agent Harnesses"]
    CX["CodexHarnessAdapter<br/>(built-in: codex)"]
    AG["AgyHarnessAdapter<br/>(built-in: antigravity)"]
    EXT["Custom HarnessAdapter<br/>(~/.codex-agy-bridge/harnesses/*.py)"]
  end

  CX & AG & EXT --> REG["HarnessRegistry"]
  REG --> ENG["SyncEngine"]
  ENG --> IDX["bridge.sqlite<br/>(Pointer-Only Index + Lamport Clock)"]
  ENG --> CONT["Task Continuity Engine<br/>(&lt;task_continuity_capsule&gt;)"]
  ENG --> UI["Session Bridge Console<br/>(MCP App + Companion Web UI)"]
```

Every registered harness automatically participates in:
- **Session Discovery & Federation**: `codex-agy-bridge list`, `codex-agy-bridge bind --harness <kind>:<id>`, and the Session Bridge Console UI (`Pair` modal, origin badges, and `Continue in <Harness>` target buttons).
- **Zero-Duplicate Pointer-Only Storage**: `bridge.sqlite` stores lightweight event pointers (`raw_ref` + `dedup_key`) and calls your adapter's `hydrate_pointer_events()` on demand so conversation bodies are never duplicated on disk.
- **Cross-Harness Task Continuity (`<task_continuity_capsule>`)**: Switching mid-task between Codex, Antigravity, and your custom harness transfers the active user goal, interrupted partial tool steps, live uncommitted `git status` files, and remaining `- [ ]` checklist items.
- **Cross-Device Sync & SSH-Style Exclusive Write Locks**: Lease locks and Lamport-ordered replication work across any combination of bound harnesses.

---

## 2. Drop-In Plugin Discovery

`HarnessRegistry` discovers external `*.py` plugins automatically at startup from:

1. `~/.codex-agy-bridge/harnesses/*.py`
2. Any directories listed in `CODEX_AGY_BRIDGE_HARNESS_DIRS` (colon-separated on macOS/Linux, semicolon-separated on Windows).

A plugin file can either:
- Define one or more `BaseHarnessAdapter` subclasses (auto-instantiated with `BridgeConfig`), or
- Export `def register_harness(registry: HarnessRegistry, config: BridgeConfig) -> None`.

Verify loaded harnesses anytime via CLI or HTTP API:

```bash
codex-agy-bridge harnesses
# Registered agent harnesses (3):
#   ❖ codex          | OpenAI Codex [Codex] | caps=projects,native_mirror,hook_injection,live_queue,archive,delete,pointer_hydration
#   ✦ antigravity    | Google Antigravity [AGY] | caps=projects,native_mirror,hook_injection,live_queue,archive,delete,pointer_hydration
#   ✻ claude-code    | Anthropic Claude Code [Claude] | caps=hook_injection,pointer_hydration
```

---

## 3. Minimal Adapter Contract (`BaseHarnessAdapter`)

Subclass `codex_agy_bridge.harness.BaseHarnessAdapter`. Only **four members** are required; all optional lifecycle hooks (`hydrate_pointer_events`, `create_session_with_context`, `mirror_events_natively`, `dispatch_message`, `archive_session`, `delete_session`) have safe built-in defaults.

| Method / Property | Required | Purpose |
| :--- | :---: | :--- |
| `spec -> HarnessSpec` | Yes | Declares lowercase slug (`^[a-z0-9][a-z0-9_-]{0,31}$`), display name, short badge tag, sidebar glyph, accent color, and `HarnessCapabilities`. |
| `list_sessions(workspace_path, query, limit)` | Yes | Returns recent native conversations (`native_id`, `title`, `workspace_path`, `updated_at_ms`, `model`, `native_active`). |
| `get_session_meta(native_id)` | Yes | Returns metadata dict for a single session (or `None` if missing). |
| `read_session_events(native_id, limit)` | Yes | Returns chronological event dicts (`dedup_key`, `origin_app`, `origin_native_id`, `role` in `user`/`assistant`/`tool_summary`, `content_md`, `raw_ref`, `changed_files`, `created_at_ms`). |
| `has_local_native_source(native_id, raw_ref)` | Recommended | Returns `True` when the local backing file/DB for `raw_ref` exists, enabling pointer-only eviction in `bridge.sqlite`. |
| `resume_command(native_id, workspace_path)` | Optional | Shell command or URI shown in Console hints (e.g. `claude --resume <id>`). |

---

## 4. Complete Example: Claude Code Drop-In Adapter

Save the following file to `~/.codex-agy-bridge/harnesses/claude_code.py` to bridge local Claude Code (`~/.claude/projects/*/*.jsonl`) transcripts with Codex and Antigravity:

```python
"""Drop-in Claude Code harness adapter for codex-agy-bridge."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from codex_agy_bridge.config import BridgeConfig, normalize_workspace_path
from codex_agy_bridge.harness import BaseHarnessAdapter, HarnessCapabilities, HarnessSpec


def _iso_to_ms(ts: str, fallback_ms: int) -> int:
    if not ts:
        return fallback_ms
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return fallback_ms


class ClaudeCodeHarnessAdapter(BaseHarnessAdapter):
    _SPEC = HarnessSpec(
        kind="claude-code",
        display_name="Anthropic Claude Code",
        short_tag="Claude",
        glyph="✻",
        accent_color="#d97706",
        capabilities=HarnessCapabilities(
            hook_injection=True,
            pointer_hydration=True,
        ),
    )

    def __init__(self, config: BridgeConfig) -> None:
        super().__init__(config)
        self.claude_projects_dir = Path.home() / ".claude" / "projects"

    @property
    def spec(self) -> HarnessSpec:
        return self._SPEC

    def _find_transcript(self, native_id: str) -> Optional[Path]:
        if not self.claude_projects_dir.is_dir():
            return None
        matches = list(self.claude_projects_dir.glob(f"*/{native_id}.jsonl"))
        return matches[0] if matches else None

    def has_local_native_source(self, native_id: str, raw_ref: str) -> bool:
        return bool(raw_ref.startswith("claude-jsonl:")) and self._find_transcript(native_id) is not None

    def list_sessions(
        self,
        workspace_path: Optional[str] = None,
        query: str = "",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        if not self.claude_projects_dir.is_dir():
            return []
        norm_ws = normalize_workspace_path(workspace_path) if workspace_path else ""
        q_low = query.strip().lower()
        files = sorted(
            self.claude_projects_dir.glob("*/*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        results: List[Dict[str, Any]] = []
        for path in files[: max(limit * 3, 60)]:
            meta = self._parse_meta(path)
            if not meta:
                continue
            if norm_ws and normalize_workspace_path(meta["workspace_path"]) != norm_ws:
                continue
            if q_low and q_low not in f"{meta['title']} {meta['native_id']}".lower():
                continue
            results.append(meta)
            if len(results) >= limit:
                break
        return results

    def get_session_meta(self, native_id: str) -> Optional[Dict[str, Any]]:
        path = self._find_transcript(native_id)
        return self._parse_meta(path) if path else None

    def _parse_meta(self, path: Path) -> Optional[Dict[str, Any]]:
        try:
            st = path.stat()
        except OSError:
            return None
        updated_ms = int(st.st_mtime * 1000)
        created_ms = updated_ms
        cwd = ""
        title = path.stem[:12]
        model = ""
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fp:
                for idx, raw in enumerate(fp):
                    if idx > 40:
                        break
                    row = json.loads(raw)
                    cwd = cwd or str(row.get("cwd") or "")
                    if idx == 0 and row.get("timestamp"):
                        created_ms = _iso_to_ms(str(row["timestamp"]), updated_ms)
                    msg = row.get("message") or {}
                    model = model or str(msg.get("model") or "")
                    if row.get("type") == "user" and isinstance(msg.get("content"), str):
                        txt = " ".join(msg["content"].split())
                        if txt:
                            title = txt[:72]
                            break
        except Exception:
            pass
        return {
            "app_kind": "claude-code",
            "native_id": path.stem,
            "title": title,
            "preview": title,
            "workspace_path": normalize_workspace_path(cwd),
            "originator": "Claude Code",
            "model": model,
            "created_at_ms": created_ms,
            "updated_at_ms": updated_ms,
            "native_active": False,
        }

    def read_session_events(self, native_id: str, limit: int = 300) -> List[Dict[str, Any]]:
        path = self._find_transcript(native_id)
        if not path:
            return []
        fallback_ms = int(path.stat().st_mtime * 1000)
        events: List[Dict[str, Any]] = []
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for line_no, raw in enumerate(fp, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                rtype = row.get("type")
                msg = row.get("message") or {}
                ts_ms = _iso_to_ms(str(row.get("timestamp") or ""), fallback_ms)
                if rtype == "user" and isinstance(msg.get("content"), str) and msg["content"].strip():
                    events.append(
                        {
                            "dedup_key": f"claude-code:{native_id}:{line_no}:user",
                            "origin_app": "claude-code",
                            "origin_native_id": native_id,
                            "origin_client": "Claude Code",
                            "model": "",
                            "role": "user",
                            "content_md": msg["content"].strip(),
                            "raw_ref": f"claude-jsonl:{native_id}:{line_no}",
                            "changed_files": [],
                            "created_at_ms": ts_ms,
                        }
                    )
                elif rtype == "assistant" and isinstance(msg.get("content"), list):
                    texts = [
                        str(b.get("text") or "").strip()
                        for b in msg["content"]
                        if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
                    ]
                    if texts:
                        events.append(
                            {
                                "dedup_key": f"claude-code:{native_id}:{line_no}:assistant",
                                "origin_app": "claude-code",
                                "origin_native_id": native_id,
                                "origin_client": "Claude Code",
                                "model": str(msg.get("model") or ""),
                                "role": "assistant",
                                "content_md": "\n\n".join(texts),
                                "raw_ref": f"claude-jsonl:{native_id}:{line_no}",
                                "changed_files": [],
                                "created_at_ms": ts_ms,
                            }
                        )
        return events[-limit:] if limit > 0 else events

    def resume_command(self, native_id: str, workspace_path: str = "") -> str:
        prefix = f'cd "{workspace_path}" && ' if workspace_path else ""
        return f"{prefix}claude --resume {native_id}"
```

---

## 5. Connecting Pre/Post-Turn Lifecycle Hooks

If your external harness supports `UserPromptSubmit` / `Stop` hooks (like Claude Code, Gemini CLI, or Cursor), connect it to the local Sidecar HTTP endpoints (or `SyncEngine.prepare_turn_entry` / `complete_turn_exit` in Python) for live SSH-style locking and automatic `<task_continuity_capsule>` injection:

- **Turn Entry (`POST /api/hooks/enter`)**:
  - Request: `{"app_kind": "claude-code", "native_id": "<session_id>", "client_name": "Claude Code", "pid": 12345}`
  - Response:
    - `allowed: false` → Peer harness currently holds the write lock (`lock.holder_app`, `lock.holder_device_name`). Block or warn the user.
    - `allowed: true` and non-empty `model_context` → Inject `model_context` (contains `<task_continuity_capsule>` + `<peer_session_sync>`) into the model's turn context!
- **Turn Exit (`POST /api/hooks/exit`)**:
  - Request: `{"app_kind": "claude-code", "native_id": "<session_id>"}`
  - Harvests newly completed turns into the pointer-only index, releases the exclusive write lock, mirrors updates to local Codex / Antigravity peers, and drains any queued follow-up messages!
