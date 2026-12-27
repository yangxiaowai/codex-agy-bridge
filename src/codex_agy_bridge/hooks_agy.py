"""Antigravity lifecycle hook handler (SessionStart, PreInvocation, Stop).

Strictly follows Antigravity's camelCase protojson stdout contract:
- SessionStart -> { "injectSteps": [...] }
- PreInvocation (invocationNum == 0):
    * Peer holds lock -> { "injectSteps": [{"errorMessage": {"userMessage": "..."}}],
                           "terminationBehavior": "terminate" }
    * Peer has delta  -> { "injectSteps": [{"systemMessage": {"systemMessage": "...",
                           "metadata": {"user_markdown": "..."}}}],
                           "terminationBehavior": "" }
- PreInvocation (invocationNum > 0) -> refresh lease heartbeat & return {}
- Stop -> harvest turn from transcript.jsonl, release lease, return {}
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional

from . import APP_ANTIGRAVITY
from .config import BridgeConfig
from .daemon import DaemonClient
from .security import is_bridge_mirror_push, short_id
from .sync_engine import SyncEngine


def process_agy_hook(
    payload: Dict[str, Any],
    config: Optional[BridgeConfig] = None,
    engine: Optional[SyncEngine] = None,
) -> Dict[str, Any]:
    event = str(payload.get("hookEventName") or "")
    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return {}

    cfg = config or BridgeConfig()
    daemon = DaemonClient(cfg)

    def _get_engine() -> SyncEngine:
        return engine or SyncEngine(cfg)

    if event == "SessionStart":
        req_body = {"app_kind": APP_ANTIGRAVITY, "native_id": conv_id}
        res = daemon.request("POST", "/api/hooks/passive_sync", body=req_body, timeout=3.0)
        if res is None:
            res = _get_engine().prepare_passive_sync(APP_ANTIGRAVITY, conv_id)
        if not res.get("bound"):
            return {}

        sid = str(res["shared_id"])
        sess = res.get("session") or {}
        peers = [
            f"{b['app_kind']}{'@' + b['device_name'] if b.get('device_name') else ''} #{short_id(b['native_id'])}"
            for b in sess.get("bindings", [])
            if not (b["app_kind"] == APP_ANTIGRAVITY and b["native_id"] == conv_id)
        ]
        peer_str = ", ".join(peers) if peers else "unpaired"
        model_ctx = str(res.get("model_context") or "")
        user_md = str(res.get("user_markdown") or "")
        if model_ctx:
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": model_ctx,
                            "metadata": {"user_markdown": user_md} if user_md else {},
                        }
                    }
                ]
            }

        md = f"> **⇄ Session Bridge 已连接** · 共享会话 `{short_id(sid)}` · 对端: `{peer_str}`"
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": (
                            f"This Antigravity conversation is bound to shared session {sid} "
                            f"(paired peer: {peer_str}). Peer updates are synchronized automatically."
                        ),
                        "metadata": {"user_markdown": md},
                    }
                }
            ]
        }

    if event == "PreInvocation":
        inv_num = int(payload.get("invocationNum") or 0)
        if inv_num > 0:
            # Follow-up model call within the same turn: keep lease alive, do NOT re-inject
            eng = _get_engine()
            binding = eng.store.find_binding(APP_ANTIGRAVITY, conv_id)
            if binding:
                hb_body = {
                    "shared_id": binding["shared_id"],
                    "holder_app": APP_ANTIGRAVITY,
                    "holder_native_id": conv_id,
                }
                if not daemon.request("POST", "/api/lock/heartbeat", body=hb_body, timeout=0.8):
                    eng.locks.heartbeat(binding["shared_id"], APP_ANTIGRAVITY, conv_id)
            return {}

        # Zero-token live mirror push short-circuit (Sidecar `agentapi send-message --as-user`):
        # renders full peer conversation cards + persists model memory, then terminates BEFORE LLM call!
        last_input = str(payload.get("lastUserInput") or "")
        if is_bridge_mirror_push(last_input):
            req_body = {"app_kind": APP_ANTIGRAVITY, "native_id": conv_id}
            res = daemon.request("POST", "/api/hooks/passive_sync", body=req_body, timeout=3.0)
            if res is None:
                res = _get_engine().prepare_passive_sync(APP_ANTIGRAVITY, conv_id)
            if not res.get("bound"):
                return {}
            model_ctx = str(res.get("model_context") or "")
            user_md = str(res.get("user_markdown") or "")
            steps = []
            if model_ctx:
                steps.append(
                    {
                        "systemMessage": {
                            "systemMessage": model_ctx,
                            "metadata": {"user_markdown": user_md} if user_md else {},
                        }
                    }
                )
            return {"injectSteps": steps, "terminationBehavior": "terminate"}

        req_body = {
            "app_kind": APP_ANTIGRAVITY,
            "native_id": conv_id,
            "client_name": "Antigravity App",
            "pid": 0,
        }
        res = daemon.request("POST", "/api/hooks/enter", body=req_body, timeout=3.0)
        if res is None:
            res = _get_engine().prepare_turn_entry(
                app_kind=APP_ANTIGRAVITY,
                native_id=conv_id,
                client_name="Antigravity App",
                pid=0,
            )

        if not res.get("bound"):
            return {}

        if not res.get("allowed"):
            reason = str(res.get("block_reason") or "Session is locked by Codex.")
            return {
                "injectSteps": [
                    {
                        "errorMessage": {
                            "userMessage": f"🔒 [Session Bridge] {reason}"
                        }
                    }
                ],
                "terminationBehavior": "terminate",
            }

        model_ctx = str(res.get("model_context") or "")
        user_md = str(res.get("user_markdown") or "")
        if model_ctx:
            step: Dict[str, Any] = {
                "systemMessage": {
                    "systemMessage": model_ctx,
                    "metadata": {"user_markdown": user_md} if user_md else {},
                }
            }
            return {"injectSteps": [step], "terminationBehavior": ""}
        return {}

    if event == "Stop":
        # Never harvest or bounce back turns that our own PreInvocation hook terminated (mirror push / lock block)
        if str(payload.get("terminationReason") or "") == "TERMINAL_CUSTOM_HOOK":
            return {}
        tpath = payload.get("transcriptPath")
        req_body = {
            "app_kind": APP_ANTIGRAVITY,
            "native_id": conv_id,
            "transcript_path": tpath,
        }
        res = daemon.request("POST", "/api/hooks/exit", body=req_body, timeout=3.0)
        if res is None:
            _get_engine().complete_turn_exit(
                app_kind=APP_ANTIGRAVITY,
                native_id=conv_id,
                explicit_transcript_path=tpath,
            )
        return {}

    return {}


def main() -> None:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:
        sys.stdout.write("{}\n")
        return

    try:
        out = process_agy_hook(payload)
    except Exception:
        # Fail-open cleanly if unexpected local error occurs
        out = {}

    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
