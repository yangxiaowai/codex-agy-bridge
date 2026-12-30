"""Tests for v0.2.0 direct native in-chat mirroring (Codex rollout projection, Antigravity cards/live push, and multi-device mirror)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codex_agy_bridge import APP_ANTIGRAVITY, APP_CODEX
from codex_agy_bridge.config import BridgeConfig, RemoteSyncConfig
from codex_agy_bridge.daemon import BridgeDaemon
from codex_agy_bridge.hooks_agy import process_agy_hook
from codex_agy_bridge.hooks_codex import process_codex_hook
from codex_agy_bridge.security import (
    BRIDGE_MIRROR_TURN_PREFIX,
    build_agy_mirror_push_trigger,
    build_agy_user_markdown,
    format_codex_mirror_turn,
    group_events_into_mirror_turns,
    is_bridge_mirror_push,
)
from codex_agy_bridge.sync_engine import SyncEngine


def _write_agy_transcript(agy_home: Path, conv_id: str, lines: list[dict]) -> Path:
    tpath = agy_home / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    with open(tpath, "w", encoding="utf-8") as fh:
        for obj in lines:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
    return tpath


def _seed_codex_rollout(codex_home: Path, thread_id: str, cwd: str, turns: list[tuple[str, str]] | None = None) -> Path:
    sessions_dir = codex_home / "sessions" / "2026" / "12" / "27"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    rpath = sessions_dir / f"rollout-2026-12-27T12-00-00-{thread_id}.jsonl"
    recs = [
        {
            "timestamp": "2026-12-27T04:00:00.000Z",
            "ordinal": 0,
            "type": "session_meta",
            "payload": {"id": thread_id, "cwd": cwd},
        }
    ]
    ordinal = 0
    for idx, (u_text, a_text) in enumerate(turns or [], start=1):
        ordinal += 1
        recs.append(
            {
                "timestamp": f"2026-12-27T04:0{idx}:00.000Z",
                "ordinal": ordinal,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": f"msg-native-u-{idx}",
                    "role": "user",
                    "content": [{"type": "input_text", "text": u_text}],
                },
            }
        )
        ordinal += 1
        recs.append(
            {
                "timestamp": f"2026-12-27T04:0{idx}:05.000Z",
                "ordinal": ordinal,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": f"msg-native-a-{idx}",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": a_text}],
                },
            }
        )
    with open(rpath, "w", encoding="utf-8") as fh:
        for r in recs:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    # Also register thread in state_5.sqlite so get_thread_meta finds rollout_path
    state_db = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(str(state_db))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS threads (
            id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, updated_at INTEGER,
            created_at_ms INTEGER, updated_at_ms INTEGER, source TEXT, thread_source TEXT,
            originator TEXT, model_provider TEXT, model TEXT, cwd TEXT, title TEXT, name TEXT,
            preview TEXT, first_user_message TEXT, archived INTEGER, history_mode TEXT, tokens_used INTEGER
        )
        """
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO threads VALUES (
            ?, ?, 1798300000, 1798300010, 1798300000000, 1798300010000,
            'vscode', 'cli', 'Codex Desktop', 'openai', 'gpt-6.2-sol', ?, 'Mirror Thread',
            'Mirror Thread', 'Hello', 'Hello', 0, 'paginated', 100
        )
        """,
        (thread_id, str(rpath), cwd),
    )
    conn.commit()
    conn.close()
    return rpath


class TestNativeChatMirror(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bridge_mirror_test_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.cfg = BridgeConfig(
            bridge_home=self.tmp / "bridge",
            codex_home=self.tmp / "codex",
            agy_home=self.tmp / "agy",
            agy_config_home=self.tmp / "agy_cfg",
            codex_bin=None,  # Pure unit tests don't require external codex binary
            agentapi_bin=None,
            device_id_override="dev-mbp-mirror",
            device_name_override="MacBook Pro",
        )
        self.engine = SyncEngine(self.cfg)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_codex_rollout_mirror_anti_echo_idempotency_and_no_double_inject(self) -> None:
        cid = "agy-conv-mirror-01"
        tid = "codex-tid-mirror-01"
        rpath = _seed_codex_rollout(self.cfg.codex_home, tid, str(self.repo))
        tpath = _write_agy_transcript(
            self.cfg.agy_home,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "Remember codeword ORION-99 and fix parser.py", "created_at": "2026-12-27T05:00:00Z"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon",
                    "tool_calls": [{"name": "edit_file", "args": {"Path": "src/parser.py"}}],
                    "content": "Done! Noted ORION-99 and fixed edge case in src/parser.py.",
                    "created_at": "2026-12-27T05:00:05Z",
                },
            ],
        )

        # Binding immediately harvests AGY and mirrors natively into idle Codex rollout!
        bound = self.engine.bind_sessions(codex_thread_id=tid, agy_conversation_id=cid, workspace_path=str(self.repo))
        sid = bound["shared_id"]
        mirror_entries = bound["mirror"]["mirrored"]
        self.assertEqual(len(mirror_entries), 1)
        self.assertTrue(mirror_entries[0]["ok"])
        self.assertEqual(mirror_entries[0]["mirrored_turns"], 1)

        # Inspect rollout file (re-resolved after bridge-only rollout relocation to Turn 1's authentic date):
        # must contain structured task_started, UserMessage, AgentMessage, response_item, task_complete
        # with 10-digit Unix SECONDS on task_started/task_complete and 13-digit ms on item_completed!
        rpath_cur = self.engine.codex.resolve_rollout_path(tid)
        self.assertIsNotNone(rpath_cur)
        assert rpath_cur is not None
        raw_lines = [json.loads(ln) for ln in rpath_cur.read_text(encoding="utf-8").splitlines() if ln.strip()]
        ordinals = [r["ordinal"] for r in raw_lines]
        self.assertEqual(ordinals, list(range(len(raw_lines))))

        task_starts = [r["payload"] for r in raw_lines if r["type"] == "event_msg" and r["payload"].get("type") == "task_started"]
        task_ends = [r["payload"] for r in raw_lines if r["type"] == "event_msg" and r["payload"].get("type") == "task_complete"]
        self.assertEqual(len(task_starts), 1)
        self.assertEqual(len(task_ends), 1)
        self.assertLess(task_starts[0]["started_at"], 10**11)  # Unix seconds, NOT milliseconds!
        self.assertGreater(task_starts[0]["started_at"], 1700000000)
        self.assertLess(task_ends[0]["started_at"], 10**11)
        self.assertLess(task_ends[0]["completed_at"], 10**11)
        self.assertGreaterEqual(task_ends[0]["completed_at"], task_ends[0]["started_at"])

        user_items = [r for r in raw_lines if r["type"] == "event_msg" and r["payload"].get("type") == "item_completed" and r["payload"]["item"]["type"] == "UserMessage"]
        asst_items = [r for r in raw_lines if r["type"] == "event_msg" and r["payload"].get("type") == "item_completed" and r["payload"]["item"]["type"] == "AgentMessage"]
        self.assertEqual(len(user_items), 1)
        self.assertEqual(len(asst_items), 1)
        self.assertGreater(user_items[0]["payload"]["started_at_ms"], 10**12)
        self.assertGreater(asst_items[0]["payload"]["completed_at_ms"], 10**12)
        self.assertGreaterEqual(asst_items[0]["payload"]["completed_at_ms"], user_items[0]["payload"]["started_at_ms"])
        u_txt = user_items[0]["payload"]["item"]["content"][0]["text"]
        a_txt = asst_items[0]["payload"]["item"]["content"][0]["text"]
        self.assertIn("[Antigravity · @MacBook Pro", u_txt)
        self.assertIn("ORION-99", u_txt)
        self.assertNotIn("<USER_REQUEST>", u_txt)
        self.assertNotIn("<ADDITIONAL_METADATA>", u_txt)
        self.assertNotIn("<!--", u_txt)  # Clean visible bubbles without HTML comments!
        self.assertIn("**`Antigravity`**", a_txt)
        self.assertIn("src/parser.py", a_txt)
        self.assertNotIn("<!--", a_txt)

        # Anti-echo: reading Codex thread events back must return ZERO echoed AGY events
        self.assertEqual(self.engine.codex.read_thread_events(tid), [])

        # Idempotency: re-running mirror does NOT duplicate rollout records
        count_before = len(raw_lines)
        self.engine.mirror_to_local_peers(sid)
        rpath_cur2 = self.engine.codex.resolve_rollout_path(tid)
        self.assertIsNotNone(rpath_cur2)
        assert rpath_cur2 is not None
        count_after = len([ln for ln in rpath_cur2.read_text(encoding="utf-8").splitlines() if ln.strip()])
        self.assertEqual(count_before, count_after)

        # No double context injection: Codex UserPromptSubmit sees synced_seq already caught up!
        enter_out = process_codex_hook({"thread_id": tid}, event_override="UserPromptSubmit", config=self.cfg, engine=self.engine)
        self.assertEqual(enter_out, {})
        process_codex_hook({"thread_id": tid}, event_override="Stop", config=self.cfg, engine=self.engine)

        # Now add Turn 2 in Antigravity and fire AGY Stop hook -> auto-mirrors Turn 2 into Codex!
        # Also verify queued USER_INPUT with an enqueue timestamp EARLIER than Turn 1's reply stays strictly monotonic!
        _write_agy_transcript(
            self.cfg.agy_home,
            cid,
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\nRemember codeword ORION-99 and fix parser.py\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-27T13:00:00+08:00.\n</ADDITIONAL_METADATA>",
                    "created_at": "2026-12-27T05:00:00Z",
                },
                {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "content": "Done! Noted ORION-99 and fixed edge case in src/parser.py.", "created_at": "2026-12-27T05:05:00Z"},
                # Queued while Turn 1 was still running (05:03:00 < 05:05:00)!
                {"step_index": 2, "type": "USER_INPUT", "content": "Now write tests for parser.py", "created_at": "2026-12-27T05:03:00Z"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "content": "Added test_parser.py with 5 cases.", "created_at": "2026-12-27T05:06:10Z"},
            ],
        )
        process_agy_hook({"hookEventName": "Stop", "conversationId": cid, "transcriptPath": str(tpath)}, config=self.cfg, engine=self.engine)
        # Re-resolve rollout path because bridge-only rollout relocation may have moved it to match Turn 1's date!
        rpath_after = self.engine.codex.resolve_rollout_path(tid)
        self.assertIsNotNone(rpath_after)
        assert rpath_after is not None
        raw_lines2 = [json.loads(ln) for ln in rpath_after.read_text(encoding="utf-8").splitlines() if ln.strip()]
        user_items2 = [r for r in raw_lines2 if r["type"] == "event_msg" and r["payload"].get("type") == "item_completed" and r["payload"]["item"]["type"] == "UserMessage"]
        self.assertEqual(len(user_items2), 2)
        self.assertIn("Now write tests for parser.py", user_items2[1]["payload"]["item"]["content"][0]["text"])
        # Turn 2 MUST remain strictly after Turn 1 (zero timestamp inversions!)
        all_item_ts = [
            r["payload"]["started_at_ms"]
            for r in raw_lines2
            if r["type"] == "event_msg" and r["payload"].get("type") == "item_completed"
        ]
        self.assertEqual(all_item_ts, sorted(all_item_ts))

    def test_codex_writer_lock_defers_rollout_and_falls_back_to_prompt_hook(self) -> None:
        cid = "agy-conv-locked-01"
        tid = "codex-tid-locked-01"
        rpath = _seed_codex_rollout(self.cfg.codex_home, tid, str(self.repo))
        _write_agy_transcript(
            self.cfg.agy_home,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "Important lock-fallback fact: DELTA-42", "created_at": "2026-12-27T05:05:00Z"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "content": "Acknowledged DELTA-42.", "created_at": "2026-12-27T05:05:04Z"},
            ],
        )
        # Simulate Codex Desktop holding active writer flock during bind
        with mock.patch.object(self.engine.codex, "is_thread_writer_locked", return_value=True):
            bound = self.engine.bind_sessions(codex_thread_id=tid, agy_conversation_id=cid, workspace_path=str(self.repo))
        self.assertTrue(bound["mirror"]["mirrored"][0]["locked"])
        # Rollout file remains untouched (only session_meta)
        self.assertEqual(len(rpath.read_text(encoding="utf-8").splitlines()), 1)

        # Next Codex UserPromptSubmit STILL receives full model memory via additionalContext!
        hook_out = process_codex_hook({"thread_id": tid}, event_override="UserPromptSubmit", config=self.cfg, engine=self.engine)
        ctx = hook_out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("DELTA-42", ctx)
        self.assertIn("<peer_session_sync", ctx)

    def test_antigravity_rich_native_cards_session_start_and_zero_token_live_push(self) -> None:
        cid = "agy-conv-cards-01"
        tid = "codex-tid-cards-01"
        long_codex_reply = "A" * 500 + " — detailed multi-paragraph Codex solution with full code context!"
        _seed_codex_rollout(
            self.cfg.codex_home,
            tid,
            str(self.repo),
            turns=[("Refactor auth middleware to use Ed25519", long_codex_reply)],
        )
        bound = self.engine.bind_sessions(codex_thread_id=tid, agy_conversation_id=cid, workspace_path=str(self.repo))
        sid = bound["shared_id"]

        # 1. Antigravity SessionStart immediately surfaces the FULL rich card (no 220-char truncation!) + model memory
        ss_out = process_agy_hook({"hookEventName": "SessionStart", "conversationId": cid}, config=self.cfg, engine=self.engine)
        sys_msg = ss_out["injectSteps"][0]["systemMessage"]
        self.assertIn("<peer_session_sync", sys_msg["systemMessage"])
        self.assertIn("Ed25519", sys_msg["systemMessage"])
        umd = sys_msg["metadata"]["user_markdown"]
        self.assertIn("`Codex`", umd)
        self.assertNotIn("🟢", umd)
        self.assertIn("detailed multi-paragraph Codex solution", umd)  # Full content preserved (> 220 chars)!

        # 2. Simulate new Codex turn + zero-token live push via Sidecar
        self.engine.store.append_events(
            sid,
            [
                {
                    "dedup_key": "codex:live:u2",
                    "origin_app": APP_CODEX,
                    "origin_native_id": tid,
                    "origin_device_name": "Mac mini",
                    "model": "gpt-6.2-sol",
                    "role": "user",
                    "content_md": "Verify Ed25519 benchmark latency",
                    "created_at_ms": 1798358000000,
                },
                {
                    "dedup_key": "codex:live:a2",
                    "origin_app": APP_CODEX,
                    "origin_native_id": tid,
                    "origin_device_name": "Mac mini",
                    "model": "gpt-6.2-sol",
                    "role": "assistant",
                    "content_md": "Benchmark completed: 0.08ms/verify on Apple Silicon.",
                    "created_at_ms": 1798358005000,
                },
            ],
            advance_origin_binding=True,
        )

        # Add a second turn WITH tool calls so we verify:
        #   Turn 1 Asst -> Turn 2 User -> Turn 2 Collapsed Tool Step (<details>) -> Turn 2 Clean Asst!
        self.engine.store.append_events(
            sid,
            [
                {
                    "dedup_key": "codex:live:u3",
                    "origin_app": APP_CODEX,
                    "origin_native_id": tid,
                    "origin_device_name": "Mac mini",
                    "model": "gpt-6.2-sol",
                    "role": "user",
                    "content_md": "Compare against RSA-2048 too",
                    "created_at_ms": 1798358020000,
                },
                {
                    "dedup_key": "codex:live:t3",
                    "origin_app": APP_CODEX,
                    "origin_native_id": tid,
                    "origin_device_name": "Mac mini",
                    "model": "gpt-6.2-sol",
                    "role": "tool_summary",
                    "content_md": "run_command: pytest bench_crypto.py (exit=0, 42ms)\nedit_file: /tmp/bench_crypto.py",
                    "changed_files": ["/tmp/bench_crypto.py"],
                    "created_at_ms": 1798358022000,
                },
                {
                    "dedup_key": "codex:live:a4",
                    "origin_app": APP_CODEX,
                    "origin_native_id": tid,
                    "origin_device_name": "Mac mini",
                    "model": "gpt-6.2-sol",
                    "role": "assistant",
                    "content_md": "RSA-2048 verify is 0.42ms (5.2x slower than Ed25519).",
                    "created_at_ms": 1798358025000,
                },
            ],
            advance_origin_binding=True,
        )

        # Test Sidecar mirror push sends CLEAN Turn-1 user message (no raw HTML marker!) + pending_agy_push coordination
        self.cfg.agy_live_push_override = True
        self.cfg.agentapi_bin = "/fake/agentapi"
        sent_triggers: list[tuple[str, str]] = []
        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(self.engine.agy, "is_conversation_running", return_value=False),
            mock.patch.object(self.engine.agy, "wait_until_hydrated", return_value={"ok": True}),
            mock.patch.object(
                self.engine.agy,
                "send_message_as_user",
                side_effect=lambda conv, txt: (sent_triggers.append((conv, txt)), {"ok": True})[1],
            ),
        ):
            mres = self.engine.mirror_to_local_peers(sid)
        self.assertEqual(len(sent_triggers), 1)
        self.assertEqual(sent_triggers[0][0], cid)
        self.assertEqual(sent_triggers[0][1], "Verify Ed25519 benchmark latency")
        self.assertNotIn("<!--", sent_triggers[0][1])

        # Antigravity PreInvocation catches pending push -> injects:
        # [Turn1 Asst, Turn2 User, Turn2 Collapsed Tool Block (<details>), Turn2 Clean Asst] & terminates!
        pre_out = process_agy_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": cid,
                "invocationNum": 0,
                "lastUserInput": sent_triggers[0][1],
            },
            config=self.cfg,
            engine=self.engine,
        )
        self.assertEqual(pre_out["terminationBehavior"], "terminate")
        self.assertEqual(len(pre_out["injectSteps"]), 4)
        self.assertIn("systemMessage", pre_out["injectSteps"][0])
        self.assertNotIn("errorMessage", pre_out["injectSteps"][0])  # Clean silent zero-token push!
        self.assertIn("0.08ms/verify", pre_out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])
        self.assertIn("0.08ms/verify", pre_out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(pre_out["injectSteps"][1], {"userMessage": "Compare against RSA-2048 too"})
        # Step 2 is the separate collapsed Antigravity-style internal tool call step!
        tool_md = pre_out["injectSteps"][2]["systemMessage"]["metadata"]["user_markdown"]
        self.assertEqual(pre_out["injectSteps"][2]["systemMessage"]["systemMessage"], "")
        self.assertIn("<details>", tool_md)
        self.assertIn("run_command", tool_md)
        self.assertIn("edit_file", tool_md)
        # Step 3 is the clean final assistant answer (minimal origin badge, no raw tool clutter)!
        asst2_md = pre_out["injectSteps"][3]["systemMessage"]["metadata"]["user_markdown"]
        self.assertEqual(pre_out["injectSteps"][3]["systemMessage"]["systemMessage"], "")
        self.assertIn("RSA-2048 verify is 0.42ms", asst2_md)
        self.assertNotIn("<details>", asst2_md)

        # Antigravity Stop hook with TERMINAL_CUSTOM_HOOK does NOT harvest or echo back
        stop_out = process_agy_hook(
            {
                "hookEventName": "Stop",
                "conversationId": cid,
                "terminationReason": "TERMINAL_CUSTOM_HOOK",
            },
            config=self.cfg,
            engine=self.engine,
        )
        self.assertEqual(stop_out, {})
        # synced_seq advanced, so next user prompt does not duplicate the pushed turn
        self.assertEqual(self.engine.store.count_unsynced_peer_events(sid, APP_ANTIGRAVITY, cid), 0)

        # CRITICAL SAFETY: Even if prepare_passive_sync raises an error, mirror-push MUST fail-closed (terminate)!
        self.engine.store.register_pending_agy_push(cid, sid, skip_first_user=True)
        with mock.patch.object(self.engine, "prepare_passive_sync", side_effect=RuntimeError("simulated busy DB")):
            err_out = process_agy_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": cid,
                    "invocationNum": 0,
                    "lastUserInput": sent_triggers[0][1],
                },
                config=self.cfg,
                engine=self.engine,
            )
        self.assertEqual(err_out, {"injectSteps": [], "terminationBehavior": "terminate"})

    def test_turn_atomic_codex_harvest_and_no_synthetic_sync_record_bubbles(self) -> None:
        """Verify inProgress Codex turns are never sliced mid-turn and userless deltas never emit fake user bubbles."""
        tid = "codex-tid-atomic-01"
        cid = "agy-conv-atomic-01"
        self.cfg.codex_home.mkdir(parents=True, exist_ok=True)
        hdb = self.cfg.codex_home / "thread_history_1.sqlite"
        conn = sqlite3.connect(str(hdb))
        conn.execute(
            """
            CREATE TABLE thread_turns (
                thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER,
                status TEXT, final_agent_item_id TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE thread_items (
                thread_id TEXT, turn_id TEXT, item_id TEXT,
                rollout_ordinal INTEGER, created_at_ms INTEGER,
                item_type TEXT, item_json TEXT
            )
            """
        )
        # Turn 1: completed with intermediate commentary + tools + final answer
        conn.execute(
            "INSERT INTO thread_turns VALUES (?, 'turn-1', 1, 'completed', 'msg-final-1')",
            (tid,),
        )
        # Turn 2: still inProgress (MUST be skipped until completed!)
        conn.execute(
            "INSERT INTO thread_turns VALUES (?, 'turn-2', 10, 'inProgress', NULL)",
            (tid,),
        )
        items = [
            (tid, "turn-1", "u-1", 1, 1798370000000, "userMessage", json.dumps({"content": [{"type": "text", "text": "Audit pipeline latency"}]})),
            (tid, "turn-1", "cmd-1", 2, 1798370001000, "commandExecution", json.dumps({"command": "pytest -q", "exitCode": 0})),
            (tid, "turn-1", "msg-mid-1", 3, 1798370002000, "agentMessage", json.dumps({"text": "Intermediate check: 168 tests passed, checking stage 2 next."})),
            (tid, "turn-1", "msg-final-1", 4, 1798370005000, "agentMessage", json.dumps({"text": "Final conclusion: bottleneck is stage 2 tokenizer caching."})),
            # In-progress turn 2 items
            (tid, "turn-2", "u-2", 10, 1798370010000, "userMessage", json.dumps({"content": [{"type": "text", "text": "Optimize stage 2"}]})),
            (tid, "turn-2", "cmd-2", 11, 1798370011000, "commandExecution", json.dumps({"command": "python bench.py"})),
            (tid, "turn-2", "msg-mid-2", 12, 1798370012000, "agentMessage", json.dumps({"text": "Still running benchmark..."})),
        ]
        conn.executemany("INSERT INTO thread_items VALUES (?,?,?,?,?,?,?)", items)
        conn.commit()
        conn.close()

        # 1. Harvester skips inProgress turn-2 completely & folds msg-mid-1 into tool_summary!
        evs = self.engine.codex.read_thread_events(tid)
        self.assertEqual([e["turn_id"] for e in evs], ["turn-1", "turn-1", "turn-1"])
        roles = [e["role"] for e in evs]
        self.assertEqual(roles, ["user", "tool_summary", "assistant"])
        self.assertIn("progress: Intermediate check", evs[1]["content_md"])
        self.assertEqual(evs[2]["content_md"], "Final conclusion: bottleneck is stage 2 tokenizer caching.")

        # 2. Rendered Antigravity injectSteps collapse tools + intermediate progress into ONE <details> block!
        from codex_agy_bridge.security import build_agy_inject_steps
        ev_with_seq = [{**e, "seq": idx + 1} for idx, e in enumerate(evs)]
        steps, _ = build_agy_inject_steps("sh-atomic", ev_with_seq, "<peer_session_sync/>", skip_first_user=True)
        self.assertEqual(len(steps), 2)  # 1 collapsed <details> step + 1 clean final answer
        tool_md = steps[0]["systemMessage"]["metadata"]["user_markdown"]
        asst_md = steps[1]["systemMessage"]["metadata"]["user_markdown"]
        self.assertIn("<details>", tool_md)
        self.assertIn("1 条阶段进度", tool_md)
        self.assertIn("Intermediate check", tool_md)
        self.assertIn("Final conclusion: bottleneck is stage 2", asst_md)
        self.assertNotIn("Intermediate check", asst_md)

        # 3. Userless/orphan tool_summary or assistant-only deltas NEVER trigger `[Codex 同步记录]` send-message!
        _write_agy_transcript(
            self.cfg.agy_home,
            cid,
            [{"step_index": 0, "type": "USER_INPUT", "content": "Audit pipeline latency", "created_at": "2026-12-27T10:00:00Z"}],
        )
        bound = self.engine.bind_sessions(codex_thread_id=tid, agy_conversation_id=cid, workspace_path=str(self.repo))
        sid = bound["shared_id"]
        # Mark all existing events already synced to AGY, then append an orphan assistant-only delta
        latest = int((self.engine.store.get_shared_session(sid) or {}).get("latest_seq") or 0)
        self.engine.store.update_binding_cursors(APP_ANTIGRAVITY, cid, synced_seq=latest)
        self.engine.store.append_events(
            sid,
            [
                {
                    "dedup_key": "codex:orphan:a9",
                    "origin_app": APP_CODEX,
                    "origin_native_id": tid,
                    "role": "assistant",
                    "content_md": "Mid-turn note without user message",
                    "created_at_ms": 1798370020000,
                }
            ],
            advance_origin_binding=True,
        )
        self.cfg.agy_live_push_override = True
        self.cfg.agentapi_bin = "/fake/agentapi"
        sent_triggers: list[str] = []
        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(self.engine.agy, "is_conversation_running", return_value=False),
            mock.patch.object(self.engine.agy, "send_message_as_user", side_effect=lambda c, t: (sent_triggers.append(t), {"ok": True})[1]),
        ):
            mres = self.engine.mirror_to_local_peers(sid, force_agy_push=True)

        # ZERO fake `[Codex 同步记录]` user messages sent!
        self.assertEqual(sent_triggers, [])
        ag_m = next(r for r in mres["mirrored"] if r["app_kind"] == APP_ANTIGRAVITY)
        self.assertTrue(ag_m["skipped"])
        self.assertEqual(ag_m["reason"], "deferred_no_user_bubble_live_push")

        # 4. Default `agy_live_push_mode = "initial_only"` keeps ongoing updates silent (0 blue dots!)
        #    even when a brand-new completed user+assistant Codex turn arrives on an already-hydrated AGY chat!
        self.cfg.agy_live_push_override = None
        self.engine.configure_auto_sync(agy_live_push_mode="initial_only")
        self.assertEqual(self.cfg.agy_live_push_mode, "initial_only")
        self.engine.store.append_events(
            sid,
            [
                {
                    "dedup_key": "codex:silent:u10",
                    "origin_app": APP_CODEX,
                    "origin_native_id": tid,
                    "role": "user",
                    "content_md": "Follow-up question in Codex",
                    "created_at_ms": 1798370030000,
                },
                {
                    "dedup_key": "codex:silent:a10",
                    "origin_app": APP_CODEX,
                    "origin_native_id": tid,
                    "role": "assistant",
                    "content_md": "Follow-up answer from Codex",
                    "created_at_ms": 1798370035000,
                },
            ],
            advance_origin_binding=True,
        )
        sent_triggers.clear()
        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(self.engine.agy, "is_conversation_running", return_value=False),
            mock.patch.object(self.engine.agy, "send_message_as_user", side_effect=lambda c, t: (sent_triggers.append(t), {"ok": True})[1]),
        ):
            silent_res = self.engine.mirror_to_local_peers(sid)
        self.assertEqual(sent_triggers, [])
        ag_s = next(r for r in silent_res["mirrored"] if r["app_kind"] == APP_ANTIGRAVITY)
        self.assertTrue(ag_s["skipped"])
        self.assertEqual(ag_s["reason"], "silent_initial_only_mode")

        # 5. Non-dict JSON lines in Codex rollout files MUST NOT crash _rollout_has_native_turns / Auto-Sync!
        bad_rollout = self.tmp / "rollout-non-dict.jsonl"
        bad_rollout.write_text('0\n"str"\n[1,2,3]\n{"type":"session_meta","payload":{"id":"x"}}\n', encoding="utf-8")
        self.assertFalse(self.engine.codex._rollout_has_native_turns(bad_rollout))

        # 6. Leading orphan tool_summary before a real user turn MUST NOT block explicit/always live push
        #    and build_agy_inject_steps(skip_first_user=True) MUST skip that first user bubble (no duplicate)!
        ev_lead = [
            {"seq": 1, "origin_app": APP_CODEX, "origin_native_id": tid, "role": "tool_summary", "content_md": "run_command: ls", "created_at_ms": 1798370000000},
            {"seq": 2, "origin_app": APP_CODEX, "origin_native_id": tid, "role": "user", "content_md": "Analyze error causes", "created_at_ms": 1798370010000},
            {"seq": 3, "origin_app": APP_CODEX, "origin_native_id": tid, "role": "assistant", "content_md": "Found 2 root causes.", "created_at_ms": 1798370015000},
        ]
        st_lead, _ = build_agy_inject_steps("sh-lead", ev_lead, "<peer_session_sync/>", skip_first_user=True)
        self.assertFalse(any("userMessage" in s for s in st_lead))
        self.assertTrue(any("Found 2 root causes." in (s.get("systemMessage", {}).get("metadata", {}).get("user_markdown", "")) for s in st_lead))

    def test_agy_authentic_create_time_monotonic_queued_prompts_and_zst_rollout_sync(self) -> None:
        """Verify AGY created_at_ms uses authentic creation time (not last_user_input_time), queued prompts stay monotonic, and .jsonl.zst rollouts sync cleanly."""
        cid = "agy-ts-auth-01"
        _write_agy_transcript(
            self.cfg.agy_home,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "Initial question Dec 20", "created_at": "2026-12-20T08:00:00Z"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4", "content": "Answer 1 finished at 08:10", "created_at": "2026-12-20T08:10:00Z"},
                # Queued while Answer 1 was still running (08:05 < 08:10)!
                {"step_index": 2, "type": "USER_INPUT", "content": "Follow-up queued at 08:05", "created_at": "2026-12-20T08:05:00Z"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "model": "gemini-4", "content": "Answer 2 finished at 08:12", "created_at": "2026-12-20T08:12:00Z"},
            ],
        )
        # Seed conversation_summaries.db where last_user_input_time is Dec 29 (much later than Dec 20!)
        self.cfg.agy_summaries_db.parent.mkdir(parents=True, exist_ok=True)
        sconn = sqlite3.connect(str(self.cfg.agy_summaries_db))
        sconn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_summaries (
                conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, step_count INTEGER,
                last_modified_time TEXT, workspace_uris TEXT, status TEXT, source TEXT,
                project_id TEXT, agent_name TEXT, last_user_input_time TEXT,
                killed INTEGER, parent_conversation_id TEXT, nesting_depth INTEGER
            )
            """
        )
        sconn.execute(
            """
            INSERT INTO conversation_summaries VALUES (
                ?, 'Auth Time Chat', 'Initial question', 4,
                '2026-12-29T08:00:00Z', ?, 'IDLE', 'Antigravity App',
                'proj-1', 'agent', '2026-12-29T07:59:00Z', 0, '', 0
            )
            """,
            (cid, json.dumps([str(self.repo)])),
        )
        sconn.commit()
        sconn.close()

        meta = self.engine.agy.get_conversation_meta(cid)
        self.assertIsNotNone(meta)
        assert meta is not None
        # created_at_ms MUST come from transcript's Dec 20 start (NOT Dec 29 last_user_input_time!)
        self.assertEqual(meta["created_at_ms"], 1797753600000)

        # Queued USER_INPUT at 08:05 MUST be clamped after Answer 1 (08:10) so causal_order never swaps them!
        evs = self.engine.agy.read_conversation_events(cid)
        self.assertEqual([e["role"] for e in evs], ["user", "assistant", "user", "assistant"])
        ts_list = [e["created_at_ms"] for e in evs]
        self.assertEqual(ts_list, sorted(ts_list))
        self.assertGreater(evs[2]["created_at_ms"], evs[1]["created_at_ms"])

        # Verify .jsonl.zst compressed rollout resolution & timestamp relocation
        tid_zst = "codex-zst-01"
        rpath_raw = _seed_codex_rollout(self.cfg.codex_home, tid_zst, str(self.repo))
        zst_path = Path(str(rpath_raw) + ".zst")
        zst_path.write_bytes(b"fake-zst-payload")
        rpath_raw.unlink()
        found = self.engine.codex.resolve_rollout_file(tid_zst)
        self.assertEqual(found, (zst_path, True))
        # Seed bridge-only thread_history so _rollout_has_native_turns recognizes bridge-only .zst safely
        hconn = sqlite3.connect(str(self.cfg.codex_history_db))
        hconn.execute("CREATE TABLE IF NOT EXISTS thread_turns (thread_id TEXT, turn_id TEXT)")
        hconn.execute("INSERT INTO thread_turns VALUES (?, 'bridge-sync-zst-1-2')", (tid_zst,))
        hconn.commit()
        hconn.close()
        ts_res = self.engine.codex.sync_thread_timestamps(
            tid_zst,
            created_at_ms=1797753600000,
            updated_at_ms=1797754320000,
        )
        self.assertTrue(ts_res.get("ok"))
        self.assertTrue(ts_res.get("relocated"))
        # Relocated .zst file sits under 2026/12/20 while state_5.sqlite stores canonical `.jsonl` path
        self.assertIn("/2026/12/20/", str(ts_res["rollout_path"]))
        self.assertTrue(str(ts_res["rollout_path"]).endswith(".jsonl"))
        self.assertTrue(Path(str(ts_res["rollout_path"]) + ".zst").is_file())

    def test_codex_rollout_chronological_splice_and_agents_md_filter(self) -> None:
        """Verify earlier peer turns splice into exact chronological turn boundaries (never appended to bottom) and AGENTS.md wrappers are ignored."""
        tid = "codex-splice-01"
        sessions_dir = self.cfg.codex_home / "sessions" / "2026" / "12" / "29"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        rpath = sessions_dir / f"rollout-2026-12-29T16-41-33-{tid}.jsonl"

        # Seed a realistic Codex rollout with Turn 1 (Dec 29 16:41+08 = 08:41Z),
        # Turn 2 (Dec 30 10:56+08 = 02:56Z) preceded by thread_settings_applied and followed by async item_completed!
        t1_s = 1798533693  # 2026-12-29T08:41:33Z
        t1_e = 1798535883  # 2026-12-29T09:18:03Z
        t2_s = 1798599385  # 2026-12-30T02:56:25Z
        t2_e = 1798601676  # 2026-12-30T03:34:36Z
        raw_recs = [
            {"ordinal": 0, "timestamp": "2026-12-29T08:41:33.000Z", "type": "session_meta", "payload": {"id": tid, "cwd": str(self.repo)}},
            {"ordinal": 1, "timestamp": "2026-12-29T08:41:33.000Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "native-t1", "started_at": t1_s}},
            {"ordinal": 2, "timestamp": "2026-12-29T08:41:33.100Z", "type": "response_item", "payload": {"type": "message", "id": "msg-sys-agents", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n<INSTRUCTIONS>do not leak</INSTRUCTIONS>"}]}},
            {"ordinal": 3, "timestamp": "2026-12-29T08:41:33.200Z", "type": "response_item", "payload": {"type": "message", "id": "msg-u1", "role": "user", "content": [{"type": "input_text", "text": "Native Turn 1 prompt"}]}},
            {"ordinal": 4, "timestamp": "2026-12-29T09:18:03.000Z", "type": "response_item", "payload": {"type": "message", "id": "msg-a1", "role": "assistant", "content": [{"type": "output_text", "text": "Native Turn 1 reply"}]}},
            {"ordinal": 5, "timestamp": "2026-12-29T09:18:03.500Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "native-t1", "started_at": t1_s, "completed_at": t1_e, "duration_ms": (t1_e - t1_s) * 1000}},
            {"ordinal": 6, "timestamp": "2026-12-30T02:56:25.900Z", "type": "event_msg", "payload": {"type": "thread_settings_applied"}},
            {"ordinal": 7, "timestamp": "2026-12-30T02:56:25.980Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "native-t2", "started_at": t2_s}},
            {"ordinal": 8, "timestamp": "2026-12-30T02:56:26.100Z", "type": "response_item", "payload": {"type": "message", "id": "msg-u2", "role": "user", "content": [{"type": "input_text", "text": "Native Turn 2 prompt"}]}},
            {"ordinal": 9, "timestamp": "2026-12-30T03:34:36.000Z", "type": "response_item", "payload": {"type": "message", "id": "msg-a2", "role": "assistant", "content": [{"type": "output_text", "text": "Native Turn 2 reply"}]}},
            {"ordinal": 10, "timestamp": "2026-12-30T03:34:36.500Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "native-t2", "started_at": t2_s, "completed_at": t2_e, "duration_ms": (t2_e - t2_s) * 1000}},
            {"ordinal": 11, "timestamp": "2026-12-30T03:34:38.000Z", "type": "event_msg", "payload": {"type": "item_completed", "turn_id": "native-t2", "item": {"type": "UserMessage", "id": "async-t2"}}},
        ]
        rpath.write_text("\n".join(json.dumps(r) for r in raw_recs) + "\n", encoding="utf-8")
        # Register in state_5.sqlite
        sconn = sqlite3.connect(str(self.cfg.codex_state_db))
        sconn.execute(
            """
            CREATE TABLE IF NOT EXISTS threads (
                id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, updated_at INTEGER,
                created_at_ms INTEGER, updated_at_ms INTEGER, recency_at INTEGER, recency_at_ms INTEGER,
                source TEXT, thread_source TEXT, originator TEXT, model_provider TEXT, model TEXT,
                cwd TEXT, title TEXT, name TEXT, preview TEXT, first_user_message TEXT, archived INTEGER,
                history_mode TEXT, tokens_used INTEGER
            )
            """
        )
        sconn.execute(
            "INSERT OR REPLACE INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'vscode', 'user', 'Codex Desktop', 'openai', 'gpt-6', ?, 'Splice Test', 'Splice Test', 'Native Turn 1', 'Native Turn 1', 0, 'paginated', 100)",
            (tid, str(rpath), t1_s, t2_e, t1_s * 1000, t2_e * 1000, t2_e, t2_e * 1000, str(self.repo)),
        )
        sconn.commit()
        sconn.close()

        # 1. Verify `# AGENTS.md instructions` wrapper is filtered out when reading rollout
        harvested = self.engine.codex._read_from_rollout_file(tid, rpath, "Codex", "gpt-6", 50)
        self.assertFalse(any("AGENTS.md" in e["content_md"] for e in harvested))
        self.assertEqual([e["content_md"] for e in harvested if e["role"] == "user"], ["Native Turn 1 prompt", "Native Turn 2 prompt"])

        # 2. Mirror an Antigravity turn from Dec 29 21:39+08 (= 13:39Z, strictly BETWEEN Turn 1 and Turn 2!)
        mid_events = [
            {
                "seq": 10,
                "origin_app": APP_ANTIGRAVITY,
                "origin_native_id": "agy-mid-01",
                "origin_device_name": "Mac mini",
                "role": "user",
                "content_md": "Antigravity mid-session continuation at 21:39",
                "created_at_ms": 1798551599000,  # 2026-12-29T13:39:59Z
            },
            {
                "seq": 11,
                "origin_app": APP_ANTIGRAVITY,
                "origin_native_id": "agy-mid-01",
                "origin_device_name": "Mac mini",
                "model": "gemini-4-neon",
                "role": "assistant",
                "content_md": "Antigravity completed work at 22:02",
                "created_at_ms": 1798552952000,  # 2026-12-29T14:02:32Z
            },
        ]
        mres = self.engine.codex.mirror_events_to_rollout(
            thread_id=tid,
            shared_id="shared-splice-01",
            events=mid_events,
            refresh_projection=False,
        )
        self.assertTrue(mres.get("ok"))
        self.assertTrue(mres.get("spliced"))
        self.assertEqual(mres.get("mirrored_turns"), 1)

        # Verify exact chronological turn order in rollout AND unbroken native turn boundaries!
        objs = [json.loads(ln) for ln in rpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual([o["ordinal"] for o in objs], list(range(len(objs))))
        started_turns = [
            (o["payload"]["turn_id"], o["payload"]["started_at"])
            for o in objs
            if o.get("type") == "event_msg" and o.get("payload", {}).get("type") == "task_started"
        ]
        self.assertEqual(len(started_turns), 3)
        self.assertEqual(started_turns[0][0], "native-t1")
        self.assertTrue(started_turns[1][0].startswith(BRIDGE_MIRROR_TURN_PREFIX))
        self.assertEqual(started_turns[2][0], "native-t2")
        self.assertLess(started_turns[0][1], started_turns[1][1])
        self.assertLess(started_turns[1][1], started_turns[2][1])

        # Verify Turn 2's thread_settings_applied lead-in stayed immediately ahead of native-t2
        t2_idx = next(i for i, o in enumerate(objs) if o.get("type") == "event_msg" and o.get("payload", {}).get("type") == "task_started" and o["payload"].get("turn_id") == "native-t2")
        self.assertEqual(objs[t2_idx - 1]["payload"]["type"], "thread_settings_applied")
        # Verify Turn 2's async post-turn item_completed stayed at the end of native-t2
        self.assertEqual(objs[-1]["payload"]["type"], "item_completed")
        self.assertEqual(objs[-1]["payload"]["turn_id"], "native-t2")
        # Verify updated_at_ms did NOT regress backwards to 22:02 (kept Turn 2's 03:34Z)!
        meta_after = self.engine.codex.get_thread_meta(tid)
        self.assertIsNotNone(meta_after)
        assert meta_after is not None
        self.assertGreaterEqual(int(meta_after["updated_at_ms"]), t2_e * 1000)

    def test_multi_device_hub_push_auto_mirrors_into_remote_codex_rollout(self) -> None:
        # Mac mini Hub (has local Codex thread) + MacBook Pro Spoke (runs Antigravity)
        mini_root = self.tmp / "mini"
        mbp_root = self.tmp / "mbp"
        mini_cfg = BridgeConfig(
            bridge_home=mini_root / "bridge",
            codex_home=mini_root / "codex",
            agy_home=mini_root / "agy",
            codex_bin=None,
            device_id_override="dev-mac-mini",
            device_name_override="Mac mini",
        )
        mini_cfg.save_remote_config(RemoteSyncConfig(mode="hub", hub_host="127.0.0.1", hub_port=0, sync_token="tok-mirror-hub"))
        mini_engine = SyncEngine(mini_cfg)

        mini_codex_tid = "codex-mini-thread-01"
        mini_rpath = _seed_codex_rollout(mini_cfg.codex_home, mini_codex_tid, str(self.repo))
        sess = mini_engine.bind_sessions(codex_thread_id=mini_codex_tid, title="Cross-Mac Feature", workspace_path=str(self.repo))
        sid = sess["shared_id"]

        daemon = BridgeDaemon(config=mini_cfg, engine=mini_engine, host="127.0.0.1", port=0, enable_bg_sync=False)
        hub_port = daemon.start_background()
        try:
            mbp_cfg = BridgeConfig(
                bridge_home=mbp_root / "bridge",
                codex_home=mbp_root / "codex",
                agy_home=mbp_root / "agy",
                codex_bin=None,
                device_id_override="dev-mbp",
                device_name_override="MacBook Pro",
            )
            mbp_cfg.save_remote_config(
                RemoteSyncConfig(mode="spoke", hub_url=f"http://127.0.0.1:{hub_port}", sync_token="tok-mirror-hub")
            )
            mbp_engine = SyncEngine(mbp_cfg)
            self.assertTrue(mbp_engine.remote.sync_once()["ok"])

            # MBP binds its Antigravity conversation to the SAME shared_id and completes a turn!
            mbp_agy_cid = "agy-mbp-conv-01"
            tpath = _write_agy_transcript(
                mbp_cfg.agy_home,
                mbp_agy_cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "content": "From MBP Antigravity: switch cache to LRU", "created_at": "2026-12-27T06:00:00Z"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "content": "Switched cache to bounded LRU on MBP.", "created_at": "2026-12-27T06:00:08Z"},
                ],
            )
            mbp_engine.bind_sessions(agy_conversation_id=mbp_agy_cid, shared_id=sid, workspace_path=str(self.repo))
            # Push completed turn to Mac mini Hub
            mbp_engine.complete_turn_exit(APP_ANTIGRAVITY, mbp_agy_cid, explicit_transcript_path=str(tpath))

            # Give Mac mini's async mirror thread a brief moment to write into Mac mini's Codex rollout
            deadline = time.time() + 3.0
            mirrored = False
            resolved_mini_rp: Path | None = None
            while time.time() < deadline:
                resolved_mini_rp = mini_engine.codex.resolve_rollout_path(mini_codex_tid)
                if resolved_mini_rp and resolved_mini_rp.is_file():
                    txt = resolved_mini_rp.read_text(encoding="utf-8")
                    if "From MBP Antigravity: switch cache to LRU" in txt:
                        mirrored = True
                        break
                time.sleep(0.05)

            self.assertTrue(mirrored, "Mac mini Codex rollout did not receive auto-mirrored MBP Antigravity turn!")
            assert resolved_mini_rp is not None
            mini_lines = [json.loads(ln) for ln in resolved_mini_rp.read_text(encoding="utf-8").splitlines() if ln.strip()]
            user_bubbles = [
                r["payload"]["item"]["content"][0]["text"]
                for r in mini_lines
                if r["type"] == "event_msg"
                and r["payload"].get("type") == "item_completed"
                and r["payload"]["item"]["type"] == "UserMessage"
            ]
            self.assertEqual(len(user_bubbles), 1)
            self.assertIn("[Antigravity · @MacBook Pro", user_bubbles[0])
            self.assertIn("switch cache to LRU", user_bubbles[0])
        finally:
            daemon.stop()


class TestRealCodexNativeProjectionE2E(unittest.TestCase):
    """Runs against real local `codex app-server` in an isolated temp CODEX_HOME when available."""

    def test_real_codex_handoff_projects_native_ui_bubbles(self) -> None:
        codex_bin = BridgeConfig().codex_bin
        if not codex_bin:
            self.skipTest("codex CLI not installed in this environment")

        tmp = Path(tempfile.mkdtemp(prefix="bridge_real_codex_mirror_"))
        try:
            repo = tmp / "repo"
            repo.mkdir()
            cfg = BridgeConfig(
                bridge_home=tmp / "bridge",
                codex_home=tmp / "codex_home",
                agy_home=tmp / "agy_home",
                codex_bin=codex_bin,
                device_id_override="dev-e2e-mbp",
                device_name_override="MacBook Pro",
            )
            eng = SyncEngine(cfg)
            cid = "agy-real-e2e-01"
            _write_agy_transcript(
                cfg.agy_home,
                cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "content": "Codeword ZENITH-2026: design the WebSocket heartbeat", "created_at": "2026-12-27T07:00:00Z"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "content": "Designed 15s ping/pong heartbeat for ZENITH-2026.", "created_at": "2026-12-27T07:00:06Z"},
                ],
            )
            ho = eng.handoff(
                target_app=APP_CODEX,
                source_app=APP_ANTIGRAVITY,
                source_native_id=cid,
                workspace_path=str(repo),
            )
            self.assertTrue(ho.get("ok"), f"handoff failed: {ho}")
            tid = ho["target_native_id"]
            self.assertEqual(ho["mirror"]["mirrored_turns"], 1)
            self.assertTrue(ho["mirror"]["projected"])

            # Verify Codex's OWN thread_history_1.sqlite now contains real projected native chat bubbles
            # with Unix SECONDS in thread_turns (NOT 13-digit ms -> Year 58958!) and ms in thread_items!
            hist_db = cfg.codex_history_db
            self.assertTrue(hist_db.is_file(), "thread_history_1.sqlite not created by Codex projector")
            conn = sqlite3.connect(f"file:{hist_db}?mode=ro", uri=True)
            turns = conn.execute(
                "SELECT turn_id, status, started_at, completed_at FROM thread_turns WHERE thread_id = ?",
                (tid,),
            ).fetchall()
            items = conn.execute(
                "SELECT item_type, item_json, started_at_ms, completed_at_ms FROM thread_items WHERE thread_id = ? ORDER BY rollout_ordinal ASC",
                (tid,),
            ).fetchall()
            conn.close()

            self.assertEqual(len(turns), 1)
            self.assertTrue(turns[0][0].startswith(BRIDGE_MIRROR_TURN_PREFIX))
            self.assertGreater(int(turns[0][2]), 1700000000)
            self.assertLess(int(turns[0][2]), 10**11)  # 10-digit Unix seconds!
            self.assertGreater(int(turns[0][3]), 1700000000)
            self.assertLess(int(turns[0][3]), 10**11)
            self.assertEqual([i[0] for i in items], ["userMessage", "agentMessage"])
            self.assertGreater(int(items[0][2] or 0), 10**12)
            self.assertGreater(int(items[1][3] or 0), 10**12)
            self.assertIn("[Antigravity · @MacBook Pro", items[0][1])
            self.assertIn("ZENITH-2026", items[0][1])
            self.assertIn("**`Antigravity`**", items[1][1])
            self.assertIn("15s ping/pong heartbeat", items[1][1])

            # Verify repair_mirrored_thread heals legacy 13-digit ms rows back to 10-digit seconds!
            rpath = eng.codex.resolve_rollout_path(tid)
            self.assertIsNotNone(rpath)
            assert rpath is not None
            corrupted = []
            for ln in rpath.read_text(encoding="utf-8").splitlines():
                obj = json.loads(ln)
                pl = obj.get("payload")
                if isinstance(pl, dict) and pl.get("type") in ("task_started", "task_complete"):
                    if "started_at" in pl:
                        pl["started_at"] = int(pl["started_at"]) * 1000
                    if "completed_at" in pl:
                        pl["completed_at"] = int(pl["completed_at"]) * 1000
                corrupted.append(json.dumps(obj, ensure_ascii=False))
            rpath.write_text("\n".join(corrupted) + "\n", encoding="utf-8")
            rep = eng.codex.repair_mirrored_thread(tid)
            self.assertTrue(rep.get("ok"), f"repair failed: {rep}")
            self.assertTrue(rep.get("reprojected"))
            conn = sqlite3.connect(f"file:{hist_db}?mode=ro", uri=True)
            fixed_turn = conn.execute("SELECT started_at, completed_at FROM thread_turns WHERE thread_id = ?", (tid,)).fetchone()
            conn.close()
            self.assertLess(int(fixed_turn[0]), 10**11)
            self.assertLess(int(fixed_turn[1]), 10**11)

            # Verify anti-echo: reading Codex thread back yields ZERO echoed events!
            self.assertEqual(eng.codex.read_thread_events(tid), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_real_codex_historical_timestamp_sync_and_sort_order(self) -> None:
        """Verify synced AGY chats preserve exact historical timestamps & sort order across all Codex sortKeys."""
        codex_bin = BridgeConfig().codex_bin
        if not codex_bin:
            self.skipTest("codex CLI not installed in this environment")

        tmp = Path(tempfile.mkdtemp(prefix="bridge_real_codex_ts_"))
        try:
            repo = tmp / "repo"
            repo.mkdir()
            cfg = BridgeConfig(
                bridge_home=tmp / "bridge",
                codex_home=tmp / "codex_home",
                agy_home=tmp / "agy_home",
                codex_bin=codex_bin,
                device_id_override="dev-e2e-ts",
                device_name_override="Mac mini",
            )
            eng = SyncEngine(cfg)

            # Create NEWER AGY chat (1d ago) FIRST, then OLDER AGY chat (5d ago) SECOND,
            # to prove Codex sorting follows historical timestamps rather than sync wall-clock!
            cid_1d = "agy-hist-1d"
            cid_5d = "agy-hist-5d"
            _write_agy_transcript(
                cfg.agy_home,
                cid_1d,
                [
                    {"step_index": 0, "type": "USER_INPUT", "content": "1 day ago prompt", "created_at": "2026-12-26T09:00:00Z"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4", "content": "1 day ago reply", "created_at": "2026-12-26T09:01:00Z"},
                ],
            )
            _write_agy_transcript(
                cfg.agy_home,
                cid_5d,
                [
                    {"step_index": 0, "type": "USER_INPUT", "content": "5 days ago prompt", "created_at": "2026-12-22T09:00:00Z"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4", "content": "5 days ago reply", "created_at": "2026-12-22T09:01:00Z"},
                ],
            )

            ho_1d = eng.handoff(target_app=APP_CODEX, source_app=APP_ANTIGRAVITY, source_native_id=cid_1d, workspace_path=str(repo))
            time.sleep(0.5)
            ho_5d = eng.handoff(target_app=APP_CODEX, source_app=APP_ANTIGRAVITY, source_native_id=cid_5d, workspace_path=str(repo))
            self.assertTrue(ho_1d.get("ok") and ho_5d.get("ok"))

            tid_1d = ho_1d["target_native_id"]
            tid_5d = ho_5d["target_native_id"]

            # Re-badging title via thread/name/set MUST NOT clobber historical timestamps back to now!
            eng.sync_session_title_badges(ho_5d["shared_id"], force=True)

            res_list, err = eng.codex._run_rpc_session(
                [
                    ("thread/list", {"sortKey": "updated_at", "limit": 10}),
                    ("thread/list", {"sortKey": "recency_at", "limit": 10}),
                    ("thread/list", {"sortKey": "created_at", "limit": 10}),
                ],
                timeout_sec=15.0,
            )
            self.assertIsNone(err)
            for idx, sort_key in enumerate(("updated_at", "recency_at", "created_at")):
                data = (res_list[idx].get("result") or {}).get("data") or []
                ids = [d.get("id") for d in data]
                self.assertIn(tid_1d, ids)
                self.assertIn(tid_5d, ids)
                by_id = {d["id"]: d for d in data}
                # Dec 26 (1d ago) MUST carry strictly newer timestamps than Dec 22 (5d ago) across all sortKeys!
                self.assertGreater(
                    int(by_id[tid_1d]["createdAt"]),
                    int(by_id[tid_5d]["createdAt"]),
                    f"createdAt mismatch on sortKey={sort_key}: {by_id}",
                )
                self.assertGreater(
                    int(by_id[tid_1d]["updatedAt"]),
                    int(by_id[tid_5d]["updatedAt"]),
                    f"updatedAt mismatch on sortKey={sort_key}: {by_id}",
                )
                self.assertGreater(
                    int(by_id[tid_1d]["recencyAt"]),
                    int(by_id[tid_5d]["recencyAt"]),
                    f"recencyAt mismatch on sortKey={sort_key}: {by_id}",
                )
                # ALL THREE sortKeys (`updated_at`, `recency_at`, AND `created_at`!) MUST sort
                # 1d-ago strictly ahead of 5d-ago even when synced out of order!
                self.assertLess(
                    ids.index(tid_1d),
                    ids.index(tid_5d),
                    f"1d-ago thread did not sort ahead of 5d-ago thread for sortKey={sort_key}",
                )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_real_codex_chronological_turn_splice_and_reprojection(self) -> None:
        """Verify real codex app-server projects spliced interleaved turns and repair_mirrored_thread reorders out-of-order turns."""
        codex_bin = BridgeConfig().codex_bin
        if not codex_bin:
            self.skipTest("codex CLI not installed in this environment")

        tmp = Path(tempfile.mkdtemp(prefix="bridge_real_codex_splice_"))
        try:
            repo = tmp / "repo"
            repo.mkdir()
            cfg = BridgeConfig(
                bridge_home=tmp / "bridge",
                codex_home=tmp / "codex_home",
                agy_home=tmp / "agy_home",
                codex_bin=codex_bin,
                device_id_override="dev-e2e-splice",
                device_name_override="Mac mini",
            )
            eng = SyncEngine(cfg)

            created = eng.codex.create_thread_with_context(cwd=str(repo), title="Interleaved Chronology")
            self.assertTrue(created.get("ok"), f"create failed: {created}")
            tid = created["thread_id"]
            rpath = eng.codex.resolve_rollout_path(tid)
            self.assertIsNotNone(rpath)
            assert rpath is not None

            # Seed Turn 1 (Dec 29 08:41Z) and Turn 2 (Dec 30 02:56Z) into rollout and project
            t1_ms, t1_end = 1798533693000, 1798535883000
            t2_ms, t2_end = 1798599385000, 1798601676000
            mid_ms, mid_end = 1798551599000, 1798552952000

            def _mk_native(turn_id: str, s_ms: int, e_ms: int, u_txt: str, a_txt: str, start_ord: int) -> list[dict]:
                ts_s = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(s_ms / 1000.0))
                ts_e = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(e_ms / 1000.0))
                return [
                    {"ordinal": start_ord, "timestamp": ts_s, "type": "event_msg", "payload": {"type": "task_started", "turn_id": turn_id, "root_turn_id": turn_id, "started_at": s_ms // 1000, "turn_attribution": {"turn_id": turn_id, "turn_trigger": "composer", "root_turn_id": turn_id}}},
                    {"ordinal": start_ord + 1, "timestamp": ts_s, "type": "response_item", "payload": {"type": "message", "id": f"msg-u-{turn_id}", "role": "user", "content": [{"type": "input_text", "text": u_txt}]}},
                    {"ordinal": start_ord + 2, "timestamp": ts_s, "type": "event_msg", "payload": {"type": "item_completed", "thread_id": tid, "turn_id": turn_id, "started_at_ms": s_ms, "completed_at_ms": s_ms, "item": {"type": "UserMessage", "id": f"u-{turn_id}", "content": [{"type": "text", "text": u_txt, "text_elements": []}]}}},
                    {"ordinal": start_ord + 3, "timestamp": ts_e, "type": "event_msg", "payload": {"type": "item_completed", "thread_id": tid, "turn_id": turn_id, "started_at_ms": e_ms, "completed_at_ms": e_ms, "item": {"type": "AgentMessage", "id": f"a-{turn_id}", "content": [{"type": "Text", "text": a_txt}], "phase": "final_answer"}}},
                    {"ordinal": start_ord + 4, "timestamp": ts_e, "type": "response_item", "payload": {"type": "message", "status": "completed", "id": f"msg-a-{turn_id}", "role": "assistant", "content": [{"type": "output_text", "text": a_txt}], "phase": "final_answer"}},
                    {"ordinal": start_ord + 5, "timestamp": ts_e, "type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn_id, "root_turn_id": turn_id, "last_agent_message": a_txt, "started_at": s_ms // 1000, "completed_at": e_ms // 1000, "duration_ms": e_ms - s_ms}},
                ]

            with open(rpath, "a", encoding="utf-8") as wf:
                for rec in _mk_native("native-turn-1", t1_ms, t1_end, "Step 1 at Dec 29 16:41", "Reply 1", 10):
                    wf.write(json.dumps(rec) + "\n")
                for rec in _mk_native("native-turn-2", t2_ms, t2_end, "Step 3 at Dec 30 10:56", "Reply 3", 20):
                    wf.write(json.dumps(rec) + "\n")
            _, err = eng.codex._run_rpc_session([("thread/resume", {"threadId": tid, "persistExtendedHistory": True})])
            self.assertIsNone(err)

            # Now mirror an Antigravity turn from Dec 29 21:39 -> MUST splice BETWEEN Turn 1 and Turn 2!
            mres = eng.codex.mirror_events_to_rollout(
                thread_id=tid,
                shared_id="shared-e2e-splice",
                events=[
                    {"seq": 1, "origin_app": APP_ANTIGRAVITY, "origin_native_id": "agy-e2e", "role": "user", "content_md": "Step 2 from Antigravity at Dec 29 21:39", "created_at_ms": mid_ms},
                    {"seq": 2, "origin_app": APP_ANTIGRAVITY, "origin_native_id": "agy-e2e", "role": "assistant", "content_md": "Reply 2 from Antigravity", "created_at_ms": mid_end},
                ],
                refresh_projection=True,
            )
            self.assertTrue(mres.get("ok"), f"mirror splice failed: {mres}")
            self.assertTrue(mres.get("spliced"))
            self.assertTrue(mres.get("projected"))
            self.assertFalse(eng.codex.has_out_of_order_turns(tid))

            # Verify live thread/read(includeTurns=True) returns [Turn 1 -> AGY Mid Turn -> Turn 2]!
            rr, rerr = eng.codex._run_rpc_session([("thread/read", {"threadId": tid, "includeTurns": True})])
            self.assertIsNone(rerr)
            turns = (((rr[0].get("result") or {}).get("thread") or {}).get("turns") or [])
            self.assertEqual(len(turns), 3)
            self.assertEqual(turns[0]["id"], "native-turn-1")
            self.assertTrue(str(turns[1]["id"]).startswith(BRIDGE_MIRROR_TURN_PREFIX))
            self.assertEqual(turns[2]["id"], "native-turn-2")
            self.assertLess(int(turns[0]["startedAt"]), int(turns[1]["startedAt"]))
            self.assertLess(int(turns[1]["startedAt"]), int(turns[2]["startedAt"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
