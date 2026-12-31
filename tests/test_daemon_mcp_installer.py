"""End-to-end tests for BridgeDaemon (HTTP/auth/UI), MCP Server (MCP App), and Installer."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codex_agy_bridge import APP_ANTIGRAVITY, APP_CODEX
from codex_agy_bridge.config import BridgeConfig
from codex_agy_bridge.daemon import BridgeDaemon
from codex_agy_bridge.installer import (
    TOML_BEGIN,
    install_antigravity_plugin,
    install_codex_integration,
    repo_root,
    run_doctor,
    uninstall_all,
)
from codex_agy_bridge.mcp_server import APP_RESOURCE_URI, BridgeMCPServer
from codex_agy_bridge.sync_engine import SyncEngine


class TestDaemonMcpAndInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config = BridgeConfig(
            bridge_home=root / "bridge",
            codex_home=root / "codex",
            agy_home=root / "agy",
            agy_config_home=root / "agy_cfg",
        )
        self.engine = SyncEngine(self.config)
        self.daemon = BridgeDaemon(self.config, engine=self.engine, port=0)
        self.port = self.daemon.start_background()

    def tearDown(self) -> None:
        self.daemon.stop()
        self.tmp.cleanup()

    def _http(self, method: str, path: str, body=None, auth: bool = True):
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.daemon.token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def test_daemon_auth_ui_and_api(self) -> None:
        # 1. Companion UI serves bundled single-file HTML with injected loopback token
        status, html = self._http("GET", "/", auth=False)
        self.assertEqual(status, 200)
        self.assertIn("Session Bridge", html)
        self.assertIn(f'meta name="bridge-token" content="{self.daemon.token}"', html)

        # 2. API rejects unauthorized requests
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._http("GET", "/api/health", auth=False)
        self.assertEqual(ctx.exception.code, 401)

        # 3. Authorized health & compact & bind & lock workflow
        status, raw = self._http("GET", "/api/health")
        self.assertEqual(status, 200)
        health_obj = json.loads(raw)
        self.assertTrue(health_obj["ok"])
        self.assertTrue(bool(health_obj.get("code_fingerprint")))

        c_status, c_raw = self._http("POST", "/api/compact", body={"max_journal_rows": 500})
        self.assertEqual(c_status, 200)
        self.assertTrue(json.loads(c_raw)["ok"])

        _, bind_raw = self._http(
            "POST",
            "/api/bind",
            body={"codex_thread_id": "cx-api-1", "agy_conversation_id": "ag-api-1", "title": "API Shared"},
        )
        sid = json.loads(bind_raw)["session"]["shared_id"]

        _, acq_raw = self._http(
            "POST",
            "/api/lock/acquire",
            body={"shared_id": sid, "holder_app": APP_CODEX, "holder_native_id": "cx-api-1"},
        )
        self.assertTrue(json.loads(acq_raw)["acquired"])

        _, insp_raw = self._http("GET", f"/api/lock/inspect?shared_id={sid}")
        self.assertTrue(json.loads(insp_raw)["locked"])

    def test_mcp_server_protocol_and_mcp_app_resource(self) -> None:
        mcp = BridgeMCPServer(config=self.config, engine=self.engine)

        init = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "codex-agy-bridge")

        tools_resp = mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
        self.assertIn("bridge_open_console", tools)
        console_meta = tools["bridge_open_console"]["_meta"]
        self.assertEqual(console_meta["ui"]["resourceUri"], APP_RESOURCE_URI)
        ep_types = {e["type"] for e in console_meta["com.google.antigravity/ui"]["entrypoints"]}
        self.assertEqual(ep_types, {"aux_pane", "global"})

        res_read = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": APP_RESOURCE_URI}}
        )
        content = res_read["result"]["contents"][0]
        self.assertEqual(content["mimeType"], "text/html;profile=mcp-app")
        self.assertGreater(len(content["text"]), 50_000)

        call_open = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bridge_open_console", "arguments": {}}}
        )
        self.assertIn("structuredContent", call_open["result"])
        self.assertIn("shared_sessions", call_open["result"]["structuredContent"])

    def test_mcp_all_tools_annotations_and_dispatch_coverage(self) -> None:
        """Verify every MCP tool declares all 4 boolean MCP ToolAnnotations hints and is covered by tools/call tests."""
        mcp = BridgeMCPServer(config=self.config, engine=self.engine)
        tools_resp = mcp.handle_request({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
        tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
        self.assertEqual(len(tools), 18)

        # 1. Every tool MUST declare non-empty description + all 4 explicit boolean hints
        required_hints = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
        for name, spec in tools.items():
            self.assertTrue(isinstance(spec.get("description"), str) and spec["description"].strip(), f"{name} missing description")
            ann = spec.get("annotations")
            self.assertIsInstance(ann, dict, f"{name} missing annotations")
            for h in required_hints:
                self.assertIn(h, ann, f"{name} missing annotation {h}")
                self.assertIsInstance(ann[h], bool, f"{name}.{h} must be bool")

        # Spot-check semantic accuracy of read-only vs destructive annotations
        for ro_name in ("bridge_open_console", "bridge_list_sessions", "bridge_read_timeline", "bridge_list_projects", "bridge_devices", "bridge_health"):
            self.assertTrue(tools[ro_name]["annotations"]["readOnlyHint"], ro_name)
            self.assertFalse(tools[ro_name]["annotations"]["destructiveHint"], ro_name)
        for dest_name in ("bridge_delete_session", "bridge_cleanup_sessions"):
            self.assertFalse(tools[dest_name]["annotations"]["readOnlyHint"], dest_name)
            self.assertTrue(tools[dest_name]["annotations"]["destructiveHint"], dest_name)

        # 2. Invoke EVERY ONE of the 18 MCP tools through JSON-RPC tools/call!
        req_id = 100
        def call(tool_name: str, arguments: dict) -> dict:
            nonlocal req_id
            req_id += 1
            resp = mcp.handle_request(
                {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}}
            )
            self.assertIsNotNone(resp)
            assert resp is not None
            self.assertIn("result", resp, f"{tool_name} returned error frame: {resp}")
            return resp["result"]

        # Read-only / inspection tools
        r_open = call("bridge_open_console", {})
        self.assertFalse(r_open.get("isError", False))

        r_list = call("bridge_list_sessions", {"limit": 10})
        self.assertFalse(r_list.get("isError", False))

        r_projs = call("bridge_list_projects", {"limit": 10})
        self.assertFalse(r_projs.get("isError", False))

        r_devs = call("bridge_devices", {})
        self.assertFalse(r_devs.get("isError", False))

        r_health = call("bridge_health", {})
        self.assertFalse(r_health.get("isError", False))
        self.assertTrue(r_health["structuredContent"]["ok"])

        # Session lifecycle tools: bind -> timeline -> lock -> queue -> mirror -> handoff -> archive -> unbind -> delete
        ws_dir = Path(self.tmp.name) / "mcp_ws"
        ws_dir.mkdir(exist_ok=True)
        r_bind = call(
            "bridge_bind_sessions",
            {"codex_thread_id": "cx-mcp-1", "agy_conversation_id": "ag-mcp-1", "title": "MCP Cov Session", "workspace_path": str(ws_dir)},
        )
        self.assertFalse(r_bind.get("isError", False))
        sid = r_bind["structuredContent"]["session"]["shared_id"]

        r_tl = call("bridge_read_timeline", {"shared_id": sid, "limit": 20})
        self.assertFalse(r_tl.get("isError", False))

        r_lock = call(
            "bridge_lock_control",
            {"action": "acquire", "shared_id": sid, "app_kind": APP_CODEX, "native_id": "cx-mcp-1"},
        )
        self.assertFalse(r_lock.get("isError", False))
        self.assertTrue(r_lock["structuredContent"]["acquired"])

        r_q = call(
            "bridge_queue_message",
            {"shared_id": sid, "target_app": APP_ANTIGRAVITY, "message_text": "Queued via MCP test"},
        )
        self.assertFalse(r_q.get("isError", False))
        self.assertEqual(r_q["structuredContent"]["queue_item"]["message_text"], "Queued via MCP test")

        r_ho = call(
            "bridge_handoff",
            {"target_app": APP_ANTIGRAVITY, "shared_id": sid, "prompt": "Handoff while locked queues safely"},
        )
        self.assertFalse(r_ho.get("isError", False))
        self.assertEqual(r_ho["structuredContent"]["status"], "queued")

        # Release lock so mirror/sync/archive/delete run cleanly
        call("bridge_lock_control", {"action": "release", "shared_id": sid, "app_kind": APP_CODEX, "native_id": "cx-mcp-1"})

        r_mir = call("bridge_mirror_now", {"shared_id": sid})
        self.assertFalse(r_mir.get("isError", False))

        r_sp = call("bridge_sync_project", {"workspace_path": str(ws_dir), "dry_run": True})
        self.assertFalse(r_sp.get("isError", False))
        self.assertTrue(r_sp["structuredContent"]["dry_run"])

        r_as = call("bridge_auto_sync", {"enabled": False})
        self.assertFalse(r_as.get("isError", False))
        self.assertFalse(r_as["structuredContent"]["enabled"])

        r_sn = call("bridge_sync_now", {})
        self.assertFalse(r_sn.get("isError", False))

        r_cl = call("bridge_cleanup_sessions", {"dry_run": True})
        self.assertFalse(r_cl.get("isError", False))
        self.assertTrue(r_cl["structuredContent"]["dry_run"])

        r_arch = call("bridge_archive_session", {"shared_id": sid, "archived": True})
        self.assertFalse(r_arch.get("isError", False))

        r_unb = call("bridge_unbind_session", {"app_kind": APP_ANTIGRAVITY, "native_id": "ag-mcp-1"})
        self.assertFalse(r_unb.get("isError", False))
        self.assertTrue(r_unb["structuredContent"]["ok"])

        r_del = call("bridge_delete_session", {"shared_id": sid})
        self.assertFalse(r_del.get("isError", False))
        self.assertTrue(r_del["structuredContent"]["deleted"])

    def test_installer_idempotent_preserve_and_uninstall(self) -> None:
        # Seed pre-existing user Codex hooks & config.toml to verify zero clobbering
        self.config.codex_home.mkdir(parents=True, exist_ok=True)
        existing_hooks = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo keep-me"}]}]}}
        (self.config.codex_home / "hooks.json").write_text(json.dumps(existing_hooks), encoding="utf-8")
        (self.config.codex_home / "config.toml").write_text('[features]\nhooks = true\n', encoding="utf-8")

        ag_res = install_antigravity_plugin(self.config, source_root=repo_root(), dev_symlink=False)
        self.assertTrue(ag_res["ok"])
        plugin_dir = self.config.agy_config_home / "plugins" / "codex-agy-bridge"
        self.assertTrue((plugin_dir / "plugin.json").is_file())
        self.assertTrue((plugin_dir / "ui" / "app.html").is_file())
        sidecar_dir = plugin_dir / "sidecars" / "bridge-daemon"
        self.assertTrue((sidecar_dir / "sidecar.json").is_file())
        ino_plugin_before = plugin_dir.stat().st_ino
        ino_sidecar_before = sidecar_dir.stat().st_ino

        # Re-installing must preserve directory inodes so running Sidecar cwd stays valid
        ag_res2 = install_antigravity_plugin(self.config, source_root=repo_root(), dev_symlink=False)
        self.assertTrue(ag_res2["ok"])
        self.assertEqual(plugin_dir.stat().st_ino, ino_plugin_before)
        self.assertEqual(sidecar_dir.stat().st_ino, ino_sidecar_before)

        # Install Codex integration twice (idempotency check!)
        cx_res1 = install_codex_integration(self.config, install_root=plugin_dir)
        cx_res2 = install_codex_integration(self.config, install_root=plugin_dir)
        self.assertTrue(cx_res1["ok"] and cx_res2["ok"])

        merged_hooks = json.loads((self.config.codex_home / "hooks.json").read_text(encoding="utf-8"))
        # User's unrelated Stop hook preserved + exactly 1 bridge Stop hook
        self.assertEqual(len(merged_hooks["hooks"]["Stop"]), 2)
        # Interrupt timeout must be 3s (zero Codex warnings!)
        self.assertEqual(merged_hooks["hooks"]["Interrupt"][0]["hooks"][0]["timeout"], 3)

        merged_toml = (self.config.codex_home / "config.toml").read_text(encoding="utf-8")
        self.assertEqual(merged_toml.count(TOML_BEGIN), 1)
        self.assertIn("hooks = true", merged_toml)

        doc = run_doctor(self.config)
        self.assertTrue(doc["antigravity"]["plugin_installed"])
        self.assertTrue(doc["codex"]["hooks_registered"])
        self.assertTrue(doc["codex"]["mcp_registered"])

        # Uninstall cleans bridge entries while keeping user's own hook & TOML
        u_res = uninstall_all(self.config, purge_data=False)
        self.assertTrue(u_res["ok"])
        self.assertFalse(plugin_dir.exists())
        after_hooks = json.loads((self.config.codex_home / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(after_hooks["hooks"]["Stop"]), 1)
        self.assertEqual(after_hooks["hooks"]["Stop"][0]["hooks"][0]["command"], "echo keep-me")
        after_toml = (self.config.codex_home / "config.toml").read_text(encoding="utf-8")
        self.assertNotIn(TOML_BEGIN, after_toml)
        self.assertIn("hooks = true", after_toml)

    def test_slim_codex_harvest_and_agy_stat_cache(self) -> None:
        import sqlite3

        self.config.codex_home.mkdir(parents=True, exist_ok=True)
        hdb = self.config.codex_history_db
        conn = sqlite3.connect(str(hdb))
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
            tid = "cx-huge-1"
            conn.execute(
                "INSERT INTO thread_turns VALUES (?, 't1', 'completed', 'm-final')",
                (tid,),
            )
            conn.execute(
                "INSERT INTO thread_items VALUES (?, 't1', 'u1', 1, 1700000001000, 'userMessage', ?)",
                (tid, json.dumps({"content": [{"type": "text", "text": "Profile daemon memory"}]})),
            )
            conn.execute(
                "INSERT INTO thread_items VALUES (?, 't1', 'r1', 2, 1700000001500, 'reasoning', ?)",
                (tid, json.dumps({"summary": "internal chain"})),
            )
            huge_stdout = "X" * 120_000
            conn.execute(
                "INSERT INTO thread_items VALUES (?, 't1', 'c1', 3, 1700000002000, 'commandExecution', ?)",
                (
                    tid,
                    json.dumps(
                        {
                            "command": "/bin/zsh -lc 'pytest -q'",
                            "exitCode": 0,
                            "durationMs": 420,
                            "aggregatedOutput": huge_stdout,
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO thread_items VALUES (?, 't1', 'm-final', 4, 1700000003000, 'agentMessage', ?)",
                (tid, json.dumps({"text": "All tests green."})),
            )
            conn.commit()
        finally:
            conn.close()

        evs1 = self.engine.codex.read_thread_events(tid)
        self.assertEqual([e["role"] for e in evs1], ["user", "tool_summary", "assistant"])
        self.assertIn("pytest -q", evs1[1]["content_md"])
        self.assertNotIn("XXXX", evs1[1]["content_md"])
        # Second read hits O(1) ordinal cache and returns independent copy
        evs2 = self.engine.codex.read_thread_events(tid)
        self.assertEqual(evs1, evs2)

        # Antigravity transcript stat cache
        cid = "ag-cache-1"
        tdir = self.config.agy_brain_dir / cid / ".system_generated" / "logs"
        tdir.mkdir(parents=True, exist_ok=True)
        tp = tdir / "transcript.jsonl"
        tp.write_text(
            json.dumps({"type": "USER_INPUT", "step_index": 0, "content": "Hi AGY", "created_at": "2026-12-30T10:00:00Z"})
            + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "content": "Hello!", "model": "gemini", "created_at": "2026-12-30T10:00:02Z"})
            + "\n",
            encoding="utf-8",
        )
        ag_ev1 = self.engine.agy.read_conversation_events(cid)
        self.assertEqual(len(ag_ev1), 2)
        ag_ev2 = self.engine.agy.read_conversation_events(cid)
        self.assertEqual(ag_ev1, ag_ev2)

    def test_auto_queue_drain_caller_autodetect_and_timeline_pagination(self) -> None:
        import os
        from unittest.mock import patch

        mcp = BridgeMCPServer(config=self.config, engine=self.engine)
        sess = self.engine.bind_sessions(
            codex_thread_id="cx-drain-1",
            agy_conversation_id="ag-drain-1",
            title="Auto Drain & Pagination",
        )
        sid = sess["shared_id"]

        # Seed 5 events and verify has_older + before_seq pagination
        evs = [
            {
                "dedup_key": f"manual:{i}",
                "origin_app": APP_CODEX,
                "origin_native_id": "cx-drain-1",
                "role": "user" if i % 2 == 1 else "assistant",
                "content_md": f"Turn {i}",
                "created_at_ms": 1700000000000 + i * 1000,
            }
            for i in range(1, 6)
        ]
        self.engine.store.append_events(sid, evs)
        page_latest = self.engine.read_timeline(shared_id=sid, after_seq=3, limit=10, refresh=False)
        self.assertTrue(page_latest["ok"])
        self.assertTrue(page_latest["has_older"])
        page_older = self.engine.read_timeline(
            shared_id=sid,
            before_seq=page_latest["oldest_seq"],
            limit=10,
            refresh=False,
        )
        self.assertEqual(len(page_older["events"]), 3)

        # Auto-detect active caller session via ANTIGRAVITY_CONVERSATION_ID when shared_id is omitted!
        with patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "ag-drain-1"}):
            auto_tl = mcp.call_tool("bridge_read_timeline", {"limit": 10})
            self.assertFalse(auto_tl.get("isError", False))
            self.assertEqual(auto_tl["structuredContent"]["session"]["shared_id"], sid)

        # Lock by Antigravity -> enqueue message for Codex -> releasing lock auto-drains via codex.queue_message!
        self.engine.locks.acquire(sid, APP_ANTIGRAVITY, "ag-drain-1")
        q_item = self.engine.store.enqueue_message(sid, APP_CODEX, "Auto-dispatched after unlock!")
        self.assertEqual(len(self.engine.store.list_queue(sid, status="pending")), 1)

        with patch.object(self.engine.codex, "queue_message", return_value={"ok": True, "thread_id": "cx-drain-1"}) as mock_q:
            # Ensure codex_bin is truthy even on CI images without codex installed
            self.config.codex_bin = "/usr/bin/true"
            exit_res = self.engine.complete_turn_exit(APP_ANTIGRAVITY, "ag-drain-1")
            self.assertTrue(exit_res["released"])
            self.assertEqual(exit_res["queue_drain"]["dispatched_count"], 1)
            mock_q.assert_called_once_with("cx-drain-1", "Auto-dispatched after unlock!")
        self.assertEqual(len(self.engine.store.list_queue(sid, status="pending")), 0)
        self.assertEqual(self.engine.store.get_queued_message(q_item["id"])["status"], "dispatched")


if __name__ == "__main__":
    unittest.main()
