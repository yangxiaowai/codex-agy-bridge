"""Multi-device end-to-end tests: Hub-Spoke (MBP <-> Mac mini), Folder/iCloud sync, and repo_fingerprint."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codex_agy_bridge import APP_ANTIGRAVITY, APP_CODEX
from codex_agy_bridge.config import BridgeConfig, RemoteSyncConfig, detect_git_context, normalize_git_remote
from codex_agy_bridge.daemon import BridgeDaemon
from codex_agy_bridge.hooks_agy import process_agy_hook
from codex_agy_bridge.hooks_codex import process_codex_hook
from codex_agy_bridge.sync_engine import SyncEngine


def _seed_mini_codex(codex_home: Path, tid: str, cwd: str) -> None:
    codex_home.mkdir(parents=True, exist_ok=True)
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
        VALUES (?, '', 1798200000, 1798200010, 'vscode', 'openai', ?, 'Distributed Cache', 'rw', 'auto',
                'gpt-6.3-astra', 1798200000000, 1798200010000, 'user', 'Build cache', 'Codex Desktop')
        """,
        (tid, cwd),
    )
    con.commit()
    con.close()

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
        (tid, json.dumps({"type": "userMessage", "content": [{"type": "text", "text": "Scaffold LRU cache on Mac mini"}]})),
    )
    hcon.execute(
        "INSERT INTO thread_items VALUES (?, 't1', 'a1', 2, 1798200005000, ?, 'agentMessage')",
        (tid, json.dumps({"type": "agentMessage", "text": "Created cache.py on Mac mini."})),
    )
    hcon.commit()
    hcon.close()


def _seed_mbp_agy(agy_home: Path, cid: str, cwd: str) -> Path:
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
        VALUES (?, 'Distributed Cache MBP', 'Review cache', 2, '2026-12-26T12:00:00+00:00', ?, 'CASCADE_RUN_STATUS_IDLE',
                'Antigravity App', 'proj-mbp', '2026-12-26T11:59:00+00:00')
        """,
        (cid, json.dumps([f"file://{cwd}"])),
    )
    con.commit()
    con.close()

    tdir = agy_home / "brain" / cid / ".system_generated" / "logs"
    tdir.mkdir(parents=True, exist_ok=True)
    tpath = tdir / "transcript.jsonl"
    tpath.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-26T12:01:00Z", "content": "Initial design on MBP"}) + "\n" +
        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-26T12:01:05Z", "model": "gemini-4-neon", "content": "Drafted design doc on MBP."}) + "\n",
        encoding="utf-8",
    )
    return tpath


class TestMultiDeviceSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_hub_spoke_global_lock_and_bidirectional_sync(self) -> None:
        """Simulate Mac mini (Hub, Codex) <-> MacBook Pro (Spoke, Antigravity) live over HTTP."""
        sync_token = "test-shared-secret-token-999999"

        # 1. Configure Mac mini as Hub
        mini_ws = self.root / "mini_repo"
        mini_ws.mkdir()
        mini_cfg = BridgeConfig(
            bridge_home=self.root / "mini_bridge",
            codex_home=self.root / "mini_codex",
            agy_home=self.root / "mini_agy",
            agy_config_home=self.root / "mini_agy_cfg",
            device_id_override="dev-mac-mini-001",
            device_name_override="Mac mini",
        )
        mini_cfg.save_remote_config(
            RemoteSyncConfig(mode="hub", hub_host="127.0.0.1", hub_port=0, sync_token=sync_token)
        )
        mini_tid = "01a2mini-codex-thread-01"
        _seed_mini_codex(mini_cfg.codex_home, mini_tid, str(mini_ws))
        mini_engine = SyncEngine(mini_cfg)
        hub_daemon = BridgeDaemon(mini_cfg, engine=mini_engine, host="127.0.0.1", port=0, enable_bg_sync=False)
        hub_port = hub_daemon.start_background()

        try:
            # Unauthorized sync request must fail with 401
            req = urllib.request.Request(
                f"http://127.0.0.1:{hub_port}/api/sync/pull?since_lamport=0",
                headers={"Authorization": "Bearer wrong-token"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 401)

            # 2. Configure MacBook Pro as Spoke pointing to Mac mini Hub
            mbp_ws = self.root / "mbp_repo"
            mbp_ws.mkdir()
            mbp_cfg = BridgeConfig(
                bridge_home=self.root / "mbp_bridge",
                codex_home=self.root / "mbp_codex",
                agy_home=self.root / "mbp_agy",
                agy_config_home=self.root / "mbp_agy_cfg",
                device_id_override="dev-mbp-002",
                device_name_override="MacBook Pro",
            )
            mbp_cfg.save_remote_config(
                RemoteSyncConfig(
                    mode="spoke",
                    hub_url=f"http://127.0.0.1:{hub_port}",
                    sync_token=sync_token,
                )
            )
            mbp_cid = "bd25mbp0-agy-conv-02"
            mbp_transcript = _seed_mbp_agy(mbp_cfg.agy_home, mbp_cid, str(mbp_ws))
            mbp_engine = SyncEngine(mbp_cfg)

            # 3. Mac mini creates SharedSession with its Codex thread
            mini_bound = mini_engine.bind_sessions(codex_thread_id=mini_tid, title="Cache Collaboration")
            sid = mini_bound["shared_id"]

            # 4. MBP syncs from Hub -> discovers SharedSession & Mac mini device!
            sres = mbp_engine.remote.sync_once()
            self.assertTrue(sres["ok"])
            self.assertIsNotNone(mbp_engine.store.get_shared_session(sid))
            mbp_devs = {d["device_name"] for d in mbp_engine.store.list_peer_devices()}
            self.assertIn("Mac mini", mbp_devs)
            self.assertIn("MacBook Pro", mbp_devs)

            # 5. MBP binds its Antigravity conversation to the SAME shared_id
            mbp_engine.bind_sessions(agy_conversation_id=mbp_cid, shared_id=sid)

            # 6. Mac mini Codex starts a turn -> acquires authoritative lock on Hub
            mini_enter = process_codex_hook(
                {"hook_event_name": "UserPromptSubmit", "thread_id": mini_tid},
                config=mini_cfg,
                engine=mini_engine,
            )
            self.assertNotIn("decision", mini_enter)

            # 7. While Mac mini runs, MBP Antigravity PreInvocation MUST be HARD-BLOCKED across network!
            mbp_blocked = process_agy_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": mbp_cid,
                    "invocationNum": 0,
                    "transcriptPath": str(mbp_transcript),
                },
                config=mbp_cfg,
                engine=mbp_engine,
            )
            self.assertEqual(mbp_blocked.get("terminationBehavior"), "terminate")
            err_msg = mbp_blocked["injectSteps"][0]["errorMessage"]["userMessage"]
            self.assertIn("Codex", err_msg)
            self.assertIn("Mac mini", err_msg)

            # 8. Mac mini writes a new turn & fires Stop -> harvests + releases Hub lock
            hcon = sqlite3.connect(str(mini_cfg.codex_home / "thread_history_1.sqlite"))
            hcon.execute(
                "INSERT INTO thread_items VALUES (?, 't2', 'u2', 3, 1798200020000, ?, 'userMessage')",
                (mini_tid, json.dumps({"type": "userMessage", "content": [{"type": "text", "text": "Add eviction metric"}]})),
            )
            hcon.execute(
                "INSERT INTO thread_items VALUES (?, 't2', 'a2', 4, 1798200025000, ?, 'agentMessage')",
                (mini_tid, json.dumps({"type": "agentMessage", "text": "Added Prometheus eviction counter on Mac mini."})),
            )
            hcon.commit()
            hcon.close()
            process_codex_hook({"hook_event_name": "Stop", "thread_id": mini_tid}, config=mini_cfg, engine=mini_engine)

            # 9. MBP PreInvocation NOW succeeds, locks Hub globally, and pulls Mac mini's delta with @Mac mini badge!
            mbp_enter = process_agy_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": mbp_cid,
                    "invocationNum": 0,
                    "transcriptPath": str(mbp_transcript),
                },
                config=mbp_cfg,
                engine=mbp_engine,
            )
            self.assertEqual(mbp_enter.get("terminationBehavior"), "")
            sys_step = mbp_enter["injectSteps"][0]["systemMessage"]
            self.assertIn("Added Prometheus eviction counter on Mac mini", sys_step["systemMessage"])
            self.assertIn("@Mac mini", sys_step["systemMessage"])
            self.assertIn("Mac mini", sys_step["metadata"]["user_markdown"])

            # 10. While MBP holds the Hub lock, Mac mini Codex MUST be blocked!
            mini_blocked = process_codex_hook(
                {"hook_event_name": "UserPromptSubmit", "thread_id": mini_tid},
                config=mini_cfg,
                engine=mini_engine,
            )
            self.assertEqual(mini_blocked.get("decision"), "block")
            self.assertIn("MacBook Pro", mini_blocked["reason"])

            # 11. MBP appends a turn and fires Stop -> unlocks Hub & pushes turn back to Hub!
            with open(mbp_transcript, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "created_at": "2026-12-26T12:15:00Z", "content": "Add Grafana dashboard on MBP"}) + "\n")
                fh.write(json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-26T12:15:08Z", "model": "gemini-4-neon", "content": "Created grafana.json on MacBook Pro."}) + "\n")
            process_agy_hook(
                {"hookEventName": "Stop", "conversationId": mbp_cid, "transcriptPath": str(mbp_transcript)},
                config=mbp_cfg,
                engine=mbp_engine,
            )

            # 12. Mac mini Codex resumes -> receives MBP's new turn with @MacBook Pro provenance!
            mini_resume = process_codex_hook(
                {"hook_event_name": "UserPromptSubmit", "thread_id": mini_tid},
                config=mini_cfg,
                engine=mini_engine,
            )
            ctx = mini_resume["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Created grafana.json on MacBook Pro", ctx)
            self.assertIn("@MacBook Pro", ctx)
        finally:
            hub_daemon.stop()

    def test_folder_sync_icloud_append_only_jsonl(self) -> None:
        """Two machines sync purely via a shared folder (iCloud / Syncthing) with zero SQLite sharing."""
        shared_folder = self.root / "icloud_sync_dir"
        shared_folder.mkdir()

        cfg_a = BridgeConfig(
            bridge_home=self.root / "dev_a_bridge",
            codex_home=self.root / "dev_a_codex",
            agy_home=self.root / "dev_a_agy",
            agy_config_home=self.root / "dev_a_cfg",
            device_id_override="dev-mbp-folder",
            device_name_override="MBP",
        )
        cfg_a.save_remote_config(RemoteSyncConfig(mode="standalone", sync_dir=str(shared_folder)))

        cfg_b = BridgeConfig(
            bridge_home=self.root / "dev_b_bridge",
            codex_home=self.root / "dev_b_codex",
            agy_home=self.root / "dev_b_agy",
            agy_config_home=self.root / "dev_b_cfg",
            device_id_override="dev-mini-folder",
            device_name_override="Mac mini",
        )
        cfg_b.save_remote_config(RemoteSyncConfig(mode="standalone", sync_dir=str(shared_folder)))

        eng_a = SyncEngine(cfg_a)
        eng_b = SyncEngine(cfg_b)

        sess = eng_a.store.create_shared_session(title="Offline-First Task")
        sid = sess["shared_id"]
        eng_a.store.append_events(
            sid,
            [
                {
                    "dedup_key": "mbp:1",
                    "origin_app": APP_ANTIGRAVITY,
                    "origin_native_id": "ag-mbp-1",
                    "origin_device_id": "dev-mbp-folder",
                    "origin_device_name": "MBP",
                    "role": "user",
                    "content_md": "Worked on plane from MBP",
                    "created_at_ms": 1798200001000,
                }
            ],
        )
        eng_a.locks.acquire(sid, APP_ANTIGRAVITY, "ag-mbp-1")
        res_a = eng_a.remote.sync_once()
        self.assertTrue(res_a["folder"]["ok"])
        self.assertEqual(res_a["folder"]["exported_events"], 1)

        # Ensure ZERO .sqlite files exist in the shared folder
        self.assertEqual(list(shared_folder.rglob("*.sqlite*")), [])
        self.assertTrue((shared_folder / "devices" / "dev-mbp-folder.events.jsonl").is_file())

        # Device B syncs from shared folder -> gets session, event, and advisory lock!
        res_b = eng_b.remote.sync_once()
        self.assertEqual(res_b["folder"]["imported_events"], 1)
        tl_b = eng_b.read_timeline(shared_id=sid, refresh=False)
        self.assertEqual(len(tl_b["events"]), 1)
        self.assertEqual(tl_b["events"][0]["origin_device_name"], "MBP")
        lock_b = eng_b.locks.inspect_lock(sid)
        self.assertTrue(lock_b["locked"])
        self.assertEqual(lock_b["lease"]["holder_device_name"], "MBP")

    def test_cross_machine_repo_fingerprint_matching(self) -> None:
        self.assertEqual(
            normalize_git_remote("git@github.com:ExampleOrg/DemoRepo.git"),
            normalize_git_remote("https://github.com/exampleorg/DemoRepo"),
        )
        repo_a = self.root / "mbp_path" / "demo"
        repo_b = self.root / "mini_ssd" / "different_dir_name"
        repo_a.mkdir(parents=True)
        repo_b.mkdir(parents=True)
        for rp, url in (
            (repo_a, "git@github.com:acme/shared-app.git"),
            (repo_b, "https://github.com/acme/shared-app.git"),
        ):
            subprocess.run(["git", "-C", str(rp), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(rp), "remote", "add", "origin", url], check=True, capture_output=True)

        ctx_a = detect_git_context(str(repo_a))
        ctx_b = detect_git_context(str(repo_b))
        self.assertEqual(ctx_a["repo_fingerprint"], "github.com/acme/shared-app")
        self.assertEqual(ctx_a["repo_fingerprint"], ctx_b["repo_fingerprint"])

        cfg = BridgeConfig(bridge_home=self.root / "fp_bridge")
        eng = SyncEngine(cfg)
        s = eng.store.create_shared_session(title="Cross-Path Repo", workspace_path=str(repo_a))
        # Filtering by Mac mini's completely different local checkout path still matches via repo_fingerprint!
        matched = eng.store.list_shared_sessions(workspace_path=str(repo_b))
        self.assertEqual([x["shared_id"] for x in matched], [s["shared_id"]])


if __name__ == "__main__":
    unittest.main()
