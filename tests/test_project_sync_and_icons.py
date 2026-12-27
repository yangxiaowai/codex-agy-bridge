"""Tests for project-wide conversation sync and dynamic 🟢 / 🟣 / 🟢🟣 origin icon badges."""

from __future__ import annotations

import datetime
import json
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codex_agy_bridge import APP_ANTIGRAVITY, APP_CODEX
from codex_agy_bridge.config import BridgeConfig
from codex_agy_bridge.hooks_agy import process_agy_hook
from codex_agy_bridge.security import (
    ORIGIN_ICON_AGY,
    ORIGIN_ICON_BOTH,
    ORIGIN_ICON_CODEX,
    format_badged_session_title,
    origin_icon_for_apps,
    strip_origin_title_prefix,
)
from codex_agy_bridge.sync_engine import SyncEngine


def _seed_agy_summaries(agy_home: Path, rows: list[tuple[str, str, str, str]]) -> None:
    """Seed conversation_summaries.db with (conv_id, title, workspace_path, project_id)."""
    agy_home.mkdir(parents=True, exist_ok=True)
    db = agy_home / "conversation_summaries.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT,
            preview TEXT,
            step_count INTEGER,
            last_modified_time TEXT,
            workspace_uris TEXT,
            status TEXT,
            source TEXT,
            project_id TEXT,
            agent_name TEXT,
            last_user_input_time TEXT,
            killed INTEGER DEFAULT 0,
            parent_conversation_id TEXT DEFAULT '',
            nesting_depth INTEGER DEFAULT 0,
            not_fully_idle INTEGER DEFAULT 0
        )
        """
    )
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    for idx, (cid, title, ws, pid) in enumerate(rows, start=1):
        iso = (now_dt - datetime.timedelta(minutes=10 - idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            """
            INSERT OR REPLACE INTO conversation_summaries VALUES (
                ?, ?, ?, 4, ?, ?, 'IDLE', 'Antigravity App', ?, 'antigravity', ?, 0, '', 0, 0
            )
            """,
            (
                cid,
                title,
                title,
                iso,
                json.dumps([f"file://{ws}"]),
                pid,
                iso,
            ),
        )
    conn.commit()
    conn.close()


def _seed_codex_state_and_rollout(codex_home: Path, rows: list[tuple[str, str, str, str]]) -> None:
    """Seed state_5.sqlite + rollout files with (thread_id, title, cwd, user_msg)."""
    codex_home.mkdir(parents=True, exist_ok=True)
    db = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(str(db))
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
    sess_dir = codex_home / "sessions" / "2026" / "12" / "27"
    sess_dir.mkdir(parents=True, exist_ok=True)
    now_sec = int(time.time())
    for idx, (tid, title, cwd, umsg) in enumerate(rows, start=1):
        rpath = sess_dir / f"rollout-2026-12-27T08-0{idx}-00-{tid}.jsonl"
        with open(rpath, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"timestamp": "2026-12-27T08:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": tid, "cwd": cwd}}) + "\n")
            fh.write(json.dumps({"timestamp": "2026-12-27T08:00:01Z", "ordinal": 1, "type": "response_item", "payload": {"type": "message", "id": f"m-u-{idx}", "role": "user", "content": [{"type": "input_text", "text": umsg}]}}) + "\n")
            fh.write(json.dumps({"timestamp": "2026-12-27T08:00:02Z", "ordinal": 2, "type": "response_item", "payload": {"type": "message", "id": f"m-a-{idx}", "role": "assistant", "content": [{"type": "output_text", "text": f"Codex answered: {umsg}"}]}}) + "\n")
        ts = now_sec - (600 - idx * 10)
        conn.execute(
            """
            INSERT OR REPLACE INTO threads VALUES (
                ?, ?, ?, ?, ?, ?, 'vscode', 'cli', 'Codex Desktop', 'openai', 'gpt-6.3-astra',
                ?, ?, ?, ?, ?, 0, 'paginated', 120
            )
            """,
            (tid, str(rpath), ts, ts, ts * 1000, ts * 1000, cwd, title, title, umsg, umsg),
        )
    conn.commit()
    conn.close()


def _write_agy_transcript(agy_home: Path, conv_id: str, turns: list[tuple[str, str]]) -> Path:
    tpath = agy_home / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    step = 0
    with open(tpath, "w", encoding="utf-8") as fh:
        for u, a in turns:
            fh.write(json.dumps({"step_index": step, "type": "USER_INPUT", "content": u, "created_at": "2026-12-27T08:05:00Z"}, ensure_ascii=False) + "\n")
            step += 1
            fh.write(json.dumps({"step_index": step, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "content": a, "created_at": "2026-12-27T08:05:04Z"}, ensure_ascii=False) + "\n")
            step += 1
    return tpath


class TestProjectSyncAndOriginIcons(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bridge_proj_sync_"))
        self.proj_a = self.tmp / "project_alpha"
        self.proj_b = self.tmp / "project_beta"
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self.cfg = BridgeConfig(
            bridge_home=self.tmp / "bridge",
            codex_home=self.tmp / "codex",
            agy_home=self.tmp / "agy",
            agy_config_home=self.tmp / "agy_cfg",
            codex_bin="/fake/codex",
            agentapi_bin=None,
            device_id_override="dev-mini",
            device_name_override="Mac mini",
        )
        self.engine = SyncEngine(self.cfg)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_origin_icon_helpers_and_prefix_stripping(self) -> None:
        self.assertEqual(origin_icon_for_apps([APP_CODEX]), ORIGIN_ICON_CODEX)
        self.assertEqual(origin_icon_for_apps([APP_ANTIGRAVITY]), ORIGIN_ICON_AGY)
        self.assertEqual(origin_icon_for_apps([APP_CODEX, APP_ANTIGRAVITY]), ORIGIN_ICON_BOTH)
        self.assertEqual(origin_icon_for_apps([APP_ANTIGRAVITY, APP_CODEX]), ORIGIN_ICON_BOTH)
        # Foreign-only rule: same-app native single-origin chats carry ZERO prefix!
        self.assertEqual(origin_icon_for_apps([APP_CODEX], target_app=APP_CODEX), "")
        self.assertEqual(origin_icon_for_apps([APP_ANTIGRAVITY], target_app=APP_ANTIGRAVITY), "")
        self.assertEqual(origin_icon_for_apps([APP_CODEX], target_app=APP_ANTIGRAVITY), "❖")
        self.assertEqual(origin_icon_for_apps([APP_ANTIGRAVITY], target_app=APP_CODEX), "✦")
        self.assertEqual(origin_icon_for_apps([APP_CODEX, APP_ANTIGRAVITY], target_app=APP_CODEX), "⇄")
        self.assertEqual(origin_icon_for_apps([APP_CODEX, APP_ANTIGRAVITY], target_app=APP_ANTIGRAVITY), "⇄")
        # Strips all legacy & new prefixes cleanly
        self.assertEqual(strip_origin_title_prefix("🟢🟣 ⇄ 设计论文主图"), "设计论文主图")
        self.assertEqual(strip_origin_title_prefix("[Codex·AGY] 设计论文主图"), "设计论文主图")
        self.assertEqual(strip_origin_title_prefix("[AGY] 论文主图"), "论文主图")
        self.assertEqual(strip_origin_title_prefix("❖ 论文主图"), "论文主图")
        self.assertEqual(strip_origin_title_prefix("✦ 论文主图"), "论文主图")
        self.assertEqual(format_badged_session_title("[AGY] 设计论文主图", [APP_CODEX, APP_ANTIGRAVITY]), "⇄ 设计论文主图")
        self.assertEqual(format_badged_session_title("🟢 API 重构", [APP_CODEX], target_app=APP_ANTIGRAVITY), "❖ API 重构")
        self.assertEqual(format_badged_session_title("[Codex] API 重构", [APP_CODEX], target_app=APP_CODEX), "API 重构")
        self.assertEqual(format_badged_session_title("[AGY] API 重构", [APP_ANTIGRAVITY], target_app=APP_ANTIGRAVITY), "API 重构")

    def test_shared_project_merging_same_folder_diff_names_and_same_name_diff_folders(self) -> None:
        # Case 1: SAME folder, DIFFERENT app names (Codex: "单词记忆程序", Antigravity: "kaoyan-vocab")
        vocab_dir = self.tmp / "kaoyan-vocab"
        vocab_dir.mkdir()
        # Case 2: DIFFERENT folders, SAME project name ("ERP系统" on disk_a vs disk_b)
        erp_a = self.tmp / "disk_a" / "ERP系统"
        erp_b = self.tmp / "disk_b" / "ERP系统"
        erp_a.mkdir(parents=True)
        erp_b.mkdir(parents=True)

        # Seed Codex projects + project_roots + threads
        self.cfg.codex_home.mkdir(parents=True, exist_ok=True)
        cdb = self.cfg.codex_home / "state_5.sqlite"
        conn = sqlite3.connect(str(cdb))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, name TEXT, metadata TEXT, position INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS project_roots (project_id TEXT, position INTEGER, path TEXT)"
        )
        conn.execute("INSERT INTO projects VALUES ('cx-p-vocab', '单词记忆程序', '{}', 0, 1000, 2000)")
        conn.execute("INSERT INTO project_roots VALUES ('cx-p-vocab', 0, ?)", (str(vocab_dir),))
        conn.execute("INSERT INTO projects VALUES ('cx-p-erp', 'ERP系统', '{}', 1, 1000, 3000)")
        conn.execute("INSERT INTO project_roots VALUES ('cx-p-erp', 0, ?)", (str(erp_a),))
        conn.commit()
        conn.close()
        _seed_codex_state_and_rollout(
            self.cfg.codex_home,
            [
                ("cx-vocab-1", "优化背词曲线", str(vocab_dir), "优化艾宾浩斯复习算法"),
                ("cx-erp-1", "ERP 库存接口", str(erp_a), "完善库存扣减接口"),
            ],
        )

        # Seed Antigravity conversations in same vocab_dir (different name!) and erp_b (same name, different path!)
        _seed_agy_summaries(
            self.cfg.agy_home,
            [
                ("ag-vocab-1", "Vocab UI Redesign", str(vocab_dir), "ag-p-vocab"),
                ("ag-erp-1", "ERP 权限设计", str(erp_b), "ag-p-erp"),
            ],
        )

        projs = self.engine.list_projects()
        # 1. Vocab merged by SAME folder -> MUST display BOTH app names (`names_differ=True`)!
        vocab_p = next(p for p in projs if str(vocab_dir.resolve()) in p["workspace_paths"])
        self.assertTrue(vocab_p["names_differ"])
        self.assertEqual(vocab_p["codex_name"], "单词记忆程序")
        self.assertEqual(vocab_p["agy_name"], "kaoyan-vocab")
        self.assertEqual(vocab_p["display_name"], "单词记忆程序 / kaoyan-vocab")
        self.assertEqual(vocab_p["contributing_apps"], [APP_CODEX, APP_ANTIGRAVITY])
        self.assertEqual(vocab_p["codex_count"], 1)
        self.assertEqual(vocab_p["antigravity_count"], 1)

        # 2. ERP merged by SAME project name across different paths -> single shared name (`names_differ=False`)!
        erp_p = next(p for p in projs if p["display_name"] == "ERP系统")
        self.assertFalse(erp_p["names_differ"])
        self.assertEqual(erp_p["contributing_apps"], [APP_CODEX, APP_ANTIGRAVITY])
        self.assertIn(str(erp_a.resolve()), erp_p["workspace_paths"])
        self.assertIn(str(erp_b.resolve()), erp_p["workspace_paths"])
        self.assertEqual(erp_p["codex_count"], 1)
        self.assertEqual(erp_p["antigravity_count"], 1)

        # 3. Sync dry-run by project name ("ERP系统") picks up conversations across BOTH merged roots!
        dry = self.engine.sync_project(project_key="ERP系统", dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertEqual(len(dry["to_mirror_to_codex"]), 1)
        self.assertEqual(len(dry["to_mirror_to_antigravity"]), 1)
        self.assertEqual(dry["to_mirror_to_codex"][0]["planned_title"], "✦ ERP 权限设计")
        self.assertEqual(dry["to_mirror_to_antigravity"][0]["planned_title"], "❖ ERP 库存接口")

    def test_project_discovery_dry_run_sync_and_dynamic_dual_icon_upgrade(self) -> None:
        # Seed Project Alpha (1 Codex-only + 1 AGY-only) and Project Beta (1 AGY-only, must remain untouched!)
        _seed_codex_state_and_rollout(
            self.cfg.codex_home,
            [("cx-alpha-1", "设计主图 Fig.1", str(self.proj_a), "画一张论文主图")],
        )
        _seed_agy_summaries(
            self.cfg.agy_home,
            [
                ("ag-alpha-1", "Zotero 论文下载", str(self.proj_a), "proj-alpha-uuid"),
                ("ag-beta-1", "Beta 无关对话", str(self.proj_b), "proj-beta-uuid"),
            ],
        )
        _write_agy_transcript(self.cfg.agy_home, "ag-alpha-1", [("下载缺失的 3 篇 PDF", "已完成下载并归档。")])

        # 1. Resolve Antigravity project_id from workspace path
        self.assertEqual(self.engine.agy.resolve_project_id(str(self.proj_a)), "proj-alpha-uuid")
        self.assertEqual(self.engine.agy.resolve_project_id(str(self.proj_b)), "proj-beta-uuid")

        # 2. List projects detects both Alpha and Beta accurately
        projs = self.engine.list_projects()
        by_path = {p["workspace_path"]: p for p in projs}
        self.assertEqual(by_path[str(self.proj_a.resolve())]["codex_unbound"], 1)
        self.assertEqual(by_path[str(self.proj_a.resolve())]["antigravity_unbound"], 1)
        self.assertEqual(by_path[str(self.proj_b.resolve())]["antigravity_unbound"], 1)

        # 3. Dry run previews exact planned icons without mutating store
        dry = self.engine.sync_project(str(self.proj_a), dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["resolved_project_id"], "proj-alpha-uuid")
        self.assertEqual(dry["to_mirror_to_codex"][0]["planned_title"], "✦ Zotero 论文下载")
        self.assertEqual(dry["to_mirror_to_antigravity"][0]["planned_title"], "❖ 设计主图 Fig.1")
        self.assertEqual(len(self.engine.store.list_shared_sessions()), 0)

        # 4. Execute bidirectional sync_project on Project Alpha (mocking external RPC creates & renames)
        created_codex: list[dict] = []
        created_agy: list[dict] = []
        renamed_codex: list[tuple[str, str]] = []
        renamed_agy: list[tuple[str, str]] = []

        def fake_create_cx(**kw):
            tid = f"cx-mirrored-{len(created_codex) + 1}"
            created_codex.append({"tid": tid, **kw})
            return {"ok": True, "thread_id": tid}

        def fake_create_ag(**kw):
            cid = f"ag-mirrored-{len(created_agy) + 1}"
            created_agy.append({"cid": cid, **kw})
            return {"ok": True, "conversation_id": cid}

        section_moves: list[tuple[str, str]] = []
        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(self.engine.codex, "ensure_project", return_value={"ok": True, "project_id": "cx-proj-alpha"}),
            mock.patch.object(self.engine.codex, "create_thread_with_context", side_effect=fake_create_cx),
            mock.patch.object(self.engine.agy, "create_conversation", side_effect=fake_create_ag),
            mock.patch.object(self.engine.codex, "set_thread_name", side_effect=lambda t, n: (renamed_codex.append((t, n)), {"ok": True})[1]),
            mock.patch.object(self.engine.codex, "assign_thread_section", side_effect=lambda t, b: (section_moves.append((t, b)), {"ok": True, "moved": True})[1]),
            mock.patch.object(self.engine.agy, "update_conversation_title", side_effect=lambda c, n: (renamed_agy.append((c, n)), True)[1]),
        ):
            res = self.engine.sync_project(str(self.proj_a))

        self.assertTrue(res["ok"])
        self.assertEqual(res["summary"]["to_codex"], 1)
        self.assertEqual(res["summary"]["to_antigravity"], 1)
        self.assertEqual(res["summary"]["errors"], 0)

        # Verify AGY -> Codex got sleek `✦` badge, Codex projectId, and mirrored events.
        # Default codex_sections_enabled=False keeps threads cleanly inside their native Projects!
        self.assertEqual(created_codex[0]["title"], "✦ Zotero 论文下载")
        self.assertEqual(created_codex[0]["project_id"], "cx-proj-alpha")
        self.assertEqual(len(created_codex[0]["mirror_events"]), 2)
        self.assertEqual(section_moves, [])
        # Verify Codex -> AGY got sleek `❖` badge, clean Turn-1 prompt for atomic multi-turn hydration, and exact projectId!
        self.assertEqual(created_agy[0]["title"], "❖ 设计主图 Fig.1")
        self.assertEqual(created_agy[0]["prompt_text"], "画一张论文主图")
        self.assertEqual(created_agy[0]["project_id"], "proj-alpha-uuid")

        # Verify idempotency: running sync_project again creates ZERO duplicates!
        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(self.engine.codex, "ensure_project", return_value={"ok": True, "project_id": "cx-proj-alpha"}),
            mock.patch.object(self.engine.codex, "create_thread_with_context", side_effect=fake_create_cx),
            mock.patch.object(self.engine.agy, "create_conversation", side_effect=fake_create_ag),
            mock.patch.object(self.engine.codex, "set_thread_name", side_effect=lambda t, n: (renamed_codex.append((t, n)), {"ok": True})[1]),
            mock.patch.object(self.engine.codex, "assign_thread_section", return_value={"ok": True, "unchanged": True}),
            mock.patch.object(self.engine.agy, "update_conversation_title", side_effect=lambda c, n: (renamed_agy.append((c, n)), True)[1]),
        ):
            res2 = self.engine.sync_project(str(self.proj_a))
        self.assertEqual(res2["summary"]["to_codex"], 0)
        self.assertEqual(res2["summary"]["to_antigravity"], 0)
        self.assertEqual(res2["summary"]["refreshed"], 2)

        # 5. DYNAMIC DUAL-ICON UPGRADE: User now edits the Codex-origin session inside Antigravity!
        mirrored_agy_cid = created_agy[0]["cid"]
        sid_codex_origin = res["synced_to_antigravity"][0]["shared_id"]
        sess_before = self.engine.store.get_shared_session(sid_codex_origin)
        self.assertEqual(sess_before["origin_badge"], ORIGIN_ICON_CODEX)
        self.assertEqual(sess_before["contributing_apps"], [APP_CODEX])

        tpath_new = _write_agy_transcript(
            self.cfg.agy_home,
            mirrored_agy_cid,
            [("帮我把主图配色改成浅色论文风", "已改成高对比度浅色学术配色。")],
        )
        renamed_codex.clear()
        renamed_agy.clear()
        section_moves.clear()
        # Enable opt-in global Codex sections for the dual-edit test to verify both paths work
        from codex_agy_bridge.config import RemoteSyncConfig
        self.cfg.save_remote_config(RemoteSyncConfig(codex_sections_enabled=True))
        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(self.engine.codex, "set_thread_name", side_effect=lambda t, n: (renamed_codex.append((t, n)), {"ok": True})[1]),
            mock.patch.object(self.engine.codex, "assign_thread_section", side_effect=lambda t, b: (section_moves.append((t, b)), {"ok": True, "moved": True})[1]),
            mock.patch.object(self.engine.agy, "update_conversation_title", side_effect=lambda c, n: (renamed_agy.append((c, n)), True)[1]),
        ):
            process_agy_hook(
                {"hookEventName": "Stop", "conversationId": mirrored_agy_cid, "transcriptPath": str(tpath_new)},
                config=self.cfg,
                engine=self.engine,
            )

        # BOTH apps' titles MUST now automatically upgrade to `⇄` AND opt-in Codex section moves to `both`!
        sess_after = self.engine.store.get_shared_session(sid_codex_origin)
        self.assertEqual(sess_after["origin_badge"], ORIGIN_ICON_BOTH)
        self.assertEqual(sess_after["contributing_apps"], [APP_CODEX, APP_ANTIGRAVITY])
        self.assertEqual(sess_after["badged_title"], "⇄ 设计主图 Fig.1")
        self.assertIn(("cx-alpha-1", "⇄ 设计主图 Fig.1"), renamed_codex)
        self.assertIn((mirrored_agy_cid, "⇄ 设计主图 Fig.1"), renamed_agy)
        self.assertIn(("cx-alpha-1", "both"), section_moves)

    def test_clear_bridge_sections_restores_threads_to_projects_and_preserves_pinned(self) -> None:
        self.cfg.codex_home.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.cfg.codex_home / "state_5.sqlite"))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, thread_section_id TEXT, is_pinned INTEGER DEFAULT 0)"
        )
        conn.executemany(
            "INSERT INTO threads VALUES (?, ?, ?)",
            [
                ("cx-in-bridge-1", "sec-cx", 0),
                ("cx-in-bridge-2", "sec-ag", 0),
                ("cx-in-pinned", "sec-pinned", 1),
            ],
        )
        conn.commit()
        conn.close()

        rpc_log: list[tuple[str, dict]] = []

        def fake_rpc(calls, timeout_sec=15.0):
            rpc_log.extend(calls)
            return [{"id": i + 2, "result": {}} for i in range(len(calls))], None

        with (
            mock.patch.object(
                self.engine.codex,
                "list_sections",
                return_value=[
                    {"id": "sec-pinned", "name": "Pinned"},
                    {"id": "sec-cx", "name": "❖ Codex"},
                    {"id": "sec-ag", "name": "✦ Antigravity"},
                ],
            ),
            mock.patch.object(self.engine.codex, "is_thread_writer_locked", return_value=False),
            mock.patch.object(self.engine.codex, "_run_rpc_session", side_effect=fake_rpc),
        ):
            out = self.engine.codex.clear_bridge_sections()

        self.assertTrue(out["ok"])
        self.assertEqual(out["unassigned"], 2)
        self.assertEqual(out["deleted_sections"], 2)
        self.assertIn(("thread/section/move", {"threadId": "cx-in-bridge-1", "sectionId": None}), rpc_log)
        self.assertIn(("thread/section/move", {"threadId": "cx-in-bridge-2", "sectionId": None}), rpc_log)
        self.assertNotIn(("thread/section/move", {"threadId": "cx-in-pinned", "sectionId": None}), rpc_log)
        self.assertIn(("threadSection/delete", {"sectionId": "sec-cx"}), rpc_log)
        self.assertIn(("threadSection/delete", {"sectionId": "sec-ag"}), rpc_log)
        self.assertNotIn(("threadSection/delete", {"sectionId": "sec-pinned"}), rpc_log)

    def test_assign_threads_project_batch_uses_thread_metadata_update(self) -> None:
        rpc_log: list[tuple[str, dict]] = []

        def fake_rpc(calls, timeout_sec=15.0):
            rpc_log.extend(calls)
            return [{"id": i + 2, "result": {}} for i in range(len(calls))], None

        with (
            mock.patch.object(
                self.engine.codex,
                "is_thread_writer_locked",
                side_effect=lambda tid: tid == "cx-locked",
            ),
            mock.patch.object(self.engine.codex, "_run_rpc_session", side_effect=fake_rpc),
        ):
            res = self.engine.codex.assign_threads_project_batch(
                [("cx-1", "proj-a"), ("cx-2", "proj-b"), ("cx-locked", "proj-a")]
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["assigned_count"], 2)
        self.assertEqual(res["skipped_locked"], ["cx-locked"])
        self.assertEqual(
            rpc_log,
            [
                ("thread/metadata/update", {"threadId": "cx-1", "projectId": "proj-a"}),
                ("thread/metadata/update", {"threadId": "cx-2", "projectId": "proj-b"}),
            ],
        )

    def test_set_thread_name_preserves_authentic_historical_timestamps(self) -> None:
        tid = "cx-hist-preserve-1"
        self.cfg.codex_home.mkdir(parents=True, exist_ok=True)
        hdb = self.cfg.codex_home / "thread_history_1.sqlite"
        conn = sqlite3.connect(str(hdb))
        conn.execute(
            "CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, created_at_ms INTEGER)"
        )
        t_start = 1788100000000
        t_end = 1788200000000
        conn.executemany(
            "INSERT INTO thread_items VALUES (?, ?, ?, ?)",
            [
                (tid, "turn-1", "item-1", t_start),
                (tid, "turn-1", "item-2", t_end),
                (tid, "bridge-sync-1", "bridge-sync-m1", 1798370000000),  # mirrored item ignored!
            ],
        )
        conn.commit()
        conn.close()

        self.assertEqual(self.engine.codex.get_authentic_thread_timestamps(tid), (t_start, t_end))

        synced_calls: list[tuple[str, int, int]] = []
        with (
            mock.patch.object(self.engine.codex, "is_thread_writer_locked", return_value=False),
            mock.patch.object(self.engine.codex, "_run_rpc_session", return_value=([{"id": 2, "result": {}}], None)),
            mock.patch.object(
                self.engine.codex,
                "sync_thread_timestamps",
                side_effect=lambda t, created_at_ms=0, updated_at_ms=0: (
                    synced_calls.append((t, created_at_ms, updated_at_ms)),
                    {"ok": True, "updated": True},
                )[1],
            ),
        ):
            out = self.engine.codex.set_thread_name(tid, "Clean Title")

        self.assertTrue(out["ok"])
        self.assertEqual(synced_calls, [(tid, t_start, t_end)])

    def test_auto_sync_toggle_daemon_api_and_sweep(self) -> None:
        import urllib.request
        from codex_agy_bridge.daemon import BridgeDaemon

        _seed_codex_state_and_rollout(
            self.cfg.codex_home,
            [("cx-auto-1", "自动同步测试线程", str(self.proj_a), "测试自动同步")],
        )
        _seed_agy_summaries(
            self.cfg.agy_home,
            [("ag-auto-1", "自动同步测试对话", str(self.proj_a), "proj-auto-uuid")],
        )
        _write_agy_transcript(self.cfg.agy_home, "ag-auto-1", [("你好", "自动同步已就绪")])

        created_cx: list[str] = []
        created_ag: list[str] = []

        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(self.engine.codex, "ensure_project", return_value={"ok": True, "project_id": "cx-p-auto"}),
            mock.patch.object(
                self.engine.codex,
                "create_thread_with_context",
                side_effect=lambda **kw: (created_cx.append(kw["title"]), {"ok": True, "thread_id": f"cx-new-{len(created_cx)}"})[1],
            ),
            mock.patch.object(
                self.engine.agy,
                "create_conversation",
                side_effect=lambda **kw: (created_ag.append(kw["title"]), {"ok": True, "conversation_id": f"ag-new-{len(created_ag)}"})[1],
            ),
            mock.patch.object(self.engine.codex, "set_thread_name", return_value={"ok": True}),
            mock.patch.object(self.engine.codex, "assign_thread_section", return_value={"ok": True, "moved": True}),
            mock.patch.object(self.engine.agy, "update_conversation_title", return_value=True),
        ):
            # 1. Configure Auto-Sync ON & run sweep
            st = self.engine.configure_auto_sync(enabled=True, interval_sec=12.0)
            self.assertTrue(st["enabled"])
            self.assertEqual(st["interval_sec"], 12.0)

            pass_res = self.engine.run_auto_sync_pass()
            self.assertTrue(pass_res["ok"])
            self.assertEqual(pass_res["summary"]["to_codex"], 1)
            self.assertEqual(pass_res["summary"]["to_antigravity"], 1)
            self.assertEqual(created_cx[0], "✦ 自动同步测试对话")
            self.assertEqual(created_ag[0], "❖ 自动同步测试线程")
            # Merged shared project persisted!
            self.assertGreaterEqual(len(self.engine.store.list_saved_shared_projects()), 1)

            # 2. Second sweep is strictly idempotent (0 new duplicates)
            pass_res2 = self.engine.run_auto_sync_pass()
            self.assertEqual(pass_res2["summary"]["to_codex"], 0)
            self.assertEqual(pass_res2["summary"]["to_antigravity"], 0)

            # 3. Verify daemon /api/auto_sync GET + POST toggle
            daemon = BridgeDaemon(config=self.cfg, engine=self.engine, host="127.0.0.1", port=0, enable_bg_sync=False)
            port = daemon.start_background()
            try:
                headers = {"Authorization": f"Bearer {daemon.token}", "Content-Type": "application/json"}
                req_get = urllib.request.Request(f"http://127.0.0.1:{port}/api/auto_sync", headers=headers)
                with urllib.request.urlopen(req_get, timeout=3) as resp:
                    cur = json.loads(resp.read())
                self.assertTrue(cur["enabled"])
                self.assertGreater(cur["last_run_ms"], 0)

                req_off = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/auto_sync",
                    data=json.dumps({"enabled": False}).encode("utf-8"),
                    method="POST",
                    headers=headers,
                )
                with urllib.request.urlopen(req_off, timeout=3) as resp:
                    off_res = json.loads(resp.read())
                self.assertFalse(off_res["enabled"])
            finally:
                daemon.stop()

    def test_chronological_oldest_first_sync_and_immediate_agy_hydration(self) -> None:
        """Verify sync_project creates/hydrates oldest->newest and self-heals empty AGY chats."""
        from codex_agy_bridge.agy_adapter import _iso_to_ms
        from codex_agy_bridge.security import is_bridge_mirror_push

        # Go zero-date '0001-01-01 00:00:00+00:00' MUST normalize to 0 (not negative epoch)
        self.assertEqual(_iso_to_ms("0001-01-01 00:00:00+00:00"), 0)

        # Seed 3 Codex threads with distinct historical timestamps (5d ago, 2d ago, 1h ago)
        self.cfg.codex_home.mkdir(parents=True, exist_ok=True)
        self.cfg.agy_home.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.cfg.codex_home / "state_5.sqlite"))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS threads (
                id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                created_at_ms INTEGER, updated_at_ms INTEGER,
                recency_at INTEGER NOT NULL DEFAULT 0, recency_at_ms INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'vscode', thread_source TEXT,
                originator TEXT DEFAULT 'Codex Desktop', model_provider TEXT DEFAULT 'openai',
                model TEXT DEFAULT 'gpt-6.2', cwd TEXT NOT NULL,
                title TEXT NOT NULL, name TEXT, preview TEXT DEFAULT '',
                first_user_message TEXT DEFAULT '', archived INTEGER DEFAULT 0,
                history_mode TEXT DEFAULT 'full', tokens_used INTEGER DEFAULT 0
            )
            """
        )
        t_5d = 1797930000000
        t_2d = 1798190000000
        t_1h = 1798359000000
        sessions_dir = self.cfg.codex_home / "sessions" / "2026" / "12" / "27"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        for tid, title, ts_ms in (
            ("cx-t-newest", "Newest Codex Task", t_1h),
            ("cx-t-oldest", "Oldest Codex Task", t_5d),
            ("cx-t-middle", "Middle Codex Task", t_2d),
        ):
            rpath = sessions_dir / f"rollout-{tid}.jsonl"
            iso = f"2026-12-24T10:00:00.000Z" if ts_ms == t_5d else ("2026-12-26T10:00:00.000Z" if ts_ms == t_2d else "2026-12-27T08:00:00.000Z")
            rpath.write_text(
                "\n".join([
                    json.dumps({"timestamp": iso, "ordinal": 0, "type": "session_meta", "payload": {"id": tid, "cwd": str(self.proj_a)}}),
                    json.dumps({"timestamp": iso, "ordinal": 1, "type": "response_item", "payload": {"type": "message", "id": f"m-{tid}-u", "role": "user", "content": [{"type": "input_text", "text": f"Prompt for {title}"}]}}),
                    json.dumps({"timestamp": iso, "ordinal": 2, "type": "response_item", "payload": {"type": "message", "id": f"m-{tid}-a", "role": "assistant", "content": [{"type": "output_text", "text": f"Reply for {title}"}]}}),
                ]) + "\n",
                encoding="utf-8",
            )
            sec = ts_ms // 1000
            conn.execute(
                "INSERT INTO threads(id, rollout_path, created_at, updated_at, created_at_ms, updated_at_ms, recency_at, recency_at_ms, cwd, title, name, preview) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, str(rpath), sec, sec, ts_ms, ts_ms, sec, ts_ms, str(self.proj_a), title, title, title),
            )
        conn.commit()
        conn.close()

        # Seed 3 Antigravity conversations with distinct historical timestamps (4d ago, 1d ago, 30m ago)
        aconn = sqlite3.connect(str(self.cfg.agy_home / "conversation_summaries.db"))
        aconn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_summaries (
                conversation_id TEXT PRIMARY KEY, title TEXT DEFAULT '', preview TEXT DEFAULT '',
                step_count INTEGER DEFAULT 2, last_modified_time TEXT NOT NULL,
                workspace_uris TEXT NOT NULL, status TEXT DEFAULT 'CASCADE_RUN_STATUS_IDLE',
                source TEXT DEFAULT '', project_id TEXT DEFAULT '', agent_name TEXT DEFAULT '',
                parent_conversation_id TEXT DEFAULT '', nesting_depth INTEGER DEFAULT 0,
                killed INTEGER DEFAULT 0, last_user_input_time TEXT NOT NULL
            )
            """
        )
        ws_json = json.dumps([f"file://{self.proj_a.resolve()}"])
        for cid, title, iso in (
            ("ag-t-newest", "Newest AGY Task", "2026-12-27 08:30:00+00:00"),
            ("ag-t-oldest", "Oldest AGY Task", "2026-12-23 10:00:00+00:00"),
            ("ag-t-middle", "Middle AGY Task", "2026-12-26 10:00:00+00:00"),
        ):
            aconn.execute(
                "INSERT INTO conversation_summaries(conversation_id, title, preview, step_count, last_modified_time, workspace_uris, project_id, last_user_input_time) VALUES (?,?,?,?,?,?,?,?)",
                (cid, title, title, 2, iso, ws_json, "proj-chron-uuid", iso),
            )
            _write_agy_transcript(self.cfg.agy_home, cid, [(f"Q {title}", f"A {title}")])
        aconn.commit()
        aconn.close()

        self.cfg.agentapi_bin = "/fake/agentapi"
        created_cx_order: list[str] = []
        created_ag_records: list[tuple[str, str]] = []

        def fake_cx(**kw):
            created_cx_order.append(kw["title"])
            return {"ok": True, "thread_id": f"cx-m-{len(created_cx_order)}"}

        def fake_ag(**kw):
            created_ag_records.append((kw["title"], kw.get("prompt_text", "")))
            return {"ok": True, "conversation_id": f"ag-m-{len(created_ag_records)}"}

        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(self.engine.agy, "is_conversation_running", return_value=False),
            mock.patch.object(self.engine.agy, "get_live_conversation", return_value={"state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-12-27T09:30:00Z"}}),
            mock.patch.object(self.engine.agy, "wait_until_hydrated", return_value={"ok": True, "update_time": "2026-12-27T09:30:01Z"}),
            mock.patch.object(self.engine.codex, "ensure_project", return_value={"ok": True, "project_id": "cx-p-chron"}),
            mock.patch.object(self.engine.codex, "create_thread_with_context", side_effect=fake_cx),
            mock.patch.object(self.engine.agy, "create_conversation", side_effect=fake_ag),
            mock.patch.object(self.engine.codex, "set_thread_name", return_value={"ok": True}),
            mock.patch.object(self.engine.codex, "assign_thread_section", return_value={"ok": True, "moved": True}),
            mock.patch.object(self.engine.agy, "update_conversation_title", return_value=True),
        ):
            res = self.engine.sync_project(str(self.proj_a))

        self.assertTrue(res["ok"])
        # Default agy_live_push is True: ALL 3 synced Codex chats MUST be created atomically oldest -> newest
        # with clean Turn-1 user prompts (no ugly Synced banner or raw HTML comment)!
        self.assertEqual(
            [t for t, _ in created_ag_records],
            ["❖ Oldest Codex Task", "❖ Middle Codex Task", "❖ Newest Codex Task"],
        )
        self.assertEqual(
            [p for _, p in created_ag_records],
            ["Prompt for Oldest Codex Task", "Prompt for Middle Codex Task", "Prompt for Newest Codex Task"],
        )
        self.assertTrue(all("<!--" not in p for _, p in created_ag_records))

        # AGY -> Codex creation MUST also be oldest -> newest!
        self.assertEqual(
            created_cx_order,
            ["✦ Oldest AGY Task", "✦ Middle AGY Task", "✦ Newest AGY Task"],
        )

    def test_agy_ghost_empty_rows_filtered_and_auto_sync_skips_single_app_projects(self) -> None:
        # 1. Seed 1 real AGY chat + 2 empty ghost rows in proj_a, and a Codex-only thread in proj_b
        _seed_agy_summaries(
            self.cfg.agy_home,
            [
                ("ag-real-1", "Real Active Chat", str(self.proj_a), "proj-alpha-uuid"),
                ("ag-ghost-1", "", str(self.proj_a), "proj-alpha-uuid"),
                ("ag-ghost-2", "   ", str(self.proj_a), "proj-alpha-uuid"),
                ("ag-archived-db", "Already Archived In Live LS", str(self.proj_a), "proj-alpha-uuid"),
            ],
        )
        # Empty preview on ghosts too
        aconn = sqlite3.connect(str(self.cfg.agy_home / "conversation_summaries.db"))
        aconn.execute("UPDATE conversation_summaries SET preview = '' WHERE conversation_id IN ('ag-ghost-1', 'ag-ghost-2')")
        aconn.commit()
        aconn.close()

        # Without LS creds: empty ghosts MUST be filtered out
        no_ls_list = self.engine.agy.list_conversations(limit=50)
        no_ls_ids = {c["native_id"] for c in no_ls_list}
        self.assertIn("ag-real-1", no_ls_ids)
        self.assertNotIn("ag-ghost-1", no_ls_ids)
        self.assertNotIn("ag-ghost-2", no_ls_ids)

        # With LS creds: archived/deleted DB rows not in ListConversations MUST also be filtered out
        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(
                self.engine.agy,
                "list_live_conversations",
                return_value={
                    "ag-real-1": {
                        "id": "ag-real-1",
                        "annotations": {"title": "Real Active Chat"},
                        "metadata": {"projectId": "proj-alpha-uuid"},
                        "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-12-27T12:00:00Z"},
                    }
                },
            ),
        ):
            live_list = self.engine.agy.list_conversations(limit=50)
        self.assertEqual([c["native_id"] for c in live_list], ["ag-real-1"])

        # 2. Auto-Sync default `auto_sync_only_shared_projects=True` MUST NOT dump Codex-only proj_b into AGY!
        _seed_codex_state_and_rollout(
            self.cfg.codex_home,
            [
                ("cx-shared-1", "Shared Project Thread", str(self.proj_a), "hello alpha"),
                ("cx-only-b", "Codex Only Project Thread", str(self.proj_b), "hello beta"),
            ],
        )
        created_ag_ws: list[str] = []
        with (
            mock.patch.object(type(self.engine.agy), "has_ls_credentials", new_callable=mock.PropertyMock, return_value=True),
            mock.patch.object(
                self.engine.agy,
                "list_live_conversations",
                return_value={
                    "ag-real-1": {
                        "id": "ag-real-1",
                        "annotations": {"title": "Real Active Chat"},
                        "metadata": {"projectId": "proj-alpha-uuid"},
                        "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-12-27T12:00:00Z"},
                    }
                },
            ),
            mock.patch.object(self.engine.codex, "ensure_project", return_value={"ok": True, "project_id": "cx-p-a"}),
            mock.patch.object(self.engine.codex, "create_thread_with_context", return_value={"ok": True, "thread_id": "cx-new-1"}),
            mock.patch.object(
                self.engine.agy,
                "create_conversation",
                side_effect=lambda **kw: (created_ag_ws.append(str(kw.get("workspace_path") or "")), {"ok": True, "conversation_id": f"ag-new-{len(created_ag_ws)}"})[1],
            ),
            mock.patch.object(self.engine.codex, "set_thread_name", return_value={"ok": True}),
            mock.patch.object(self.engine.agy, "update_conversation_title", return_value=True),
            mock.patch.object(self.engine.agy, "wait_until_hydrated", return_value={"ok": True}),
        ):
            self.engine.configure_auto_sync(enabled=True)
            self.engine.run_auto_sync_pass()

        # proj_a synced to AGY, Codex-only proj_b was NEVER dumped into AGY fallback project!
        self.assertEqual(len(created_ag_ws), 1)
        self.assertEqual(created_ag_ws[0], str(self.proj_a.resolve()))

    def test_cleanup_archive_and_duplicate_deletion_preserves_pinned_and_caller(self) -> None:
        now_ms = int(time.time() * 1000)
        old40 = now_ms - 40 * 86400_000
        old20 = now_ms - 20 * 86400_000
        fresh = now_ms - 3600_000

        fake_cx = [
            {"native_id": "cx-old", "title": "Old Project Task", "workspace_path": str(self.proj_a), "updated_at_ms": old40, "pinned": False, "native_active": False, "tokens_used": 100},
            {"native_id": "cx-old-pinned", "title": "Pinned Old Task", "workspace_path": str(self.proj_a), "updated_at_ms": old40, "pinned": True, "native_active": False, "tokens_used": 100},
            {"native_id": "cx-dup-keep", "title": "Duplicate Investigation", "workspace_path": str(self.proj_a), "updated_at_ms": fresh, "pinned": False, "native_active": False, "tokens_used": 500},
            {"native_id": "cx-dup-drop", "title": "✦ Duplicate Investigation", "workspace_path": str(self.proj_a), "updated_at_ms": fresh - 60_000, "pinned": False, "native_active": False, "tokens_used": 0},
        ]
        fake_ag = [
            {"native_id": "ag-old", "title": "Old AGY Chat", "workspace_path": str(self.proj_a), "project_id": "p1", "updated_at_ms": old20, "pinned": False, "starred": False, "native_active": False, "step_count": 4},
            {"native_id": "ag-caller", "title": "Current Active Chat", "workspace_path": str(self.proj_a), "project_id": "p1", "updated_at_ms": old20, "pinned": False, "starred": False, "native_active": False, "step_count": 10},
            {"native_id": "ag-dup-keep", "title": "Duplicate AGY Thread", "workspace_path": str(self.proj_a), "project_id": "p1", "updated_at_ms": fresh, "pinned": False, "starred": False, "native_active": False, "step_count": 12},
            {"native_id": "ag-dup-drop", "title": "❖ Duplicate AGY Thread", "workspace_path": str(self.proj_a), "project_id": "p1", "updated_at_ms": fresh - 60_000, "pinned": False, "starred": False, "native_active": False, "step_count": 2},
        ]

        archived_cx_batches: list[list[str]] = []
        archived_ag: list[str] = []
        deleted_cx: list[str] = []
        deleted_ag: list[str] = []

        with (
            mock.patch.dict("os.environ", {"ANTIGRAVITY_CONVERSATION_ID": "ag-caller"}),
            mock.patch.object(self.engine.codex, "list_threads", return_value=fake_cx),
            mock.patch.object(self.engine.agy, "list_conversations", return_value=fake_ag),
            mock.patch.object(
                self.engine.codex,
                "archive_threads_batch",
                side_effect=lambda ids: (archived_cx_batches.append(list(ids)), {"ok": True, "archived_ids": list(ids), "archived_count": len(ids), "errors": []})[1],
            ),
            mock.patch.object(
                self.engine.agy,
                "archive_conversation",
                side_effect=lambda cid, archived=True: (archived_ag.append(cid), {"ok": True})[1],
            ),
            mock.patch.object(
                self.engine.codex,
                "delete_thread",
                side_effect=lambda tid: (deleted_cx.append(tid), {"ok": True})[1],
            ),
            mock.patch.object(
                self.engine.agy,
                "delete_conversation",
                side_effect=lambda cid: (deleted_ag.append(cid), {"ok": True})[1],
            ),
        ):
            preview = self.engine.cleanup_sessions(codex_archive_days=30, agy_archive_days=14, remove_duplicates=True, dry_run=True)
            self.assertTrue(preview["ok"])
            self.assertEqual(preview["summary"]["codex_to_archive"], 1)
            self.assertEqual(preview["summary"]["agy_to_archive"], 1)
            self.assertEqual(preview["summary"]["codex_duplicates_to_delete"], 1)
            self.assertEqual(preview["summary"]["agy_duplicates_to_delete"], 1)
            self.assertEqual(archived_cx_batches, [])

            applied = self.engine.cleanup_sessions(codex_archive_days=30, agy_archive_days=14, remove_duplicates=True, dry_run=False)
            self.assertTrue(applied["ok"])
            self.assertEqual(archived_cx_batches, [["cx-old"]])
            self.assertEqual(archived_ag, ["ag-old"])
            self.assertEqual(deleted_cx, ["cx-dup-drop"])
            self.assertEqual(deleted_ag, ["ag-dup-drop"])


if __name__ == "__main__":
    unittest.main()
