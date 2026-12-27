"""Codex lifecycle hook handler (SessionStart, UserPromptSubmit, Stop, Interrupt).

Follows Codex CLI 0.175.0 hooks.json contract:
- UserPromptSubmit:
    * Peer holds lock -> { "decision": "block", "reason": "🔒 ..." }
    * Peer has delta  -> { "hookSpecificOutput": { "hookEventName": "UserPromptSubmit",
                           "additionalContext": "<peer-framed delta>" } }
- SessionStart -> inject concise binding banner if bound
- Stop / Interrupt -> harvest completed turn from thread_history/rollout & release lease
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, Optional

from . import APP_CODEX
from .config import BridgeConfig
from .daemon import DaemonClient
from .security import short_id
from .sync_engine import SyncEngine


def _extract_thread_id(payload: Dict[str, Any]) -> str:
    for key in ("thread_id", "threadId", "session_id", "sessionId", "conversation_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_event_name(payload: Dict[str, Any], cli_event: str = "") -> str:
    if cli_event:
        return cli_event
    for key in ("hook_event_name", "hookEventName", "event", "eventName"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def process_codex_hook(
    payload: Dict[str, Any],
    event_override: str = "",
    config: Optional[BridgeConfig] = None,
    engine: Optional[SyncEngine] = None,
) -> Dict[str, Any]:
    event = _extract_event_name(payload, event_override)
    thread_id = _extract_thread_id(payload)
    if not thread_id:
        return {}

    cfg = config or BridgeConfig()
    daemon = DaemonClient(cfg)

    def _get_engine() -> SyncEngine:
        return engine or SyncEngine(cfg)

    norm_event = event.lower().replace("_", "")

    if norm_event == "sessionstart":
        eng = _get_engine()
        binding = eng.store.find_binding(APP_CODEX, thread_id)
        if not binding:
            return {}
        sid = binding["shared_id"]
        sess = eng.store.get_shared_session(sid)
        peers = [
            f"{b['app_kind']}{'@' + b['device_name'] if b.get('device_name') else ''} #{short_id(b['native_id'])}"
            for b in (sess or {}).get("bindings", [])
            if not (b["app_kind"] == APP_CODEX and b["native_id"] == thread_id)
        ]
        peer_str = ", ".join(peers) if peers else "unpaired"
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": (
                    f"[codex-agy-bridge] This Codex thread is bound to shared session {sid} "
                    f"(paired peer: {peer_str}). Peer messages mirror natively into this thread "
                    f"when idle and sync deltas automatically before each prompt."
                ),
            }
        }

    if norm_event == "userpromptsubmit":
        req_body = {
            "app_kind": APP_CODEX,
            "native_id": thread_id,
            "client_name": str(payload.get("originator") or "Codex"),
            "pid": 0,
        }
        res = daemon.request("POST", "/api/hooks/enter", body=req_body, timeout=3.0)
        if res is None:
            res = _get_engine().prepare_turn_entry(
                app_kind=APP_CODEX,
                native_id=thread_id,
                client_name=str(payload.get("originator") or "Codex"),
                pid=0,
            )

        if not res.get("bound"):
            return {}

        if not res.get("allowed"):
            reason = str(res.get("block_reason") or "Session is locked by Antigravity.")
            return {
                "decision": "block",
                "reason": f"🔒 [Session Bridge] {reason}",
            }

        model_ctx = str(res.get("model_context") or "")
        if model_ctx:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": model_ctx,
                }
            }
        return {}

    if norm_event in ("stop", "interrupt", "sessionend"):
        req_body = {
            "app_kind": APP_CODEX,
            "native_id": thread_id,
        }
        res = daemon.request("POST", "/api/hooks/exit", body=req_body, timeout=2.2)
        if res is None:
            _get_engine().complete_turn_exit(app_kind=APP_CODEX, native_id=thread_id)
        return {}

    return {}


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--event", default="")
    args, _ = parser.parse_known_args()

    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:
        sys.stdout.write("{}\n")
        return

    try:
        out = process_codex_hook(payload, event_override=args.event)
    except Exception:
        out = {}

    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
