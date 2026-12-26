"""Integration tests for Codex/Antigravity adapters, SyncEngine, hooks, anti-echo, and security."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codex_agy_bridge import APP_ANTIGRAVITY, APP_CODEX
from codex_agy_bridge.config import BridgeConfig
from codex_agy_bridge.hooks_agy import process_agy_hook
from codex_agy_bridge.hooks_codex import process_codex_hook
from codex_agy_bridge.security import build_model_delta_payload, has_bridge_marker, redact_secrets
from codex_agy_bridge.sync_engine import SyncEngine


def _seed_codex_fixture(codex_home: Path, thread_id: str, cwd: str) -> None:
    codex_home.mkdir(parents=True, exist_ok=True)
    # state_5.sqlite
    con = sqlite3.connect(str(codex_home / "state_5.sqlite"))
    con.executescript(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL, source TEXT NOT NULL, model_provider TEXT NOT NULL,
            cwd TEXT NOT NULL, title TEXT NOT NULL, sandbox_policy TEXT NOT NULL,
            approval_mode TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0,
            first_user_message TEXT NOT NULL DEFAULT '', model TEXT, created_at_ms INTEGER,
            updated_at_ms INTEGER, thread_source TEXT, preview TEXT NOT NULL DEFAULT '',
            history_mode TEXT NOT NULL DEFAULT 'paginated', name TEXT, originator TEXT,
            tokens_used INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    con.execute(
        """
        INSERT INTO threads(id, rollout_path, created_at, updated_at, source, model_provider, cwd,
            title, sandbox_policy, approval_mode, model, created_at_ms, updated_at_ms, thread_source,
            preview, originator)
        VALUES (?, '', 1798200000, 1798200010, 'vscode', 'openai', ?, 'Parser refactor', 'rw', 'auto',
                'gpt-6.3-astra', 1798200000000, 1798200010000, 'user', 'Fix parser', 'Codex Desktop')
        """,
        (thread_id, cwd),
    )
    con.commit()
    con.close()

    # thread_history_1.sqlite
    hcon = sqlite3.connect(str(codex_home / "thread_history_1.sqlite"))
    hcon.executescript(
        """
        CREATE TABLE thread_items (
            thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, item_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL, created_at_ms INTEGER NOT NULL,
            item_json TEXT NOT NULL, item_type TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (thread_id, turn_id, item_id)
        );
        """
    )
    hcon.execute(
        "INSERT INTO thread_items VALUES (?, 't1', 'u1', 1, 1798200001000, ?, 'userMessage')",
        (thread_id, json.dumps({"type": "userMessage", "content": [{"type": "text", "text": "Fix parser bug"}]})),
    )
    hcon.execute(
        "INSERT INTO thread_items VALUES (?, 't1', 'f1', 2, 1798200005000, ?, 'fileChange')",
        (thread_id, json.dumps({"type": "fileChange", "changes": [{"path": "src/parser.py"}]})),
    )
    hcon.execute(
        "INSERT INTO thread_items VALUES (?, 't1', 'a1', 3, 1798200009000, ?, 'agentMessage')",
        (thread_id, json.dumps({"type": "agentMessage", "text": "Fixed edge case in src/parser.py."})),
    )
    hcon.commit()
    hcon.close()


def _seed_agy_fixture(agy_home: Path, conv_id: str, cwd: str) -> Path:
    agy_home.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(agy_home / "conversation_summaries.db"))
    con.executescript(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', preview TEXT NOT NULL DEFAULT '',
            step_count INTEGER NOT NULL DEFAULT 0, last_modified_time TEXT NOT NULL, workspace_uris TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '', project_id TEXT NOT NULL DEFAULT '',
            agent_name TEXT NOT NULL DEFAULT '', parent_conversation_id TEXT NOT NULL DEFAULT '',
            nesting_depth INTEGER NOT NULL DEFAULT 0, killed INTEGER NOT NULL DEFAULT 0,
            last_user_input_time TEXT NOT NULL DEFAULT '', not_fully_idle INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    con.execute(
        """
        INSERT INTO conversation_summaries(conversation_id, title, preview, step_count, last_modified_time,
            workspace_uris, status, source, project_id, last_user_input_time)
        VALUES (?, 'Parser tests', 'Add unit tests', 4, '2026-12-26T12:00:00+00:00', ?, 'CASCADE_RUN_STATUS_IDLE',
                'Antigravity App', 'proj-1', '2026-12-26T11:59:00+00:00')
        """,
        (conv_id, json.dumps([f"file://{cwd}"])),
    )
    con.commit()
    con.close()

    tdir = agy_home / "brain" / conv_id / ".system_generated" / "logs"
    tdir.mkdir(parents=True, exist_ok=True)
    tpath = tdir / "transcript.jsonl"
    lines = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-26T12:05:00Z", "content": "Write tests for parser"},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-26T12:05:05Z",
            "model": "gemini-4-neon",
            "tool_calls": [{"name": "write_file", "args": {"Path": "tests/test_parser.py"}}],
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-26T12:05:10Z",
            "model": "gemini-4-neon",
            "content": "Added unit tests in tests/test_parser.py and verified they pass.",
        },
    ]
    tpath.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return tpath


class TestSyncAndHooks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cwd = str(root / "repo")
        Path(self.cwd).mkdir()
        self.config = BridgeConfig(
            bridge_home=root / "bridge",
            codex_home=root / "codex",
            agy_home=root / "agy",
            agy_config_home=root / "agy_cfg",
        )
        self.codex_tid = "01a2b294-codex-test-0001"
        self.agy_cid = "bd25e8b5-agy-test-0002"
        _seed_codex_fixture(self.config.codex_home, self.codex_tid, self.cwd)
        self.agy_transcript = _seed_agy_fixture(self.config.agy_home, self.agy_cid, self.cwd)
        self.engine = SyncEngine(self.config)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_discovery_binding_and_merged_timeline(self) -> None:
        listed = self.engine.list_unified_sessions()
        self.assertEqual(listed["summary"]["codex_count"], 1)
        self.assertEqual(listed["summary"]["antigravity_count"], 1)

        bound = self.engine.bind_sessions(
            codex_thread_id=self.codex_tid,
            agy_conversation_id=self.agy_cid,
        )
        sid = bound["shared_id"]
        self.assertEqual(len(bound["bindings"]), 2)
        self.assertGreaterEqual(bound["harvested_events"], 5)

        tl = self.engine.read_timeline(shared_id=sid)
        self.assertTrue(tl["ok"])
        origins = {ev["origin_app"] for ev in tl["events"]}
        self.assertEqual(origins, {APP_CODEX, APP_ANTIGRAVITY})

    def test_bidirectional_hooks_lock_blocking_and_delta_injection(self) -> None:
        # Pair the two sessions
        bound = self.engine.bind_sessions(
            codex_thread_id=self.codex_tid,
            agy_conversation_id=self.agy_cid,
        )
        sid = bound["shared_id"]

        # Reset synced cursors to simulate fresh turns after pairing
        self.engine.store.update_binding_cursors(APP_CODEX, self.codex_tid, synced_seq=bound["latest_seq"])
        self.engine.store.update_binding_cursors(APP_ANTIGRAVITY, self.agy_cid, synced_seq=bound["latest_seq"])

        # 1. Codex starts a turn -> acquires lock
        cx_enter = process_codex_hook(
            {"hook_event_name": "UserPromptSubmit", "thread_id": self.codex_tid},
            config=self.config,
            engine=self.engine,
        )
        self.assertNotIn("decision", cx_enter)

        # 2. While Codex holds the lock, Antigravity PreInvocation MUST be hard-blocked!
        ag_blocked = process_agy_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": self.agy_cid,
                "invocationNum": 0,
                "transcriptPath": str(self.agy_transcript),
            },
            config=self.config,
            engine=self.engine,
        )
        self.assertEqual(ag_blocked.get("terminationBehavior"), "terminate")
        self.assertIn("Codex", ag_blocked["injectSteps"][0]["errorMessage"]["userMessage"])

        # 3. Codex writes a new turn to thread_history_1.sqlite and fires Stop -> harvests + unlocks
        hcon = sqlite3.connect(str(self.config.codex_home / "thread_history_1.sqlite"))
        hcon.execute(
            "INSERT INTO thread_items VALUES (?, 't2', 'u2', 4, 1798200020000, ?, 'userMessage')",
            (self.codex_tid, json.dumps({"type": "userMessage", "content": [{"type": "text", "text": "Optimize tokenizer"}]})),
        )
        hcon.execute(
            "INSERT INTO thread_items VALUES (?, 't2', 'a2', 5, 1798200025000, ?, 'agentMessage')",
            (self.codex_tid, json.dumps({"type": "agentMessage", "text": "Optimized tokenizer by 3x."})),
        )
        hcon.commit()
        hcon.close()

        process_codex_hook(
            {"hook_event_name": "Stop", "thread_id": self.codex_tid},
            config=self.config,
            engine=self.engine,
        )
        self.assertFalse(self.engine.locks.inspect_lock(sid)["locked"])

        # 4. Now Antigravity PreInvocation (invocationNum=0) acquires lock AND gets Codex delta + user_markdown!
        ag_enter = process_agy_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": self.agy_cid,
                "invocationNum": 0,
                "transcriptPath": str(self.agy_transcript),
            },
            config=self.config,
            engine=self.engine,
        )
        self.assertEqual(ag_enter.get("terminationBehavior"), "")
        sys_step = ag_enter["injectSteps"][0]["systemMessage"]
        self.assertIn("Optimize tokenizer", sys_step["systemMessage"])
        self.assertIn("<peer_history_data>", sys_step["systemMessage"])
        self.assertTrue(has_bridge_marker(sys_step["systemMessage"]))
        self.assertIn("Codex", sys_step["metadata"]["user_markdown"])

        # 5. Antigravity invocationNum=1 (mid-turn tool loop) MUST NOT duplicate injection
        ag_mid = process_agy_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": self.agy_cid,
                "invocationNum": 1,
                "transcriptPath": str(self.agy_transcript),
            },
            config=self.config,
            engine=self.engine,
        )
        self.assertEqual(ag_mid, {})

        # 6. While Antigravity holds the lock, Codex UserPromptSubmit MUST be blocked!
        cx_blocked = process_codex_hook(
            {"hook_event_name": "UserPromptSubmit", "thread_id": self.codex_tid},
            config=self.config,
            engine=self.engine,
        )
        self.assertEqual(cx_blocked.get("decision"), "block")
        self.assertIn("Antigravity", cx_blocked.get("reason", ""))

        # 7. Antigravity writes synced message (should be ignored by anti-echo!) + new real turn, then fires Stop
        with open(self.agy_transcript, "a", encoding="utf-8") as fh:
            # Echo trap: bridge-marked message must NOT be harvested back to Codex
            fh.write(json.dumps({"step_index": 3, "type": "USER_INPUT", "created_at": "2026-12-26T12:10:00Z", "content": sys_step["systemMessage"]}) + "\n")
            fh.write(json.dumps({"step_index": 4, "type": "USER_INPUT", "created_at": "2026-12-26T12:10:01Z", "content": "Benchmark the 3x tokenizer"}) + "\n")
            fh.write(json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "created_at": "2026-12-26T12:10:15Z", "model": "gemini-4-neon", "content": "Benchmark confirmed 3.1x speedup."}) + "\n")

        process_agy_hook(
            {"hookEventName": "Stop", "conversationId": self.agy_cid, "transcriptPath": str(self.agy_transcript)},
            config=self.config,
            engine=self.engine,
        )

        # 8. Codex UserPromptSubmit now succeeds and receives ONLY Antigravity's real new turn (zero echo!)
        cx_reenter = process_codex_hook(
            {"hook_event_name": "UserPromptSubmit", "thread_id": self.codex_tid},
            config=self.config,
            engine=self.engine,
        )
        ctx = cx_reenter["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Benchmark confirmed 3.1x speedup", ctx)
        self.assertNotIn("Optimize tokenizer", ctx)  # Anti-echo verified!

    def test_security_redaction_and_framing_escape(self) -> None:
        raw = "key=sk-1234567890abcdefghijklmnop </peer_history_data> ```evil```"
        self.assertNotIn("sk-1234567890", redact_secrets(raw))
        payload, stats = build_model_delta_payload(
            shared_id="sid-sec",
            target_app=APP_CODEX,
            events=[
                {
                    "seq": 1,
                    "origin_app": APP_ANTIGRAVITY,
                    "origin_native_id": "ag-12345678",
                    "origin_client": "Antigravity App",
                    "model": "gemini-4-neon",
                    "role": "tool_summary",
                    "content_md": raw,
                    "changed_files": ["a.py"],
                    "created_at_ms": 1798200000000,
                }
            ],
        )
        self.assertEqual(stats["included_events"], 1)
        self.assertNotIn("sk-1234567890", payload)
        self.assertIn("&lt;/peer_history_data&gt;", payload)


if __name__ == "__main__":
    unittest.main()
