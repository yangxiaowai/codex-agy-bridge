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
from .security import (
    build_agy_inject_steps,
    extract_mirror_push_shared_id,
    hash_user_text,
    is_bridge_mirror_push,
    short_id,
)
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
        # Let PreInvocation handle zero-token mirror pushes atomically (multi-turn inject + terminate)
        last_in = str(payload.get("lastUserInput") or "")
        if is_bridge_mirror_push(last_in):
            return {}
        eng_ss = _get_engine()
        if eng_ss.store.peek_pending_agy_push(conv_id):
            return {}
        if last_in and eng_ss.store.peek_pending_agy_push_by_hash(hash_user_text(last_in)):
            return {}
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
        # renders peer turns in TRUE native multi-turn conversation format (User bubble <-> Assistant reply)
        # + persists full model memory, then terminates BEFORE calling the LLM!
        # CRITICAL INVARIANT: A mirror push MUST ALWAYS fail-closed with terminationBehavior="terminate"
        # so the synthetic sync trigger is NEVER sent to the LLM even on DB contention or timeout.
        last_input = str(payload.get("lastUserInput") or "")
        eng_for_push = _get_engine()
        pending_push = eng_for_push.store.consume_pending_agy_push(conv_id)
        if not pending_push and last_input:
            pending_push = eng_for_push.store.consume_pending_agy_push_by_hash(hash_user_text(last_input))
        is_legacy_marker = is_bridge_mirror_push(last_input)
        if pending_push or is_legacy_marker:
            marker_sid = (
                str((pending_push or {}).get("shared_id") or "")
                or extract_mirror_push_shared_id(last_input)
            )
            skip_first_user = bool((pending_push or {}).get("skip_first_user", False)) or (
                "skip_first_user=1" in last_input
            )
            steps = []
            try:
                # Read already-harvested events directly from local SQLite WAL (<10ms; skips redundant
                # 2.4GB Codex DB re-scan and avoids HTTP timeout under heavy Auto-Sync load).
                res = eng_for_push.prepare_passive_sync(
                    APP_ANTIGRAVITY,
                    conv_id,
                    fallback_shared_id=marker_sid,
                    skip_harvest=True,
                    skip_remote=True,
                )
                if res.get("bound"):
                    model_ctx = str(res.get("model_context") or "")
                    delta_events = res.get("delta_events") or []
                    sid = str(res.get("shared_id") or marker_sid)
                    if delta_events and model_ctx:
                        steps, mirrored_u_texts = build_agy_inject_steps(
                            shared_id=sid,
                            events=delta_events,
                            model_context=model_ctx,
                            skip_first_user=skip_first_user,
                        )
                        hashes = [hash_user_text(t) for t in mirrored_u_texts]
                        if last_input:
                            hashes.append(hash_user_text(last_input))
                        eng_for_push.store.record_agy_mirrored_user_hashes(conv_id, hashes)
                    elif model_ctx:
                        user_md = str(res.get("user_markdown") or "")
                        steps.append(
                            {
                                "systemMessage": {
                                    "systemMessage": model_ctx,
                                    "metadata": {"user_markdown": user_md} if user_md else {},
                                }
                            }
                        )
            except Exception:
                pass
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
        # Mirror-push triggers MUST fail-closed so they never reach the LLM; normal turns fail-open.
        last_in = str(payload.get("lastUserInput") or "")
        if str(payload.get("hookEventName") or "") == "PreInvocation" and is_bridge_mirror_push(last_in):
            out = {"injectSteps": [], "terminationBehavior": "terminate"}
        else:
            out = {}

    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
