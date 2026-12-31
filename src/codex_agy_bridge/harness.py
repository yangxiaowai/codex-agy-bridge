"""Extensible Multi-Harness Adapter SPI (Service Provider Interface) & Registry.

Allows `codex-agy-bridge` to synchronize sessions not only between OpenAI Codex and
Google Antigravity, but also with additional coding agent harnesses (e.g. Claude Code,
Gemini CLI, Cursor, Windsurf, Aider, OpenCode) via a clean, zero-dependency Python protocol.

Third-party or user-authored harnesses can be registered either:
1. Programmatically via `engine.harnesses.register(MyHarnessAdapter(config))`, or
2. By dropping a `*.py` module defining `register_harness(registry, config)` (or a
   `BaseHarnessAdapter` subclass) into `~/.codex-agy-bridge/harnesses/` (or any directory
   listed in `CODEX_AGY_BRIDGE_HARNESS_DIRS`).
"""

from __future__ import annotations

import importlib.util
import inspect
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable

from . import APP_ANTIGRAVITY, APP_CODEX

if TYPE_CHECKING:
    from .agy_adapter import AgyAdapter
    from .codex_adapter import CodexAdapter
    from .config import BridgeConfig


@dataclass(frozen=True)
class HarnessCapabilities:
    """Declares optional native integration capabilities supported by a harness adapter."""

    projects: bool = False
    native_mirror: bool = False
    hook_injection: bool = True
    live_queue: bool = False
    archive: bool = False
    delete: bool = False
    pointer_hydration: bool = True

    def to_dict(self) -> Dict[str, bool]:
        return {
            "projects": self.projects,
            "native_mirror": self.native_mirror,
            "hook_injection": self.hook_injection,
            "live_queue": self.live_queue,
            "archive": self.archive,
            "delete": self.delete,
            "pointer_hydration": self.pointer_hydration,
        }


@dataclass(frozen=True)
class HarnessSpec:
    """Human- and UI-facing metadata for an agent harness."""

    kind: str  # Stable lowercase slug, e.g. "codex", "antigravity", "claude-code"
    display_name: str  # Full product name, e.g. "OpenAI Codex", "Claude Code"
    short_tag: str  # Compact badge label, e.g. "Codex", "AGY", "Claude"
    glyph: str = "◈"  # Single-character foreign-origin sidebar glyph
    accent_color: str = "#10b981"
    capabilities: HarnessCapabilities = HarnessCapabilities()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "display_name": self.display_name,
            "short_tag": self.short_tag,
            "glyph": self.glyph,
            "accent_color": self.accent_color,
            "capabilities": self.capabilities.to_dict(),
        }


@runtime_checkable
class HarnessAdapter(Protocol):
    """Protocol implemented by every coding-agent harness connected to Session Bridge."""

    @property
    def spec(self) -> HarnessSpec: ...

    def list_sessions(
        self,
        workspace_path: Optional[str] = None,
        query: str = "",
        limit: int = 50,
    ) -> List[Dict[str, Any]]: ...

    def get_session_meta(self, native_id: str) -> Optional[Dict[str, Any]]: ...

    def list_projects(self, limit: int = 100) -> List[Dict[str, Any]]: ...

    def read_session_events(self, native_id: str, limit: int = 300) -> List[Dict[str, Any]]: ...

    def hydrate_pointer_events(self, native_id: str, target_events: List[Dict[str, Any]]) -> None: ...

    def has_local_native_source(self, native_id: str, raw_ref: str) -> bool: ...

    def is_session_running(self, native_id: str) -> Optional[bool]: ...

    def is_session_writer_locked(self, native_id: str) -> Optional[bool]: ...

    def create_session_with_context(
        self,
        workspace_path: str,
        title: str,
        context_text: str = "",
        first_prompt: str = "",
        mirror_events: Optional[List[Dict[str, Any]]] = None,
        shared_id: str = "",
        project_id: Optional[str] = None,
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
    ) -> Dict[str, Any]: ...

    def mirror_events_natively(
        self,
        native_id: str,
        shared_id: str,
        events: List[Dict[str, Any]],
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
    ) -> Dict[str, Any]: ...

    def dispatch_message(self, native_id: str, prompt: str) -> Dict[str, Any]: ...

    def set_session_title(self, native_id: str, title: str) -> Dict[str, Any]: ...

    def archive_session(self, native_id: str, archived: bool = True) -> Dict[str, Any]: ...

    def delete_session(self, native_id: str) -> Dict[str, Any]: ...

    def resume_command(self, native_id: str, workspace_path: str = "") -> str: ...


class BaseHarnessAdapter(ABC):
    """Convenient base class with safe default no-op implementations for optional methods.

    External contributors only need to implement `spec`, `list_sessions`,
    `get_session_meta`, and `read_session_events` to get full timeline browsing,
    session pairing, pointer-only storage, and `<peer_session_sync>` + `<task_continuity_capsule>`
    context handoffs!
    """

    def __init__(self, config: "BridgeConfig") -> None:
        self.config = config

    @property
    @abstractmethod
    def spec(self) -> HarnessSpec:
        raise NotImplementedError

    @property
    def kind(self) -> str:
        return self.spec.kind

    @abstractmethod
    def list_sessions(
        self,
        workspace_path: Optional[str] = None,
        query: str = "",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def get_session_meta(self, native_id: str) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def read_session_events(self, native_id: str, limit: int = 300) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def list_projects(self, limit: int = 100) -> List[Dict[str, Any]]:
        return []

    def hydrate_pointer_events(self, native_id: str, target_events: List[Dict[str, Any]]) -> None:
        if not target_events:
            return
        from .security import redact_secrets, strip_nul_and_surrogates

        full = self.read_session_events(native_id, limit=50_000)
        by_key = {str(e.get("dedup_key") or ""): e for e in full}
        by_ref = {str(e.get("raw_ref") or ""): e for e in full if e.get("raw_ref")}
        for ev in target_events:
            src = by_key.get(str(ev.get("dedup_key") or "")) or by_ref.get(str(ev.get("raw_ref") or ""))
            if src is not None:
                ev["content_md"] = strip_nul_and_surrogates(redact_secrets(str(src.get("content_md") or "")))
                ev["changed_files"] = list(src.get("changed_files") or [])

    def has_local_native_source(self, native_id: str, raw_ref: str) -> bool:
        return False

    def is_session_running(self, native_id: str) -> Optional[bool]:
        return False

    def is_session_writer_locked(self, native_id: str) -> Optional[bool]:
        return False

    def create_session_with_context(
        self,
        workspace_path: str,
        title: str,
        context_text: str = "",
        first_prompt: str = "",
        mirror_events: Optional[List[Dict[str, Any]]] = None,
        shared_id: str = "",
        project_id: Optional[str] = None,
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
    ) -> Dict[str, Any]:
        return {
            "ok": False,
            "unsupported": True,
            "error": f"Harness '{self.spec.display_name}' does not support programmatic session creation yet.",
        }

    def mirror_events_natively(
        self,
        native_id: str,
        shared_id: str,
        events: List[Dict[str, Any]],
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
    ) -> Dict[str, Any]:
        return {"ok": True, "skipped": True, "reason": "native_mirror_not_supported"}

    def dispatch_message(self, native_id: str, prompt: str) -> Dict[str, Any]:
        return {"ok": False, "unsupported": True, "error": f"Live queue dispatch unsupported for {self.kind}"}

    def set_session_title(self, native_id: str, title: str) -> Dict[str, Any]:
        return {"ok": True, "skipped": True}

    def archive_session(self, native_id: str, archived: bool = True) -> Dict[str, Any]:
        return {"ok": False, "error": f"Archive unsupported for {self.kind}"}

    def delete_session(self, native_id: str) -> Dict[str, Any]:
        return {"ok": False, "error": f"Delete unsupported for {self.kind}"}

    def resume_command(self, native_id: str, workspace_path: str = "") -> str:
        prefix = f'cd "{workspace_path}" && ' if workspace_path else ""
        return f"{prefix}# resume {self.kind} session {native_id}"


class CodexHarnessAdapter(BaseHarnessAdapter):
    """Built-in HarnessAdapter wrapping `CodexAdapter`."""

    _SPEC = HarnessSpec(
        kind=APP_CODEX,
        display_name="OpenAI Codex",
        short_tag="Codex",
        glyph="❖",
        accent_color="#059669",
        capabilities=HarnessCapabilities(
            projects=True,
            native_mirror=True,
            hook_injection=True,
            live_queue=True,
            archive=True,
            delete=True,
            pointer_hydration=True,
        ),
    )

    def __init__(self, config: "BridgeConfig", adapter: "CodexAdapter") -> None:
        super().__init__(config)
        self.adapter = adapter

    @property
    def spec(self) -> HarnessSpec:
        return self._SPEC

    def list_sessions(self, workspace_path: Optional[str] = None, query: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        return self.adapter.list_threads(workspace_path=workspace_path, query=query, limit=limit)

    def get_session_meta(self, native_id: str) -> Optional[Dict[str, Any]]:
        return self.adapter.get_thread_meta(native_id)

    def list_projects(self, limit: int = 100) -> List[Dict[str, Any]]:
        return self.adapter.list_projects(limit=limit)

    def read_session_events(self, native_id: str, limit: int = 300) -> List[Dict[str, Any]]:
        return self.adapter.read_thread_events(native_id, limit=limit)

    def hydrate_pointer_events(self, native_id: str, target_events: List[Dict[str, Any]]) -> None:
        self.adapter.hydrate_pointer_events(native_id, target_events)

    def has_local_native_source(self, native_id: str, raw_ref: str) -> bool:
        if not raw_ref or not native_id:
            return False
        if raw_ref.startswith("thread_items:"):
            return self.config.codex_history_db.is_file()
        if raw_ref.startswith("rollout:"):
            return self.config.codex_state_db.is_file() or (self.config.codex_home / "sessions").is_dir()
        return False

    def is_session_running(self, native_id: str) -> Optional[bool]:
        return bool(self.adapter.get_in_progress_turn_ids(native_id))

    def is_session_writer_locked(self, native_id: str) -> Optional[bool]:
        return self.adapter.is_thread_writer_locked(native_id)

    def create_session_with_context(
        self,
        workspace_path: str,
        title: str,
        context_text: str = "",
        first_prompt: str = "",
        mirror_events: Optional[List[Dict[str, Any]]] = None,
        shared_id: str = "",
        project_id: Optional[str] = None,
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
    ) -> Dict[str, Any]:
        res = self.adapter.create_thread_with_context(
            cwd=workspace_path,
            title=title,
            initial_context_text=context_text,
            first_prompt=first_prompt,
            mirror_events=mirror_events,
            shared_id=shared_id,
            project_id=project_id,
            session_created_ms=session_created_ms,
            session_updated_ms=session_updated_ms,
        )
        if res.get("thread_id") and "native_id" not in res:
            res["native_id"] = res["thread_id"]
        return res

    def mirror_events_natively(
        self,
        native_id: str,
        shared_id: str,
        events: List[Dict[str, Any]],
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
    ) -> Dict[str, Any]:
        return self.adapter.mirror_events_to_rollout(
            thread_id=native_id,
            shared_id=shared_id,
            events=events,
            refresh_projection=True,
            session_created_ms=session_created_ms,
            session_updated_ms=session_updated_ms,
            sync_timestamps=True,
        )

    def dispatch_message(self, native_id: str, prompt: str) -> Dict[str, Any]:
        return self.adapter.queue_message(native_id, prompt)

    def set_session_title(self, native_id: str, title: str) -> Dict[str, Any]:
        return self.adapter.set_thread_name(native_id, title)

    def archive_session(self, native_id: str, archived: bool = True) -> Dict[str, Any]:
        return self.adapter.archive_thread(native_id) if archived else {"ok": False, "error": "Codex unarchive requires Codex UI"}

    def delete_session(self, native_id: str) -> Dict[str, Any]:
        return self.adapter.delete_thread(native_id)

    def resume_command(self, native_id: str, workspace_path: str = "") -> str:
        prefix = f'cd "{workspace_path}" && ' if workspace_path else ""
        return f"{prefix}codex resume {native_id}"


class AgyHarnessAdapter(BaseHarnessAdapter):
    """Built-in HarnessAdapter wrapping `AgyAdapter`."""

    _SPEC = HarnessSpec(
        kind=APP_ANTIGRAVITY,
        display_name="Google Antigravity",
        short_tag="AGY",
        glyph="✦",
        accent_color="#2563eb",
        capabilities=HarnessCapabilities(
            projects=True,
            native_mirror=True,
            hook_injection=True,
            live_queue=True,
            archive=True,
            delete=True,
            pointer_hydration=True,
        ),
    )

    def __init__(self, config: "BridgeConfig", adapter: "AgyAdapter") -> None:
        super().__init__(config)
        self.adapter = adapter

    @property
    def spec(self) -> HarnessSpec:
        return self._SPEC

    def list_sessions(self, workspace_path: Optional[str] = None, query: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        return self.adapter.list_conversations(workspace_path=workspace_path, query=query, limit=limit)

    def get_session_meta(self, native_id: str) -> Optional[Dict[str, Any]]:
        return self.adapter.get_conversation_meta(native_id)

    def list_projects(self, limit: int = 100) -> List[Dict[str, Any]]:
        return self.adapter.list_projects(limit=limit)

    def read_session_events(self, native_id: str, limit: int = 300) -> List[Dict[str, Any]]:
        return self.adapter.read_conversation_events(native_id, limit=limit)

    def hydrate_pointer_events(self, native_id: str, target_events: List[Dict[str, Any]]) -> None:
        self.adapter.hydrate_pointer_events(native_id, target_events)

    def has_local_native_source(self, native_id: str, raw_ref: str) -> bool:
        if not raw_ref or not native_id or not raw_ref.startswith("transcript:"):
            return False
        logs_dir = self.config.agy_brain_dir / native_id / ".system_generated" / "logs"
        return (logs_dir / "transcript.jsonl").is_file() or (logs_dir / "transcript_full.jsonl").is_file()

    def is_session_running(self, native_id: str) -> Optional[bool]:
        return self.adapter.is_conversation_running(native_id, use_cache=True)

    def is_session_writer_locked(self, native_id: str) -> Optional[bool]:
        return self.adapter.is_conversation_running(native_id, use_cache=True)

    def create_session_with_context(
        self,
        workspace_path: str,
        title: str,
        context_text: str = "",
        first_prompt: str = "",
        mirror_events: Optional[List[Dict[str, Any]]] = None,
        shared_id: str = "",
        project_id: Optional[str] = None,
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
    ) -> Dict[str, Any]:
        prompt = f"{context_text}\n\n---\n{first_prompt}".strip() if (context_text and first_prompt) else (first_prompt or "")
        res = self.adapter.create_conversation(
            title=title,
            prompt_text=prompt,
            project_id=project_id,
            workspace_path=workspace_path,
        )
        if res.get("conversation_id") and "native_id" not in res:
            res["native_id"] = res["conversation_id"]
        return res

    def dispatch_message(self, native_id: str, prompt: str) -> Dict[str, Any]:
        return self.adapter.send_message_as_user(native_id, prompt)

    def set_session_title(self, native_id: str, title: str) -> Dict[str, Any]:
        ok = self.adapter.update_conversation_title(native_id, title)
        return {"ok": ok, "conversation_id": native_id, "title": title}

    def archive_session(self, native_id: str, archived: bool = True) -> Dict[str, Any]:
        return self.adapter.archive_conversation(native_id, archived=archived)

    def delete_session(self, native_id: str) -> Dict[str, Any]:
        return self.adapter.delete_conversation(native_id)

    def resume_command(self, native_id: str, workspace_path: str = "") -> str:
        return f"conversation://{native_id}"


# Global registry of known harness specs (enables security/title badge helpers to format custom glyphs/labels)
_KNOWN_SPECS: Dict[str, HarnessSpec] = {
    APP_CODEX: CodexHarnessAdapter._SPEC,
    APP_ANTIGRAVITY: AgyHarnessAdapter._SPEC,
}


def get_known_harness_spec(kind: str) -> Optional[HarnessSpec]:
    return _KNOWN_SPECS.get(str(kind or "").strip().lower())


def list_known_harness_kinds() -> Tuple[str, ...]:
    return tuple(_KNOWN_SPECS.keys())


class HarnessRegistry:
    """Runtime registry managing built-in and dynamically loaded third-party HarnessAdapters."""

    def __init__(self, config: "BridgeConfig") -> None:
        self.config = config
        self._adapters: Dict[str, HarnessAdapter] = {}
        self._plugin_errors: List[Dict[str, str]] = []

    def register(self, adapter: HarnessAdapter) -> None:
        kind = str(adapter.spec.kind or "").strip().lower()
        if not kind:
            raise ValueError("HarnessSpec.kind must be a non-empty lowercase slug")
        self._adapters[kind] = adapter
        _KNOWN_SPECS[kind] = adapter.spec

    def unregister(self, kind: str) -> bool:
        k = str(kind or "").strip().lower()
        return self._adapters.pop(k, None) is not None

    def get(self, kind: str) -> Optional[HarnessAdapter]:
        return self._adapters.get(str(kind or "").strip().lower())

    def is_registered(self, kind: str) -> bool:
        return str(kind or "").strip().lower() in self._adapters

    def kinds(self) -> Tuple[str, ...]:
        return tuple(self._adapters.keys())

    def extra_kinds(self) -> Tuple[str, ...]:
        return tuple(k for k in self._adapters if k not in (APP_CODEX, APP_ANTIGRAVITY))

    def list_adapters(self) -> List[HarnessAdapter]:
        return list(self._adapters.values())

    def list_specs(self) -> List[Dict[str, Any]]:
        return [a.spec.to_dict() for a in self._adapters.values()]

    @property
    def plugin_errors(self) -> List[Dict[str, str]]:
        return list(self._plugin_errors)

    def discover_external_plugins(self, extra_dirs: Optional[List[Path]] = None) -> List[str]:
        """Discover and load drop-in `*.py` harness plugins from `~/.codex-agy-bridge/harnesses/`."""
        search_dirs: List[Path] = [self.config.bridge_home / "harnesses"]
        env_dirs = os.environ.get("CODEX_AGY_BRIDGE_HARNESS_DIRS", "").strip()
        if env_dirs:
            for seg in env_dirs.split(os.pathsep):
                seg = seg.strip()
                if seg:
                    search_dirs.append(Path(os.path.expanduser(seg)).resolve())
        if extra_dirs:
            search_dirs.extend(extra_dirs)

        loaded_kinds: List[str] = []
        seen_files: set[Path] = set()
        for d in search_dirs:
            if not d.is_dir():
                continue
            for py_file in sorted(d.glob("*.py")):
                if py_file.name.startswith("_"):
                    continue
                resolved = py_file.resolve()
                if resolved in seen_files:
                    continue
                seen_files.add(resolved)
                try:
                    mod_name = f"codex_agy_bridge_ext_harness_{py_file.stem}"
                    spec = importlib.util.spec_from_file_location(mod_name, str(resolved))
                    if spec is None or spec.loader is None:
                        continue
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)  # type: ignore[union-attr]
                    before = set(self._adapters.keys())
                    reg_fn = getattr(mod, "register_harness", None)
                    if callable(reg_fn):
                        reg_fn(self, self.config)
                    else:
                        for _, obj in inspect.getmembers(mod, inspect.isclass):
                            if (
                                issubclass(obj, BaseHarnessAdapter)
                                and obj is not BaseHarnessAdapter
                                and obj.__module__ == mod.__name__
                            ):
                                self.register(obj(self.config))
                    after = set(self._adapters.keys())
                    loaded_kinds.extend(sorted(after - before))
                except Exception as exc:
                    self._plugin_errors.append({"file": str(py_file), "error": str(exc)})
        return loaded_kinds
