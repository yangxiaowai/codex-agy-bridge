"""Unit tests for BridgeStore and LeaseLockManager (concurrency, TTL, force-steal, queue)."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codex_agy_bridge import APP_ANTIGRAVITY, APP_CODEX
from codex_agy_bridge.config import BridgeConfig
from codex_agy_bridge.locks import LeaseLockManager
from codex_agy_bridge.store import BridgeStore, now_ms


class TestStoreAndLocks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config = BridgeConfig(
            bridge_home=root / "bridge",
            codex_home=root / "codex",
            agy_home=root / "agy",
            agy_config_home=root / "agy_cfg",
            lease_ttl_ms=5000,
        )
        self.store = BridgeStore(self.config)
        self.locks = LeaseLockManager(self.config, self.store)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_shared_session_bindings_and_idempotent_events(self) -> None:
        s = self.store.create_shared_session(title="Auth Refactor", workspace_path="/tmp/repo/")
        sid = s["shared_id"]
        self.store.bind_native_session(sid, APP_CODEX, "cx-1111", originator="Codex Desktop", model="gpt-6.3")
        self.store.bind_native_session(sid, APP_ANTIGRAVITY, "ag-2222", originator="Antigravity App")

        ev1 = {
            "dedup_key": "codex:cx-1111:1",
            "origin_app": APP_CODEX,
            "origin_native_id": "cx-1111",
            "origin_client": "Codex Desktop",
            "model": "gpt-6.3",
            "role": "user",
            "content_md": "Fix login bug",
            "changed_files": ["auth.py"],
            "created_at_ms": now_ms(),
        }
        inserted1, seq1 = self.store.append_events(sid, [ev1])
        self.assertEqual(inserted1, 1)
        self.assertGreater(seq1, 0)

        # Duplicate insert must be ignored idempotently
        inserted2, seq2 = self.store.append_events(sid, [ev1])
        self.assertEqual(inserted2, 0)
        self.assertEqual(seq1, seq2)

        # Codex authored it -> 0 unsynced for Codex, 1 unsynced for Antigravity
        self.assertEqual(self.store.count_unsynced_peer_events(sid, APP_CODEX, "cx-1111"), 0)
        self.assertEqual(self.store.count_unsynced_peer_events(sid, APP_ANTIGRAVITY, "ag-2222"), 1)

    def test_exclusive_lock_conflict_reentry_and_release(self) -> None:
        sid = self.store.create_shared_session(title="Lock Test")["shared_id"]

        r1 = self.locks.acquire(sid, APP_CODEX, "cx-1")
        self.assertTrue(r1.acquired)

        # Same holder re-entering succeeds & refreshes
        r_same = self.locks.acquire(sid, APP_CODEX, "cx-1")
        self.assertTrue(r_same.acquired)

        # Different app is blocked
        r_peer = self.locks.acquire(sid, APP_ANTIGRAVITY, "ag-1")
        self.assertFalse(r_peer.acquired)
        self.assertIn("Codex", r_peer.reason)
        self.assertEqual(r_peer.conflict_holder["holder_native_id"], "cx-1")

        # Release by non-holder without force fails
        self.assertFalse(self.locks.release(sid, holder_app=APP_ANTIGRAVITY, holder_native_id="ag-1"))
        # Release by holder succeeds
        self.assertTrue(self.locks.release(sid, holder_app=APP_CODEX, holder_native_id="cx-1"))

        # Now Antigravity acquires cleanly
        r_ag = self.locks.acquire(sid, APP_ANTIGRAVITY, "ag-1")
        self.assertTrue(r_ag.acquired)

    def test_stale_ttl_and_passive_probe_reclaim(self) -> None:
        sid = self.store.create_shared_session(title="Stale Test")["shared_id"]
        # Acquire with tiny 1ms TTL
        r1 = self.locks.acquire(sid, APP_CODEX, "cx-stale", ttl_ms=1)
        self.assertTrue(r1.acquired)

        # Force heartbeat back in time
        with self.store._tx(immediate=True) as conn:
            conn.execute(
                "UPDATE session_leases SET heartbeat_at_ms = ?, acquired_at_ms = ? WHERE shared_id = ?",
                (now_ms() - 10_000, now_ms() - 10_000, sid),
            )

        r2 = self.locks.acquire(sid, APP_ANTIGRAVITY, "ag-new")
        self.assertTrue(r2.acquired)
        self.assertTrue(r2.reclaimed_stale)

        # Passive probe reporting holder is idle should also reclaim once past grace window
        probed_locks = LeaseLockManager(
            self.config,
            self.store,
            native_active_probe=lambda app, nid: False if nid == "ag-new" else None,
            probe_grace_ms=0,
        )
        r3 = probed_locks.acquire(sid, APP_CODEX, "cx-reclaimer")
        self.assertTrue(r3.acquired)
        self.assertTrue(r3.reclaimed_stale)

    def test_force_steal_and_concurrent_threads(self) -> None:
        sid = self.store.create_shared_session(title="Race Test")["shared_id"]

        # 8 concurrent threads race to acquire the lock — exactly ONE wins
        winners = []
        barrier = threading.Barrier(8)

        def worker(idx: int) -> None:
            barrier.wait()
            app = APP_CODEX if idx % 2 == 0 else APP_ANTIGRAVITY
            res = self.locks.acquire(sid, app, f"id-{idx}")
            if res.acquired:
                winners.append(idx)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(winners), 1)

        # Force steal succeeds regardless of active holder
        steal = self.locks.acquire(sid, APP_ANTIGRAVITY, "stealer-99", force_steal=True)
        self.assertTrue(steal.acquired)
        self.assertEqual(steal.lease["holder_native_id"], "stealer-99")

    def test_message_queue_lifecycle(self) -> None:
        sid = self.store.create_shared_session(title="Queue Test")["shared_id"]
        q1 = self.store.enqueue_message(sid, APP_CODEX, "Run pytest next", sender_app=APP_ANTIGRAVITY)
        self.assertEqual(q1["status"], "pending")
        pending = self.store.list_queue(sid, status="pending")
        self.assertEqual(len(pending), 1)
        self.store.update_queue_status(q1["id"], "dispatched")
        self.assertEqual(len(self.store.list_queue(sid, status="pending")), 0)

    def test_zero_waste_dedup_compaction_and_stale_lock_cleanup(self) -> None:
        s = self.store.create_shared_session(title="Perf Guard", workspace_path="/tmp/perf")
        sid = s["shared_id"]
        ev = {
            "dedup_key": "codex:cx-perf:1",
            "origin_app": APP_CODEX,
            "origin_native_id": "cx-perf",
            "role": "user",
            "content_md": "Hello perf",
            "created_at_ms": now_ms(),
        }
        ins, seq1 = self.store.append_events(sid, [ev])
        self.assertEqual(ins, 1)

        proj_payload = {
            "project_key": "name:perf",
            "display_name": "Perf",
            "codex_name": "Perf",
            "agy_name": "Perf",
            "workspace_paths": ["/tmp/perf"],
            "contributing_apps": [APP_CODEX],
        }
        self.store.upsert_shared_project(proj_payload)

        lamport_before = self.store.current_lamport()
        with self.store._tx() as conn:
            seq_before = int(
                conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'shared_events'").fetchone()[0]
            )

        # Repeated duplicate re-harvests & unchanged project upserts must do ZERO writes!
        for _ in range(10):
            dup_ins, dup_seq = self.store.append_events(sid, [ev])
            self.assertEqual(dup_ins, 0)
            self.assertEqual(dup_seq, seq1)
            self.store.upsert_shared_project(proj_payload)

        self.assertEqual(self.store.current_lamport(), lamport_before)
        with self.store._tx() as conn:
            seq_after_dups = int(
                conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'shared_events'").fetchone()[0]
            )
            self.assertEqual(seq_after_dups, seq_before)
            # Simulate legacy inflated sequence + extra journal rows + expired push token
            conn.execute("UPDATE sqlite_sequence SET seq = 999999 WHERE name = 'shared_events'")
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                ("pending_agy_push:expired", '{"created_at_ms": 1000}'),
            )
            for i in range(80):
                self.store._append_journal(conn, sid, "test_noise", details={"i": i})

        # Create one active lock file and two stale orphan lock files
        (self.config.locks_dir / f"{sid}.lock").touch()
        (self.config.locks_dir / "deleted-session-1.lock").touch()
        (self.config.locks_dir / "codex-rollout-orphan.lock").touch()

        comp = self.store.compact_database(max_journal_rows=30)
        self.assertTrue(comp["ok"])
        self.assertEqual(comp["sqlite_seq_before"], 999999)
        self.assertEqual(comp["sqlite_seq_after"], seq1)
        self.assertEqual(comp["journal_rows"], 30)
        self.assertGreaterEqual(comp["expired_push_tokens_removed"], 1)

        removed_locks = self.locks.cleanup_stale_lock_files()
        self.assertEqual(removed_locks, 2)
        self.assertTrue((self.config.locks_dir / f"{sid}.lock").exists())
        self.assertFalse((self.config.locks_dir / "deleted-session-1.lock").exists())

    def test_pointer_only_zero_duplicate_storage_and_direct_hydration(self) -> None:
        """Verify local Codex & Antigravity turns store 0 duplicate content_md bytes in bridge.sqlite and hydrate live."""
        import json
        import sqlite3
        from codex_agy_bridge.sync_engine import SyncEngine

        # 1. Seed a real local Codex history DB + real local Antigravity transcript.jsonl
        self.config.codex_home.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.config.codex_history_db))
        try:
            conn.executescript(
                """
                CREATE TABLE thread_turns (
                    thread_id TEXT, turn_id TEXT, status TEXT, final_agent_item_id TEXT
                );
                CREATE TABLE thread_items (
                    thread_id TEXT, turn_id TEXT, item_id TEXT,
                    rollout_ordinal INTEGER, created_at_ms INTEGER,
                    item_type TEXT, item_json TEXT
                );
                """
            )
            conn.execute("INSERT INTO thread_turns VALUES ('cx-ptr-1', 't1', 'completed', 'm1')")
            conn.execute(
                "INSERT INTO thread_items VALUES ('cx-ptr-1', 't1', 'u1', 1, 1700000010000, 'userMessage', ?)",
                (json.dumps({"content": [{"type": "text", "text": "Zero duplicate prompt in Codex"}]}),),
            )
            conn.execute(
                "INSERT INTO thread_items VALUES ('cx-ptr-1', 't1', 'f1', 2, 1700000011000, 'fileChange', ?)",
                (json.dumps({"changes": [{"path": "src/zero_copy.py"}]}),),
            )
            conn.execute(
                "INSERT INTO thread_items VALUES ('cx-ptr-1', 't1', 'm1', 3, 1700000012000, 'agentMessage', ?)",
                (json.dumps({"text": "Loaded directly from thread_history_1.sqlite without duplicating text!"}),),
            )
            conn.commit()
        finally:
            conn.close()

        ag_logs = self.config.agy_brain_dir / "ag-ptr-1" / ".system_generated" / "logs"
        ag_logs.mkdir(parents=True, exist_ok=True)
        (ag_logs / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "content": "Follow up in Antigravity",
                    "created_at": "2026-12-31T01:00:00Z",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 1,
                    "content": "Loaded directly from transcript.jsonl on demand!",
                    "model": "gemini-pro",
                    "created_at": "2026-12-31T01:00:05Z",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        eng = SyncEngine(self.config)
        bound = eng.bind_sessions(codex_thread_id="cx-ptr-1", agy_conversation_id="ag-ptr-1", title="Pointer Session")
        sid = bound["shared_id"]

        # Verify raw SQLite table stores ZERO duplicate content_md bytes and empty changed_files_json!
        raw_rows = eng.store.list_events(sid, hydrate=False)
        self.assertEqual(len(raw_rows), 5)
        for r in raw_rows:
            self.assertEqual(r["content_md"], "", f"Expected pointer-only empty content_md on {r['dedup_key']}")
            self.assertEqual(r["changed_files"], [])
            if r["role"] == "user":
                self.assertTrue(bool(r.get("content_hash")), "User row must retain compact anti-echo content_hash")

        # Verify hydrated list_events & export_sync_snapshot load full Markdown + changed_files directly from native DBs!
        hydrated = eng.store.list_events(sid, hydrate=True)
        texts = [e["content_md"] for e in hydrated]
        self.assertIn("Zero duplicate prompt in Codex", texts)
        self.assertIn("Loaded directly from thread_history_1.sqlite without duplicating text!", texts)
        self.assertIn("Loaded directly from transcript.jsonl on demand!", texts)
        tool_ev = next(e for e in hydrated if e["role"] == "tool_summary")
        self.assertEqual(tool_ev["changed_files"], ["src/zero_copy.py"])

        snap = eng.store.export_sync_snapshot(since_lamport=0)
        snap_texts = [e["content_md"] for e in snap["events"] if e["shared_id"] == sid]
        self.assertIn("Loaded directly from thread_history_1.sqlite without duplicating text!", snap_texts)

    def test_uuidv7_short_id_orphan_meta_cleanup_and_queue_cancel(self) -> None:
        from codex_agy_bridge.security import short_id

        # Two UUIDv7 Codex thread IDs created in the same millisecond must produce distinct short IDs!
        u7_a = "01a2b6b6-2d53-7c50-b521-256b409ea4cf"
        u7_b = "01a2b6b6-5774-7e31-a8ce-90a28dd2116e"
        self.assertEqual(short_id(u7_a), "01a2-a4cf")
        self.assertEqual(short_id(u7_b), "01a2-116e")
        self.assertNotEqual(short_id(u7_a), short_id(u7_b))
        # UUIDv4 keeps classic 8-char prefix
        self.assertEqual(short_id("bd25e8b5-52a9-4b0c-b4f5-c83b18be9f8c"), "bd25e8b5")

        # Queue cancel + orphan schema_meta cleanup
        sid = self.store.create_shared_session(title="Queue Cancel & Meta")["shared_id"]
        self.store.bind_native_session(sid, APP_CODEX, "cx-keep")
        self.store.set_meta("title_badge:codex:cx-keep", "✦ Keep")
        self.store.set_meta("title_badge:antigravity:ag-deleted-old", "[Codex] Old Orphan")
        q = self.store.enqueue_message(sid, APP_CODEX, "Cancel me")
        cancelled = self.store.cancel_queued_message(q["id"])
        self.assertIsNotNone(cancelled)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(len(self.store.list_queue(sid, status="pending")), 0)

        comp = self.store.compact_database()
        self.assertTrue(comp["ok"])
        self.assertEqual(self.store.get_meta("title_badge:codex:cx-keep"), "✦ Keep")
        self.assertEqual(self.store.get_meta("title_badge:antigravity:ag-deleted-old"), "")


if __name__ == "__main__":
    unittest.main()
