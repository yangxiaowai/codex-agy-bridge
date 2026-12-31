"""Zero-dependency stdio JSON-RPC 2.0 MCP Server + Antigravity MCP App host.

Exposes:
- MCP App UI resource `ui://codex-agy-bridge/console.html` (`text/html;profile=mcp-app`)
  mounted in Antigravity's `aux_pane` (side panel) AND `global` (left sidebar)!
- Shared tools for both Codex and Antigravity models + app-only UI tools.
- Transparently proxies through the running BridgeDaemon Sidecar (so Antigravity
  ConversationService / agentapi and live SSE broadcasts stay in sync), falling
  back directly to SyncEngine when the daemon is offline.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import APP_NAME, __version__
from .config import BridgeConfig
from .daemon import DaemonClient, _find_ui_html
from .security import format_origin_header, short_id
from .sync_engine import SyncEngine

APP_RESOURCE_URI = "ui://codex-agy-bridge/console.html"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")


def _tool_specs() -> List[Dict[str, Any]]:
    return [
        {
            "name": "bridge_open_console",
            "title": "Session Bridge",
            "description": "Open the unified Codex <-> Antigravity Session Bridge console showing all paired and standalone conversations, live SSH-style lock status, origin-badged merged timelines, and one-click handoff controls.",
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_path": {
                        "type": "string",
                        "description": "Optional workspace path filter.",
                    },
                    "shared_id": {
                        "type": "string",
                        "description": "Optional shared session ID to focus immediately.",
                    },
                },
            },
            "_meta": {
                "ui": {"resourceUri": APP_RESOURCE_URI},
                "com.google.antigravity/ui": {
                    "entrypoints": [
                        {
                            "type": "aux_pane",
                            "title": "Session Bridge",
                            "hideFloatingComposer": True,
                        },
                        {
                            "type": "global",
                            "title": "Session Bridge",
                        },
                    ]
                },
            },
        },
        {
            "name": "bridge_list_sessions",
            "title": "List Unified Sessions",
            "description": "List paired Codex <-> Antigravity shared sessions (with lock and sync status) alongside standalone Codex threads and Antigravity conversations.",
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_path": {"type": "string"},
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "default": 40},
                },
            },
        },
        {
            "name": "bridge_read_timeline",
            "title": "Read Shared or Native Timeline",
            "description": "Read chronological messages with software/thread origin badges and Task Continuity brief from a shared session or a standalone Codex/Antigravity/custom harness conversation. Supports seq pagination.",
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "shared_id": {"type": "string"},
                    "app_kind": {
                        "type": "string",
                        "description": "Harness slug: 'codex', 'antigravity', or any registered custom harness.",
                    },
                    "native_id": {"type": "string"},
                    "after_seq": {"type": "integer", "default": 0},
                    "before_seq": {"type": "integer"},
                    "limit": {"type": "integer", "default": 60},
                },
            },
        },
        {
            "name": "bridge_bind_sessions",
            "title": "Bind Codex, Antigravity & Custom Harness Sessions",
            "description": "Pair a Codex thread, Antigravity conversation, and/or custom harness session into a federated SharedSession with automatic bidirectional delta sync and exclusive write locking.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "codex_thread_id": {"type": "string"},
                    "agy_conversation_id": {"type": "string"},
                    "shared_id": {"type": "string"},
                    "title": {"type": "string"},
                    "workspace_path": {"type": "string"},
                    "app_kind": {"type": "string", "description": "Optional registered custom harness slug."},
                    "native_id": {"type": "string", "description": "Optional custom harness session ID."},
                    "extra_bindings": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Optional map of {harness_kind: native_session_id} for 3+ harness federation.",
                    },
                },
            },
        },
        {
            "name": "bridge_unbind_session",
            "title": "Unbind Native Session",
            "description": "Detach a Codex thread, Antigravity conversation, or custom harness session from its shared session.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "app_kind": {"type": "string"},
                    "native_id": {"type": "string"},
                },
                "required": ["app_kind", "native_id"],
            },
        },
        {
            "name": "bridge_handoff",
            "title": "Handoff / Switch Software with Task Continuity",
            "description": "Seamlessly switch a conversation to Codex, Antigravity, or a registered custom harness: binds if needed, transfers the Task Continuity Capsule (goals, interrupted partial turns, dirty git files, checklist), respects active peer locks, and optionally auto-dispatches a resume prompt.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target_app": {
                        "type": "string",
                        "description": "Target harness slug: 'codex', 'antigravity', or a registered custom harness.",
                    },
                    "shared_id": {"type": "string"},
                    "source_app": {"type": "string"},
                    "source_native_id": {"type": "string"},
                    "prompt": {"type": "string"},
                    "workspace_path": {"type": "string"},
                    "force_steal": {"type": "boolean", "default": False},
                    "auto_resume": {
                        "type": "boolean",
                        "default": False,
                        "description": "Automatically synthesize and send a task-continuity resume prompt when prompt is empty.",
                    },
                },
                "required": ["target_app"],
            },
        },
        {
            "name": "bridge_lock_control",
            "title": "Inspect or Manage Session Lock",
            "description": "Inspect, acquire, release, or force-steal the SSH-style exclusive write lease for a shared session.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["inspect", "acquire", "release", "steal"]},
                    "shared_id": {"type": "string"},
                    "app_kind": {"type": "string"},
                    "native_id": {"type": "string"},
                },
                "required": ["action", "shared_id"],
            },
        },
        {
            "name": "bridge_queue_message",
            "title": "Queue or Manage Deferred Messages",
            "description": "Enqueue, list, drain (dispatch now if unlocked), or cancel queued follow-up messages for a shared session.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["enqueue", "drain", "cancel", "list"],
                        "default": "enqueue",
                    },
                    "shared_id": {"type": "string"},
                    "target_app": {"type": "string"},
                    "message_text": {"type": "string"},
                    "queue_id": {"type": "integer"},
                },
            },
        },
        {
            "name": "bridge_list_projects",
            "title": "List Merged Shared Projects",
            "description": "List merged projects across Codex and Antigravity. Projects sharing the same folder, Git repo, or project name are merged automatically: identical names display one shared name; same folder with different app names shows both.",
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 50},
                },
            },
        },
        {
            "name": "bridge_sync_project",
            "title": "Share & Sync Project Conversations",
            "description": "Share and synchronize conversations under a merged project across Codex and Antigravity in one pass (creating Codex projects via project/create and zero-token Antigravity conversations in the matching projectId).",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_path": {
                        "type": "string",
                        "description": "Local workspace/project folder path (or omit if passing project_key).",
                    },
                    "project_key": {
                        "type": "string",
                        "description": "Merged project key or project name from bridge_list_projects.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["both", "to_codex", "to_antigravity"],
                        "default": "both",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "description": "Maximum most-recent conversations per app to synchronize.",
                    },
                    "push_agy": {
                        "type": "boolean",
                        "default": True,
                        "description": "Immediately hydrate newly synced Antigravity chats via zero-token Sidecar live push (default true).",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "default": False,
                        "description": "Preview planned syncs without creating or modifying conversations.",
                    },
                    "project_id": {
                        "type": "string",
                        "description": "Optional explicit Antigravity projectId override.",
                    },
                },
            },
        },
        {
            "name": "bridge_auto_sync",
            "title": "Toggle Auto-Sync",
            "description": "Inspect or toggle hands-free Auto-Sync mode. When enabled, the bridge continuously syncs shared projects and conversations between Codex and Antigravity in the background at zero LLM token cost.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean", "description": "Turn Auto-Sync on or off."},
                    "interval_sec": {"type": "number", "description": "Optional sync interval in seconds (min 5)."},
                    "agy_live_push_mode": {
                        "type": "string",
                        "enum": ["initial_only", "always", "off"],
                        "description": "Antigravity update policy: initial_only (0 blue dots on ongoing updates), always, or off.",
                    },
                    "run_now": {"type": "boolean", "default": False, "description": "Trigger an immediate pass now."},
                },
            },
        },
        {
            "name": "bridge_mirror_now",
            "title": "Mirror Into Native Chats",
            "description": "Immediately mirror unsynced peer messages directly into local native Codex threads (as native chat bubbles and model memory) and optionally live-push into local Antigravity conversations.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "shared_id": {
                        "type": "string",
                        "description": "Optional shared session ID (omitting mirrors all pending local bindings).",
                    },
                    "force_agy_push": {
                        "type": "boolean",
                        "default": False,
                        "description": "Also trigger zero-token Sidecar live push into idle Antigravity chat.",
                    },
                },
            },
        },
        {
            "name": "bridge_sync_now",
            "title": "Sync Across Devices Now",
            "description": "Trigger an immediate cross-device synchronization pass with the configured Hub (e.g. Mac mini) and/or shared folder (iCloud / Syncthing).",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "bridge_devices",
            "title": "List Connected Devices",
            "description": "Show local device identity, sync topology (standalone/hub/spoke), and peer devices.",
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "bridge_archive_session",
            "title": "Archive Session",
            "description": "Reversibly archive a shared session (across Codex & Antigravity) or a standalone conversation.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "shared_id": {"type": "string"},
                    "app_kind": {"type": "string", "enum": ["codex", "antigravity"]},
                    "native_id": {"type": "string"},
                    "archived": {"type": "boolean", "default": True},
                },
            },
        },
        {
            "name": "bridge_delete_session",
            "title": "Delete Session",
            "description": "Permanently delete a duplicate/outdated conversation or shared session (never deletes active caller chat).",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "shared_id": {"type": "string"},
                    "app_kind": {"type": "string", "enum": ["codex", "antigravity"]},
                    "native_id": {"type": "string"},
                },
            },
        },
        {
            "name": "bridge_cleanup_sessions",
            "title": "Tidy / Cleanup Outdated & Duplicate Sessions",
            "description": "Preview (dry_run=true) or execute safe batch tidying: archive outdated Codex/Antigravity sessions and remove exact duplicate copies.",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "codex_archive_days": {"type": "number", "default": 30},
                    "agy_archive_days": {"type": "number", "default": 14},
                    "remove_duplicates": {"type": "boolean", "default": True},
                    "dry_run": {"type": "boolean", "default": True},
                },
            },
        },
        {
            "name": "bridge_health",
            "title": "Bridge Runtime Health",
            "description": "Internal UI health probe.",
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {"type": "object", "properties": {}},
            "_meta": {"ui": {"visibility": ["app"]}},
        },
    ]


class BridgeMCPServer:
    """Stdio JSON-RPC 2.0 MCP Server implementation."""

    def __init__(self, config: Optional[BridgeConfig] = None, engine: Optional[SyncEngine] = None) -> None:
        self.config = config or BridgeConfig()
        self.engine = engine or SyncEngine(self.config)
        self.daemon = DaemonClient(self.config)

    # ------------------------------------------------------------------
    # Tool Execution (Daemon-First with Local SQLite Fallback)
    # ------------------------------------------------------------------

    def call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        args = args or {}

        if name == "bridge_list_projects":
            limit = int(args.get("limit") or 50)
            data = self.daemon.request("GET", f"/api/projects?limit={limit}", timeout=4.0)
            if not data:
                data = {"ok": True, "projects": self.engine.list_projects(limit=limit)}
            projs = data.get("projects") or []
            lines = [f"Detected {len(projs)} merged project(s):"]
            for p in projs[:20]:
                badge = p.get("origin_badge") or "⇄"
                if p.get("names_differ"):
                    name_str = f"Codex: {p.get('codex_name')} | AGY: {p.get('agy_name')}"
                else:
                    name_str = p.get("display_name") or p.get("name")
                lines.append(
                    f"- {badge} {name_str} (key={p.get('project_key')}): "
                    f"shared={p['shared_count']}, codex={p['codex_count']} (+{p['codex_unbound']}), "
                    f"agy={p['antigravity_count']} (+{p['antigravity_unbound']})"
                )
            return self._ok_result("\n".join(lines), data)

        if name == "bridge_sync_project":
            payload: Dict[str, Any] = {
                "workspace_path": str(args.get("workspace_path") or ""),
                "project_key": str(args.get("project_key") or ""),
                "direction": str(args.get("direction") or "both"),
                "limit": int(args.get("limit") or 20),
                "dry_run": bool(args.get("dry_run", False)),
                "project_id": str(args.get("project_id") or ""),
            }
            if "push_agy" in args and args["push_agy"] is not None:
                payload["push_agy"] = bool(args["push_agy"])
            data = self.daemon.request("POST", "/api/sync_project", body=payload, timeout=90.0)
            if not data:
                data = self.engine.sync_project(**payload)
            if not data.get("ok"):
                return self._err_result(str(data.get("error") or "Project sync failed"), data)
            if data.get("dry_run"):
                txt = (
                    f"[Dry run] {data.get('display_name') or data['workspace_path']}: "
                    f"{len(data.get('to_mirror_to_codex') or [])} AGY -> Codex ([AGY]), "
                    f"{len(data.get('to_mirror_to_antigravity') or [])} Codex -> AGY ([Codex]), "
                    f"{len(data.get('existing_shared') or [])} shared to refresh."
                )
            else:
                sm = data.get("summary") or {}
                txt = (
                    f"Synced project {data['workspace_path']}: "
                    f"{sm.get('to_codex', 0)} AGY -> Codex ([AGY]), "
                    f"{sm.get('to_antigravity', 0)} Codex -> AGY ([Codex]), "
                    f"{sm.get('refreshed', 0)} shared refreshed, {sm.get('errors', 0)} errors."
                )
            return self._ok_result(txt, data)

        if name == "bridge_auto_sync":
            has_write = any(
                k in args
                for k in ("enabled", "interval_sec", "max_projects", "max_per_project", "agy_live_push_mode", "run_now")
            )
            if has_write:
                data = self.daemon.request("POST", "/api/auto_sync", body=args, timeout=15.0)
                if not data:
                    st = self.engine.configure_auto_sync(
                        enabled=args.get("enabled") if "enabled" in args else None,
                        interval_sec=args.get("interval_sec"),
                        max_projects=args.get("max_projects"),
                        max_per_project=args.get("max_per_project"),
                        agy_live_push_mode=args.get("agy_live_push_mode"),
                    )
                    if args.get("run_now") or st.get("enabled"):
                        run_res = self.engine.run_auto_sync_pass()
                        st = self.engine.get_auto_sync_status()
                        st["last_pass"] = run_res
                    data = {"ok": True, **st}
            else:
                data = self.daemon.request("GET", "/api/auto_sync", timeout=3.0)
                if not data:
                    data = {"ok": True, **self.engine.get_auto_sync_status()}
            state_str = "ON" if data.get("enabled") else "OFF"
            return self._ok_result(
                f"Auto-Sync is {state_str} (interval={data.get('interval_sec', 20)}s).",
                data,
            )

        if name == "bridge_mirror_now":
            sid = args.get("shared_id")
            body: Dict[str, Any] = {"shared_id": sid}
            force_agy: Optional[bool] = None
            if "force_agy_push" in args and args["force_agy_push"] is not None:
                force_agy = bool(args["force_agy_push"])
                body["force_agy_push"] = force_agy
            data = self.daemon.request(
                "POST",
                "/api/mirror",
                body=body,
                timeout=60.0,
            )
            if not data:
                if sid:
                    data = self.engine.mirror_to_local_peers(str(sid), force_agy_push=force_agy)
                else:
                    data = self.engine.mirror_all_pending_local_peers(force_agy_push=force_agy)
            return self._ok_result(json.dumps(data, ensure_ascii=False), data)

        if name == "bridge_sync_now":
            data = self.daemon.request("POST", "/api/sync/now", body={}, timeout=10.0)
            if not data:
                data = self.engine.remote.sync_once()
                data["mirror"] = self.engine.mirror_all_pending_local_peers()
            return self._ok_result(json.dumps(data, ensure_ascii=False), data)

        if name == "bridge_devices":
            data = self.daemon.request("GET", "/api/devices", timeout=2.0)
            if not data:
                data = {"ok": True, **self.engine.remote.status()}
            devs = data.get("peer_devices") or []
            lines = [f"Sync mode: {data.get('mode', 'standalone')} ({len(devs)} device(s)):"]
            for d in devs:
                tag = "LOCAL" if d.get("is_local") else ("ONLINE" if d.get("online") else "OFFLINE")
                lines.append(f"- [{tag}] {d.get('device_name')} ({d.get('role')}, id={short_id(d.get('device_id', ''))})")
            return self._ok_result("\n".join(lines), data)

        if name == "bridge_health":
            d_health = self.daemon.request("GET", "/api/health", timeout=1.5)
            payload = d_health or {
                "ok": True,
                "app": APP_NAME,
                "version": __version__,
                "daemon_online": False,
                "has_agy_ls": self.engine.agy.has_ls_credentials,
                "has_codex_bin": bool(self.config.codex_bin),
                "has_agentapi_bin": bool(self.config.agentapi_bin),
                "bridge_home": str(self.config.bridge_home),
                "harnesses": self.engine.harnesses.list_specs(),
                "app_icons": self.config.get_local_app_icon_data_urls(),
            }
            if d_health:
                payload["daemon_online"] = True
                if "app_icons" not in payload:
                    payload["app_icons"] = self.config.get_local_app_icon_data_urls()
            return self._ok_result(json.dumps(payload, ensure_ascii=False), payload)

        if name in ("bridge_open_console", "bridge_list_sessions"):
            ws = args.get("workspace_path")
            q = args.get("query", "")
            limit = int(args.get("limit") or 40)
            qs = urllib.parse.urlencode(
                {k: v for k, v in (("workspace", ws), ("q", q), ("limit", limit)) if v}
            )
            data = self.daemon.request("GET", f"/api/sessions?{qs}")
            if not data or not data.get("ok"):
                data = {"ok": True, **self.engine.list_unified_sessions(workspace_path=ws, query=q, limit=limit)}
            if name == "bridge_open_console" and args.get("shared_id"):
                data["focus_shared_id"] = args["shared_id"]
            # Trim large payloads for safe trajectory storage (<1 MiB)
            summary = data.get("summary") or {}
            text_lines = [
                f"Session Bridge ({summary.get('shared_count', 0)} shared, "
                f"{summary.get('codex_count', 0)} Codex, {summary.get('antigravity_count', 0)} Antigravity, "
                f"{summary.get('locked_count', 0)} locked):"
            ]
            for s in (data.get("shared_sessions") or [])[:15]:
                lock_flag = "LOCKED" if (s.get("lock") or {}).get("locked") else "IDLE"
                peers = ", ".join(f"{b['app_kind']}#{short_id(b['native_id'])}" for b in s.get("bindings", []))
                text_lines.append(f"- [{lock_flag}] {s['title']} (shared_id={s['shared_id']}) -> {peers}")
            return self._ok_result("\n".join(text_lines), data)

        if name == "bridge_read_timeline":
            r_sid = args.get("shared_id")
            r_app = args.get("app_kind")
            r_nid = args.get("native_id")
            if not r_sid and not (r_app and r_nid):
                c_sid, c_app, c_nid = self.engine.resolve_caller_session()
                r_sid = r_sid or c_sid
                r_app = r_app or c_app
                r_nid = r_nid or c_nid
            params: Dict[str, Any] = {
                "shared_id": r_sid,
                "app_kind": r_app,
                "native_id": r_nid,
                "after_seq": int(args.get("after_seq") or 0),
                "before_seq": args.get("before_seq"),
                "limit": int(args.get("limit") or 60),
            }
            qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            data = self.daemon.request("GET", f"/api/timeline?{qs}")
            if not data:
                data = self.engine.read_timeline(**params)
            if not data.get("ok"):
                return self._err_result(str(data.get("error") or "Timeline read failed"))
            events = data.get("events") or []
            cont = data.get("continuity") or {}
            lines = [f"Timeline ({data.get('mode')}, {len(events)} events):"]
            if cont.get("has_context"):
                lines.append(
                    f"[Continuity: {cont.get('turn_outcome')} | last={cont.get('last_harness_label')} | "
                    f"pending_items={len(cont.get('pending_tasks') or [])} | "
                    f"dirty_git={(cont.get('git_state') or {}).get('dirty_count', 0)}]"
                )
            for ev in events[-30:]:
                hdr = format_origin_header(ev)
                body = str(ev.get("content_md") or "").strip().replace("\n", " ")
                if len(body) > 300:
                    body = body[:300] + "..."
                lines.append(f"#{ev.get('seq')} [{ev.get('role')}] {hdr}: {body}")
            return self._ok_result("\n".join(lines), data)

        if name == "bridge_bind_sessions":
            data = self.daemon.request("POST", "/api/bind", body=args)
            if not data:
                try:
                    sess = self.engine.bind_sessions(
                        codex_thread_id=args.get("codex_thread_id"),
                        agy_conversation_id=args.get("agy_conversation_id"),
                        shared_id=args.get("shared_id"),
                        title=args.get("title", ""),
                        workspace_path=args.get("workspace_path", ""),
                        extra_bindings=args.get("extra_bindings"),
                        app_kind=args.get("app_kind"),
                        native_id=args.get("native_id"),
                    )
                    data = {"ok": True, "session": sess}
                except Exception as exc:
                    return self._err_result(str(exc))
            if not data.get("ok"):
                return self._err_result(str(data.get("error") or "Bind failed"))
            sess = data["session"]
            return self._ok_result(
                f"Bound shared session {sess['shared_id']} ({sess['title']}). Harvested {sess.get('harvested_events', 0)} events.",
                data,
            )

        if name == "bridge_unbind_session":
            data = self.daemon.request("POST", "/api/unbind", body=args)
            if not data:
                ok = self.engine.store.unbind_native_session(
                    str(args["app_kind"]), str(args["native_id"])
                )
                data = {"ok": ok}
            return self._ok_result(f"Unbind result: {data.get('ok')}", data)

        if name == "bridge_archive_session":
            data = self.daemon.request("POST", "/api/session/archive", body=args, timeout=15.0)
            if not data:
                data = self.engine.archive_session(
                    shared_id=args.get("shared_id"),
                    app_kind=args.get("app_kind"),
                    native_id=args.get("native_id"),
                    archived=bool(args.get("archived", True)),
                )
            if not data.get("ok"):
                return self._err_result(str(data.get("error") or "Archive failed"), data)
            return self._ok_result("Archived session.", data)

        if name == "bridge_delete_session":
            data = self.daemon.request("POST", "/api/session/delete", body=args, timeout=15.0)
            if not data:
                data = self.engine.delete_session(
                    shared_id=args.get("shared_id"),
                    app_kind=args.get("app_kind"),
                    native_id=args.get("native_id"),
                )
            if not data.get("ok"):
                return self._err_result(str(data.get("error") or "Delete failed"), data)
            return self._ok_result("Deleted session.", data)

        if name == "bridge_cleanup_sessions":
            data = self.daemon.request("POST", "/api/cleanup", body=args, timeout=60.0)
            if not data:
                data = self.engine.cleanup_sessions(
                    codex_archive_days=float(args.get("codex_archive_days", 30.0)),
                    agy_archive_days=float(args.get("agy_archive_days", 14.0)),
                    remove_duplicates=bool(args.get("remove_duplicates", True)),
                    dry_run=bool(args.get("dry_run", True)),
                )
            sm = data.get("summary") or {}
            if data.get("dry_run"):
                txt = (
                    f"[Dry run] Archive: Codex={sm.get('codex_to_archive', 0)}, AGY={sm.get('agy_to_archive', 0)}; "
                    f"Delete exact duplicates: Codex={sm.get('codex_duplicates_to_delete', 0)}, AGY={sm.get('agy_duplicates_to_delete', 0)}."
                )
            else:
                txt = (
                    f"Cleanup done: archived Codex={sm.get('codex_archived', 0)}, AGY={sm.get('agy_archived', 0)}, "
                    f"shared={sm.get('shared_archived', 0)}; deleted duplicates Codex={sm.get('codex_duplicates_deleted', 0)}, "
                    f"AGY={sm.get('agy_duplicates_deleted', 0)}."
                )
            return self._ok_result(txt, data)

        if name == "bridge_handoff":
            ho_args = dict(args)
            if not ho_args.get("shared_id") and not (ho_args.get("source_app") and ho_args.get("source_native_id")):
                c_sid, c_app, c_nid = self.engine.resolve_caller_session()
                if c_sid:
                    ho_args["shared_id"] = c_sid
                elif c_app and c_nid:
                    ho_args["source_app"] = c_app
                    ho_args["source_native_id"] = c_nid
            data = self.daemon.request("POST", "/api/handoff", body=ho_args, timeout=25.0)
            if not data:
                data = self.engine.handoff(
                    target_app=str(ho_args["target_app"]),
                    shared_id=ho_args.get("shared_id"),
                    source_app=ho_args.get("source_app"),
                    source_native_id=ho_args.get("source_native_id"),
                    prompt=str(ho_args.get("prompt", "")),
                    workspace_path=str(ho_args.get("workspace_path", "")),
                    force_steal=bool(ho_args.get("force_steal", False)),
                    auto_resume=bool(ho_args.get("auto_resume", False)),
                )
            if not data.get("ok"):
                return self._err_result(str(data.get("error") or "Handoff failed"), data)
            msg = data.get("hint") or data.get("message") or f"Handoff status: {data.get('status')}"
            return self._ok_result(msg, data)

        if name == "bridge_lock_control":
            action = str(args.get("action") or "inspect")
            sid = str(args["shared_id"])
            if action == "inspect":
                data = self.daemon.request(
                    "GET", f"/api/lock/inspect?shared_id={urllib.parse.quote(sid)}"
                ) or {"ok": True, **self.engine.locks.inspect_lock(sid)}
            elif action in ("acquire", "steal"):
                payload = {
                    "shared_id": sid,
                    "holder_app": str(args.get("app_kind") or "antigravity"),
                    "holder_native_id": str(args.get("native_id") or "manual"),
                    "force_steal": action == "steal",
                }
                data = self.daemon.request("POST", "/api/lock/acquire", body=payload)
                if not data:
                    res = self.engine.locks.acquire(**payload)
                    data = {"ok": res.acquired, **res.to_dict()}
            elif action == "release":
                payload = {
                    "shared_id": sid,
                    "holder_app": args.get("app_kind"),
                    "holder_native_id": args.get("native_id"),
                    "force": True,
                }
                data = self.daemon.request("POST", "/api/lock/release", body=payload)
                if not data:
                    released = self.engine.locks.release(**payload)
                    data = {"ok": True, "released": released}
            else:
                return self._err_result(f"Unsupported lock action: {action}")
            return self._ok_result(json.dumps(data, ensure_ascii=False), data)

        if name == "bridge_queue_message":
            q_action = str(args.get("action") or "enqueue").strip().lower()
            q_sid = str(args.get("shared_id") or "").strip()
            if not q_sid and q_action in ("enqueue", "list", "drain"):
                c_sid, _, _ = self.engine.resolve_caller_session()
                q_sid = c_sid or ""

            if q_action == "cancel":
                qid = int(args["queue_id"])
                data = self.daemon.request("POST", "/api/queue/cancel", body={"queue_id": qid})
                if not data:
                    cancelled = self.engine.store.cancel_queued_message(qid)
                    if not cancelled:
                        return self._err_result(f"Queue item #{qid} not found")
                    data = {"ok": True, "queue_item": cancelled}
                if not data.get("ok"):
                    return self._err_result(str(data.get("error") or "Cancel failed"), data)
                return self._ok_result(f"Cancelled queued message #{qid}.", data)

            if q_action == "drain":
                data = self.daemon.request("POST", "/api/queue/drain", body={"shared_id": q_sid or None}, timeout=20.0)
                if not data:
                    data = self.engine.drain_pending_queue(shared_id=q_sid or None)
                return self._ok_result(
                    f"Drained queue: dispatched {data.get('dispatched_count', 0)} item(s).",
                    data,
                )

            if q_action == "list":
                if not q_sid:
                    return self._err_result("shared_id required to list queued messages")
                items = self.engine.store.list_queue(q_sid, status="pending")
                data = {"ok": True, "shared_id": q_sid, "queue": items}
                return self._ok_result(f"{len(items)} pending queued message(s) on {q_sid}.", data)

            if not q_sid or not args.get("target_app") or not args.get("message_text"):
                return self._err_result("shared_id, target_app, and message_text are required for action='enqueue'")
            enq_body = {
                "shared_id": q_sid,
                "target_app": str(args["target_app"]),
                "message_text": str(args["message_text"]),
            }
            data = self.daemon.request("POST", "/api/queue", body=enq_body)
            if not data:
                item = self.engine.store.enqueue_message(**enq_body)
                data = {"ok": True, "queue_item": item}
            return self._ok_result(
                f"Queued message #{data['queue_item']['id']} for {enq_body['target_app']} on shared session {q_sid}.",
                data,
            )

        return self._err_result(f"Unknown tool: {name}")

    @staticmethod
    def _ok_result(text: str, structured: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
        }

    @staticmethod
    def _err_result(message: str, structured: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "isError": True,
            "content": [{"type": "text", "text": message}],
        }
        if structured is not None:
            out["structuredContent"] = structured
        return out

    # ------------------------------------------------------------------
    # JSON-RPC 2.0 Dispatcher
    # ------------------------------------------------------------------

    def handle_request(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id
        if req_id is None:
            return None

        try:
            if method == "initialize":
                client_proto = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSIONS[0])
                proto = client_proto if client_proto in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {
                            "name": APP_NAME,
                            "version": __version__,
                        },
                    },
                }

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tool_specs()}}

            if method == "tools/call":
                tname = str(params.get("name") or "")
                targs = params.get("arguments") or {}
                res = self.call_tool(tname, targs)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}

            if method == "resources/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "resources": [
                            {
                                "uri": APP_RESOURCE_URI,
                                "name": "Session Bridge Console",
                                "description": "Interactive Codex <-> Antigravity session sharing & lock console",
                                "mimeType": "text/html;profile=mcp-app",
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }

            if method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri != APP_RESOURCE_URI:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                    }
                ui_file = _find_ui_html()
                if not ui_file:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": "ui/app.html missing; run build or reinstall"},
                    }
                html_text = ui_file.read_text(encoding="utf-8")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": APP_RESOURCE_URI,
                                "mimeType": "text/html;profile=mcp-app",
                                "text": html_text,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def serve_stdio(self) -> None:
        """Read newline-delimited JSON-RPC frames from stdin and write responses to stdout."""
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            resp = self.handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


def main() -> None:
    server = BridgeMCPServer()
    server.serve_stdio()


if __name__ == "__main__":
    main()
