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

        # 3. Authorized health & bind & lock workflow
        status, raw = self._http("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ok"])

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
        self.assertTrue((plugin_dir / "sidecars" / "bridge-daemon" / "sidecar.json").is_file())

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


if __name__ == "__main__":
    unittest.main()
