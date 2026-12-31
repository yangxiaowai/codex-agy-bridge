"""Unit & integration tests for v0.3.0:
- Extensible Multi-Harness Adapter SPI & drop-in ~/.codex-agy-bridge/harnesses/*.py plugins
- Cross-Harness Task Continuity Capsule (<task_continuity_capsule>) & auto_resume handoff
- Human-readable turn-grouped Markdown & compact file basenames
- 24/7 Daemon stability (1 MB log rotation, passive_maintenance, bounded SSE, /api/harnesses)
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import textwrap
import unittest
import urllib.request
from pathlib import Path

from codex_agy_bridge.config import BridgeConfig
from codex_agy_bridge.continuity import (
    build_task_continuity_brief,
    format_task_continuity_xml,
    probe_workspace_working_tree,
)
from codex_agy_bridge.daemon import BridgeDaemon, SSEBroadcaster
from codex_agy_bridge.security import (
    build_agy_user_markdown,
    build_model_delta_payload,
    format_badged_session_title,
    format_codex_mirror_turn,
    group_events_into_mirror_turns,
)
from codex_agy_bridge.sync_engine import SyncEngine


class MultiHarnessAndContinuityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bridge_home = self.root / "bridge_home"
        self.codex_home = self.root / "codex_home"
        self.agy_home = self.root / "agy_home"
        self.agy_cfg = self.root / "agy_cfg"
        for d in (self.bridge_home, self.codex_home, self.agy_home, self.agy_cfg):
            d.mkdir(parents=True, exist_ok=True)
        self.old_env = {
            k: os.environ.get(k)
            for k in (
                "CODEX_AGY_BRIDGE_HOME",
                "CODEX_HOME",
                "ANTIGRAVITY_DATA_DIR",
                "ANTIGRAVITY_CONFIG_DIR",
                "CODEX_AGY_BRIDGE_HARNESS_DIRS",
                "ANTIGRAVITY_LS_ADDRESS",
                "ANTIGRAVITY_CSRF_TOKEN",
                "ANTIGRAVITY_CONVERSATION_ID",
                "CODEX_THREAD_ID",
            )
        }
        os.environ["CODEX_AGY_BRIDGE_HOME"] = str(self.bridge_home)
        os.environ["CODEX_HOME"] = str(self.codex_home)
        os.environ["ANTIGRAVITY_DATA_DIR"] = str(self.agy_home)
        os.environ["ANTIGRAVITY_CONFIG_DIR"] = str(self.agy_cfg)
        for clear_k in (
            "CODEX_AGY_BRIDGE_HARNESS_DIRS",
            "ANTIGRAVITY_LS_ADDRESS",
            "ANTIGRAVITY_CSRF_TOKEN",
            "ANTIGRAVITY_CONVERSATION_ID",
            "CODEX_THREAD_ID",
        ):
            os.environ.pop(clear_k, None)

    def tearDown(self) -> None:
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_drop_in_custom_harness_discovery_pointer_hydration_and_handoff(self) -> None:
        """Drop a 3rd-party Claude Code plugin into ~/.codex-agy-bridge/harnesses/ and test full E2E federation."""
        harnesses_dir = self.bridge_home / "harnesses"
        harnesses_dir.mkdir(parents=True, exist_ok=True)
        store_dir = self.root / "mock_claude_sessions"
        store_dir.mkdir(parents=True, exist_ok=True)
        ws_dir = self.root / "demo_repo"
        ws_dir.mkdir(parents=True, exist_ok=True)

        sess_file = store_dir / "claude_sess_001.json"
        sess_file.write_text(
            json.dumps(
                {
                    "title": "Implement multi-harness adapter registry",
                    "workspace_path": str(ws_dir),
                    "model": "claude-opus-4-6",
                    "created_at_ms": 1767000000000,
                    "updated_at_ms": 1767000060000,
                    "events": [
                        {
                            "dedup_key": "claude-code:claude_sess_001:1:user",
                            "origin_app": "claude-code",
                            "origin_native_id": "claude_sess_001",
                            "origin_client": "Claude Code",
                            "model": "",
                            "role": "user",
                            "content_md": "Refactor the sync engine to support extensible harnesses and finish unit tests.",
                            "raw_ref": "claude-mock:claude_sess_001:1",
                            "changed_files": [],
                            "created_at_ms": 1767000000000,
                        },
                        {
                            "dedup_key": "claude-code:claude_sess_001:2:assistant",
                            "origin_app": "claude-code",
                            "origin_native_id": "claude_sess_001",
                            "origin_client": "Claude Code",
                            "model": "claude-opus-4-6",
                            "role": "assistant",
                            "content_md": (
                                "Implemented `HarnessRegistry`.\n\n"
                                "- [x] Wire `HarnessRegistry` into `SyncEngine`\n"
                                "- [ ] Add end-to-end drop-in plugin tests\n"
                                "- [ ] Verify 1 MB log rotation"
                            ),
                            "raw_ref": "claude-mock:claude_sess_001:2",
                            "changed_files": [str(ws_dir / "src" / "harness.py")],
                            "created_at_ms": 1767000060000,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        plugin_code = textwrap.dedent(
            f"""
            import json
            from pathlib import Path
            from codex_agy_bridge.harness import BaseHarnessAdapter, HarnessCapabilities, HarnessSpec

            STORE_DIR = Path({str(store_dir)!r})

            class MockClaudeHarness(BaseHarnessAdapter):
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

                @property
                def spec(self):
                    return self._SPEC

                def has_local_native_source(self, native_id, raw_ref):
                    return raw_ref.startswith("claude-mock:") and (STORE_DIR / f"{{native_id}}.json").is_file()

                def list_sessions(self, workspace_path=None, query="", limit=50):
                    out = []
                    for p in sorted(STORE_DIR.glob("*.json")):
                        m = self.get_session_meta(p.stem)
                        if m:
                            out.append(m)
                    return out[:limit]

                def get_session_meta(self, native_id):
                    p = STORE_DIR / f"{{native_id}}.json"
                    if not p.is_file():
                        return None
                    data = json.loads(p.read_text(encoding="utf-8"))
                    return {{
                        "app_kind": "claude-code",
                        "native_id": native_id,
                        "title": data["title"],
                        "preview": data["title"],
                        "workspace_path": data["workspace_path"],
                        "originator": "Claude Code",
                        "model": data["model"],
                        "created_at_ms": data["created_at_ms"],
                        "updated_at_ms": data["updated_at_ms"],
                        "native_active": False,
                    }}

                def read_session_events(self, native_id, limit=300):
                    p = STORE_DIR / f"{{native_id}}.json"
                    if not p.is_file():
                        return []
                    data = json.loads(p.read_text(encoding="utf-8"))
                    return list(data.get("events") or [])[-limit:]

                def resume_command(self, native_id, workspace_path=""):
                    return f"claude --resume {{native_id}}"
            """
        ).strip()
        (harnesses_dir / "claude_code_mock.py").write_text(plugin_code, encoding="utf-8")

        cfg = BridgeConfig()
        engine = SyncEngine(cfg)

        # 1. Verify custom harness discovery
        self.assertIn("claude-code", engine.harnesses.kinds())
        self.assertEqual(engine.harnesses.plugin_errors, [])
        unified = engine.list_unified_sessions()
        self.assertEqual(len(unified["extra_sessions"].get("claude-code") or []), 1)
        self.assertTrue(any(h["kind"] == "claude-code" for h in unified["harnesses"]))

        # 2. Verify foreign-only sidebar glyph badge for custom harness
        self.assertEqual(
            format_badged_session_title("Adapter work", ["claude-code"], target_app="antigravity"),
            "✻ Adapter work",
        )
        self.assertEqual(
            format_badged_session_title("Adapter work", ["claude-code"], target_app="claude-code"),
            "Adapter work",
        )

        # 3. Bind custom harness session -> verify pointer-only zero-duplicate storage + on-demand hydration!
        bound = engine.bind_sessions(extra_bindings={"claude-code": "claude_sess_001"})
        sid = bound["shared_id"]
        self.assertEqual(bound["harvested_events"], 2)

        raw_unhydrated = engine.store.list_events(shared_id=sid, hydrate=False)
        self.assertEqual(len(raw_unhydrated), 2)
        for ev in raw_unhydrated:
            self.assertEqual(ev["content_md"], "")  # Zero duplicated text in bridge.sqlite!

        tl = engine.read_timeline(shared_id=sid, refresh=False)
        self.assertTrue(tl["ok"])
        self.assertEqual(len(tl["events"]), 2)
        self.assertIn("HarnessRegistry", tl["events"][1]["content_md"])

        # 4. Verify Task Continuity brief extracted pending checklist items from Claude Code
        cont = tl["continuity"]
        self.assertEqual(cont["turn_outcome"], "has_pending_subtasks")
        self.assertTrue(cont["needs_continuation"])
        self.assertEqual(cont["last_harness_label"], "Claude")
        self.assertIn("Add end-to-end drop-in plugin tests", cont["pending_tasks"])

        # 5. Handoff to Antigravity with auto_resume=True (offline Sidecar -> returns ready_prompt with capsule)
        ho = engine.handoff(target_app="antigravity", shared_id=sid, auto_resume=True)
        self.assertTrue(ho["ok"])
        self.assertIn("<task_continuity_capsule", ho.get("ready_prompt", ""))
        self.assertIn("Add end-to-end drop-in plugin tests", ho.get("ready_prompt", ""))

        # 6. Handoff back to custom harness
        ho_ext = engine.handoff(target_app="claude-code", shared_id=sid, auto_resume=True)
        self.assertTrue(ho_ext["ok"])
        self.assertEqual(ho_ext["resume_command"], "claude --resume claude_sess_001")

    def test_interrupted_turn_and_live_dirty_git_continuity_capsule(self) -> None:
        """Verify mid-turn interruption + uncommitted git status files flow into <task_continuity_capsule>."""
        repo = self.root / "git_project"
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
        tracked = repo / "app.py"
        tracked.write_text("print('v1')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

        # Modify tracked file + create untracked file (simulating mid-turn partial edits before rate-limit/interrupt)
        tracked.write_text("print('v2 partial edit')\n", encoding="utf-8")
        (repo / "new_helper.py").write_text("def helper(): pass\n", encoding="utf-8")

        git_info = probe_workspace_working_tree(str(repo), use_cache=False)
        self.assertTrue(git_info["is_git_repo"])
        self.assertEqual(git_info["dirty_count"], 2)

        events = [
            {
                "seq": 1,
                "origin_app": "codex",
                "origin_native_id": "01a2b6b6-2d53-7c50-b521-256b409ea4cf",
                "origin_client": "Codex Desktop",
                "model": "gpt-5.4",
                "role": "user",
                "content_md": "Migrate app.py to use new_helper.py and run unit tests.",
                "changed_files": [],
                "created_at_ms": 1767000100000,
            },
            {
                "seq": 2,
                "origin_app": "codex",
                "origin_native_id": "01a2b6b6-2d53-7c50-b521-256b409ea4cf",
                "origin_client": "Codex Desktop",
                "model": "gpt-5.4",
                "role": "tool_summary",
                "content_md": (
                    "- File edits: `app.py`, `new_helper.py`\n"
                    "- [Turn interrupted in Codex before final completion]"
                ),
                "changed_files": [str(tracked), str(repo / "new_helper.py")],
                "created_at_ms": 1767000120000,
            },
        ]

        brief = build_task_continuity_brief(events, workspace_path=str(repo))
        self.assertEqual(brief["turn_outcome"], "interrupted_mid_turn")
        self.assertTrue(brief["needs_continuation"])
        self.assertIn("without redoing already-applied edits", brief["resume_prompt"])
        self.assertIn("app.py", brief["resume_prompt"])

        xml = format_task_continuity_xml(brief, target_app="antigravity")
        self.assertIn('status="interrupted_mid_turn"', xml)
        self.assertIn("UNFINISHED TURN", xml)
        self.assertIn("app.py", xml)
        self.assertIn("new_helper.py", xml)

        payload, stats = build_model_delta_payload(
            shared_id="shared-1234",
            target_app="antigravity",
            events=events,
            workspace_path=str(repo),
        )
        self.assertEqual(stats["included_events"], 2)
        self.assertIn("<task_continuity_capsule", payload)
        self.assertIn("<peer_history_data>", payload)

    def test_turn_grouped_human_readable_markdown_and_basenames(self) -> None:
        """Verify tool_summary folds into the assistant turn card and changed_files render compact basenames."""
        events = [
            {
                "seq": 10,
                "origin_app": "codex",
                "origin_native_id": "01a2b6b6-0000-7000-8000-000000009999",
                "origin_client": "Codex",
                "model": "gpt-5.4",
                "role": "user",
                "content_md": "Optimize database query latency",
                "changed_files": [],
                "created_at_ms": 1767000200000,
            },
            {
                "seq": 11,
                "origin_app": "codex",
                "origin_native_id": "01a2b6b6-0000-7000-8000-000000009999",
                "origin_client": "Codex",
                "model": "gpt-5.4",
                "role": "tool_summary",
                "content_md": "- Ran `pytest -q` (exit 0)\n- Edited `store.py`",
                "changed_files": ["/workspace/project/src/codex_agy_bridge/store.py"],
                "created_at_ms": 1767000210000,
            },
            {
                "seq": 12,
                "origin_app": "codex",
                "origin_native_id": "01a2b6b6-0000-7000-8000-000000009999",
                "origin_client": "Codex",
                "model": "gpt-5.4",
                "role": "assistant",
                "content_md": "Replaced N+1 queries with batch lookups.",
                "changed_files": ["/workspace/project/src/codex_agy_bridge/sync_engine.py"],
                "created_at_ms": 1767000220000,
            },
        ]

        agy_md = build_agy_user_markdown("shared-abcd", events)
        # Coalesced into 1 single turn with folded <details> tool summary and clickable basename file link
        self.assertIn("`1` 轮更新", agy_md)
        self.assertIn("次工具调用", agy_md)
        self.assertIn("[store.py](file:///workspace/project/src/codex_agy_bridge/store.py)", agy_md)
        self.assertIn("Replaced N+1 queries with batch lookups.", agy_md)

        turns = group_events_into_mirror_turns("shared-abcd", events)
        self.assertEqual(len(turns), 1)
        codex_user, codex_asst = format_codex_mirror_turn(turns[0])
        self.assertIsNotNone(codex_user)
        self.assertIsNotNone(codex_asst)
        assert codex_asst is not None
        self.assertIn("`store.py`", codex_asst)
        self.assertIn("`sync_engine.py`", codex_asst)
        self.assertNotIn("/workspace/project/src/codex_agy_bridge/store.py", codex_asst)

    def test_daemon_log_rotation_passive_maintenance_and_harnesses_endpoint(self) -> None:
        """Verify 1 MB log rotation, passive_maintenance(), bounded SSE queues, and /api/harnesses."""
        cfg = BridgeConfig()
        for idx in range(30):
            cfg.append_daemon_log("INFO", f"line-{idx}-" + ("x" * 60), max_bytes=512)
        log_file = cfg.logs_dir / "daemon.log"
        rotated_file = cfg.logs_dir / "daemon.log.1"
        self.assertTrue(log_file.is_file())
        self.assertTrue(rotated_file.is_file())
        self.assertLessEqual(log_file.stat().st_size, 700)

        # Bounded SSE subscriber eviction
        bcast = SSEBroadcaster()
        queues = [bcast.subscribe() for _ in range(SSEBroadcaster.MAX_SUBSCRIBERS + 5)]
        self.assertEqual(len(queues), SSEBroadcaster.MAX_SUBSCRIBERS + 5)
        bcast.publish("ping", {"ok": True})
        # Oldest 5 queues were evicted when cap was exceeded; newest queues receive the broadcast
        self.assertTrue(queues[0].empty())
        self.assertFalse(queues[-1].empty())

        engine = SyncEngine(cfg)
        maint = engine.store.passive_maintenance()
        self.assertTrue(maint["ok"])

        daemon = BridgeDaemon(config=cfg, engine=engine, host="127.0.0.1", port=0, enable_bg_sync=False)
        port = daemon.start_background()
        try:
            headers = {"Authorization": f"Bearer {daemon.token}"}
            req_h = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers=headers)
            with urllib.request.urlopen(req_h, timeout=3.0) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(health["ok"])
            self.assertEqual(health["version"], "0.3.0")
            self.assertIn("uptime_sec", health)
            self.assertIn("auto_sync_runs", health)
            self.assertIn("harnesses", health)

            req_har = urllib.request.Request(f"http://127.0.0.1:{port}/api/harnesses", headers=headers)
            with urllib.request.urlopen(req_har, timeout=3.0) as resp:
                har = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(har["ok"])
            kinds = {h["kind"] for h in har["harnesses"]}
            self.assertIn("codex", kinds)
            self.assertIn("antigravity", kinds)
        finally:
            daemon.stop()


if __name__ == "__main__":
    unittest.main()
