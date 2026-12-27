"""Core multi-device federated synchronization, binding, locking, and cross-app handoff orchestrator."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from . import APP_ANTIGRAVITY, APP_CODEX, VALID_APPS
from .agy_adapter import AgyAdapter
from .codex_adapter import CodexAdapter
from .config import BridgeConfig, detect_git_context, normalize_workspace_path
from .locks import LeaseLockManager, LockResult
from .remote_sync import RemoteSyncCoordinator
from .security import (
    build_agy_mirror_push_trigger,
    build_agy_user_markdown,
    build_codex_status_message,
    build_model_delta_payload,
    format_badged_session_title,
    origin_icon_for_apps,
    short_id,
    strip_origin_title_prefix,
)
from .store import BridgeStore


class SyncEngine:
    """Coordinates Codex and Antigravity sessions locally and across multiple machines."""

    def __init__(
        self,
        config: Optional[BridgeConfig] = None,
        store: Optional[BridgeStore] = None,
        codex: Optional[CodexAdapter] = None,
        agy: Optional[AgyAdapter] = None,
        locks: Optional[LeaseLockManager] = None,
        remote: Optional[RemoteSyncCoordinator] = None,
    ) -> None:
        self.config = config or BridgeConfig()
        self.store = store or BridgeStore(self.config)
        self.codex = codex or CodexAdapter(self.config)
        self.agy = agy or AgyAdapter(self.config)
        self.remote = remote or RemoteSyncCoordinator(self.config, self.store)
        self.locks = locks or LeaseLockManager(
            self.config,
            self.store,
            native_active_probe=self._probe_native_active,
            remote=self.remote,
        )

    def _probe_native_active(self, app_kind: str, native_id: str) -> Optional[bool]:
        if app_kind == APP_CODEX:
            return self.codex.is_thread_writer_locked(native_id)
        if app_kind == APP_ANTIGRAVITY:
            return self.agy.is_conversation_running(native_id)
        return None

    def _trigger_remote_sync(self, auto_mirror: bool = True) -> Optional[Dict[str, Any]]:
        if self.remote.is_spoke or self.remote.has_folder_sync:
            try:
                res = self.remote.sync_once()
                if auto_mirror and res:
                    pulled = int(((res.get("hub") or {}).get("pulled") or {}).get("events_inserted") or 0)
                    folder = int((res.get("folder") or {}).get("imported_events") or 0)
                    if pulled > 0 or folder > 0:
                        self.mirror_all_pending_local_peers()
                return res
            except Exception:
                return None
        return None

    # ------------------------------------------------------------------
    # Unified Discovery (Local + Replicated Remote Sessions & Devices)
    # ------------------------------------------------------------------

    def list_unified_sessions(
        self,
        workspace_path: Optional[str] = None,
        query: str = "",
        limit: int = 50,
    ) -> Dict[str, Any]:
        shared_raw = self.store.list_shared_sessions(workspace_path=workspace_path, limit=limit)
        my_did = self.store.device["device_id"]
        shared_enriched: List[Dict[str, Any]] = []

        for s in shared_raw:
            sid = s["shared_id"]
            if query:
                qlow = query.lower()
                hay = f"{s['title']} {sid} {s['workspace_path']} {s.get('repo_fingerprint', '')}".lower()
                if qlow not in hay:
                    continue
            lock_info = self.locks.inspect_lock(sid, local_only=True)
            bindings_enriched = []
            for b in s["bindings"]:
                unsynced = self.store.count_unsynced_peer_events(sid, b["app_kind"], b["native_id"])
                is_local_binding = (not b.get("device_id")) or (b["device_id"] == my_did)
                native_active = (
                    self._probe_native_active(b["app_kind"], b["native_id"]) if is_local_binding else None
                )
                bindings_enriched.append(
                    {
                        **b,
                        "is_local_device": is_local_binding,
                        "unsynced_peer_events": unsynced,
                        "sync_state": "in_sync" if unsynced == 0 else "behind",
                        "native_active": bool(native_active) if native_active is not None else False,
                    }
                )
            shared_enriched.append(
                {
                    **s,
                    "bindings": bindings_enriched,
                    "lock": lock_info,
                }
            )

        codex_threads = self.codex.list_threads(workspace_path=workspace_path, query=query, limit=limit)
        agy_convs = self.agy.list_conversations(workspace_path=workspace_path, query=query, limit=limit)

        bound_lookup: Dict[Tuple[str, str], str] = {}
        for s in shared_raw:
            for b in s["bindings"]:
                bound_lookup[(b["app_kind"], b["native_id"])] = s["shared_id"]

        for item in codex_threads:
            item["shared_id"] = bound_lookup.get((APP_CODEX, item["native_id"]))
            item["device_name"] = self.store.device["device_name"]
        for item in agy_convs:
            item["shared_id"] = bound_lookup.get((APP_ANTIGRAVITY, item["native_id"]))
            item["device_name"] = self.store.device["device_name"]

        devices = self.store.list_peer_devices()
        remote_cfg = self.config.load_remote_config()

        return {
            "shared_sessions": shared_enriched,
            "codex_threads": codex_threads,
            "antigravity_conversations": agy_convs,
            "devices": devices,
            "remote": {
                "mode": remote_cfg.mode,
                "hub_url": remote_cfg.hub_url if remote_cfg.mode == "spoke" else "",
                "has_folder_sync": bool(remote_cfg.sync_dir),
                "local_device": self.store.device,
            },
            "summary": {
                "shared_count": len(shared_enriched),
                "codex_count": len(codex_threads),
                "antigravity_count": len(agy_convs),
                "locked_count": sum(1 for s in shared_enriched if s["lock"].get("locked")),
                "device_count": len(devices),
            },
        }

    # ------------------------------------------------------------------
    # Binding & Harvesting
    # ------------------------------------------------------------------

    def bind_sessions(
        self,
        codex_thread_id: Optional[str] = None,
        agy_conversation_id: Optional[str] = None,
        shared_id: Optional[str] = None,
        title: str = "",
        workspace_path: str = "",
    ) -> Dict[str, Any]:
        if not codex_thread_id and not agy_conversation_id:
            raise ValueError("Provide at least one of codex_thread_id or agy_conversation_id")

        codex_meta = self.codex.get_thread_meta(codex_thread_id) if codex_thread_id else None
        agy_meta = self.agy.get_conversation_meta(agy_conversation_id) if agy_conversation_id else None

        resolved_sid = shared_id
        if not resolved_sid and codex_thread_id:
            b = self.store.find_binding(APP_CODEX, codex_thread_id)
            if b:
                resolved_sid = b["shared_id"]
        if not resolved_sid and agy_conversation_id:
            b = self.store.find_binding(APP_ANTIGRAVITY, agy_conversation_id)
            if b:
                resolved_sid = b["shared_id"]

        inferred_title = (
            title
            or (agy_meta or {}).get("title")
            or (codex_meta or {}).get("title")
            or "Shared Session"
        )
        inferred_ws = normalize_workspace_path(
            workspace_path
            or (agy_meta or {}).get("workspace_path")
            or (codex_meta or {}).get("workspace_path")
            or ""
        )

        if not resolved_sid or not self.store.get_shared_session(resolved_sid):
            created = self.store.create_shared_session(
                title=inferred_title,
                workspace_path=inferred_ws,
                shared_id=resolved_sid,
            )
            resolved_sid = created["shared_id"]

        if codex_thread_id:
            self.store.bind_native_session(
                shared_id=resolved_sid,
                app_kind=APP_CODEX,
                native_id=codex_thread_id,
                originator=(codex_meta or {}).get("originator", "Codex"),
                model=(codex_meta or {}).get("model", ""),
            )
        if agy_conversation_id:
            self.store.bind_native_session(
                shared_id=resolved_sid,
                app_kind=APP_ANTIGRAVITY,
                native_id=agy_conversation_id,
                originator=(agy_meta or {}).get("originator", "Antigravity App"),
                model=(agy_meta or {}).get("model", ""),
            )

        harvested = self.harvest_all_bindings(resolved_sid)
        self._trigger_remote_sync(auto_mirror=False)
        mirror_res = self.mirror_to_local_peers(resolved_sid)
        title_sync = self.sync_session_title_badges(resolved_sid)
        session = self.store.get_shared_session(resolved_sid)
        assert session is not None
        session["lock"] = self.locks.inspect_lock(resolved_sid)
        session["harvested_events"] = harvested
        session["mirror"] = mirror_res
        session["title_sync"] = title_sync
        return session

    def _stamp_local_event_metadata(self, shared_id: str, events: List[Dict[str, Any]]) -> None:
        if not events:
            return
        sess = self.store.get_shared_session(shared_id)
        ws = (sess or {}).get("workspace_path") or ""
        git_ctx = detect_git_context(ws) if ws else {"git_branch": "", "git_sha": ""}
        did = self.store.device["device_id"]
        dname = self.store.device["device_name"]
        for ev in events:
            ev.setdefault("origin_device_id", did)
            ev.setdefault("origin_device_name", dname)
            if git_ctx["git_branch"]:
                ev.setdefault("git_branch", git_ctx["git_branch"])
            if git_ctx["git_sha"]:
                ev.setdefault("git_sha", git_ctx["git_sha"])

    def harvest_native(
        self,
        shared_id: str,
        app_kind: str,
        native_id: str,
        explicit_transcript_path: Optional[str] = None,
    ) -> int:
        if app_kind == APP_CODEX:
            events = self.codex.read_thread_events(native_id)
        elif app_kind == APP_ANTIGRAVITY:
            events = self.agy.read_conversation_events(
                native_id, explicit_transcript_path=explicit_transcript_path
            )
        else:
            return 0

        if not events:
            return 0
        self._stamp_local_event_metadata(shared_id, events)
        inserted, _ = self.store.append_events(shared_id, events, advance_origin_binding=True)
        latest_model = next((e["model"] for e in reversed(events) if e.get("model")), None)
        self.store.update_binding_cursors(
            app_kind,
            native_id,
            harvested_cursor=events[-1]["dedup_key"],
            model=latest_model,
        )
        return inserted

    def harvest_all_bindings(self, shared_id: str) -> int:
        bindings = self.store.get_bindings_for_shared(shared_id)
        if not bindings:
            return 0
        my_did = self.store.device["device_id"]
        all_events: List[Dict[str, Any]] = []
        for b in bindings:
            # Only read local disk for bindings belonging to THIS machine
            if b.get("device_id") and b["device_id"] != my_did:
                continue
            if b["app_kind"] == APP_CODEX:
                all_events.extend(self.codex.read_thread_events(b["native_id"]))
            elif b["app_kind"] == APP_ANTIGRAVITY:
                all_events.extend(self.agy.read_conversation_events(b["native_id"]))
        self._stamp_local_event_metadata(shared_id, all_events)
        all_events.sort(key=lambda e: (int(e.get("created_at_ms") or 0), str(e.get("dedup_key") or "")))
        inserted, _ = self.store.append_events(shared_id, all_events, advance_origin_binding=True)
        return inserted

    # ------------------------------------------------------------------
    # Dynamic Origin Icon Badges (🟢 Codex / 🟣 Antigravity / 🟢🟣 Both)
    # ------------------------------------------------------------------

    def sync_session_title_badges(
        self,
        shared_id: str,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Synchronize native conversation titles on both apps to show active origin icons.

        - Codex-only edits       -> `🟢 <title>`
        - Antigravity-only edits -> `🟣 <title>`
        - Both apps have edited  -> `🟢🟣 <title>`

        Uses a local metadata cache so native rename RPCs only fire when the icon/title
        actually changes (e.g. when the second app contributes its first turn).
        """
        sess = self.store.get_shared_session(shared_id)
        if not sess:
            return {"ok": False, "error": f"Shared session not found: {shared_id}"}

        bindings = sess.get("bindings") or []
        if len(bindings) < 2 and not force:
            return {
                "ok": True,
                "skipped": True,
                "contributing_apps": sess.get("contributing_apps") or [],
                "origin_badge": sess.get("origin_badge") or "⇄",
                "badged_title": sess.get("badged_title") or sess.get("title") or "",
            }

        contributing = self.store.get_contributing_apps(shared_id)
        badged_title = format_badged_session_title(str(sess.get("title") or ""), contributing)
        badge = origin_icon_for_apps(contributing)
        my_did = self.store.device["device_id"]
        updated: List[Dict[str, Any]] = []

        for b in bindings:
            if b.get("device_id") and b["device_id"] != my_did:
                continue
            app_kind = str(b["app_kind"])
            native_id = str(b["native_id"])
            cache_key = f"title_badge:{app_kind}:{native_id}"
            prev_applied = self.store.get_meta(cache_key, "")
            if not force and prev_applied == badged_title:
                continue

            if app_kind == APP_ANTIGRAVITY:
                if self.agy.has_ls_credentials:
                    ok = self.agy.update_conversation_title(native_id, badged_title)
                    if ok:
                        self.store.set_meta(cache_key, badged_title)
                    updated.append({"app_kind": APP_ANTIGRAVITY, "native_id": native_id, "ok": ok, "title": badged_title})
            elif app_kind == APP_CODEX:
                if self.config.codex_bin:
                    res = self.codex.set_thread_name(native_id, badged_title)
                    if res.get("ok"):
                        self.store.set_meta(cache_key, badged_title)
                    updated.append({"app_kind": APP_CODEX, "native_id": native_id, "title": badged_title, **res})

        return {
            "ok": True,
            "shared_id": shared_id,
            "contributing_apps": contributing,
            "origin_badge": badge,
            "badged_title": badged_title,
            "updated": updated,
        }

    # ------------------------------------------------------------------
    # Project / Workspace Discovery & Bulk Bidirectional Sync
    # ------------------------------------------------------------------

    def list_projects(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Discover all projects/workspaces across Codex, Antigravity, and SharedSessions."""
        codex_threads = self.codex.list_threads(limit=200)
        agy_convs = self.agy.list_conversations(limit=200)
        shared_sessions = self.store.list_shared_sessions(limit=200)

        bound_lookup: Dict[Tuple[str, str], str] = {}
        for s in shared_sessions:
            for b in s.get("bindings", []):
                bound_lookup[(str(b["app_kind"]), str(b["native_id"]))] = str(s["shared_id"])

        projects: Dict[str, Dict[str, Any]] = {}

        def _ensure(ws: str) -> Dict[str, Any]:
            norm = normalize_workspace_path(ws)
            if norm not in projects:
                projects[norm] = {
                    "workspace_path": norm,
                    "name": norm.rstrip("/").split("/")[-1] if norm else "",
                    "codex_count": 0,
                    "codex_unbound": 0,
                    "antigravity_count": 0,
                    "antigravity_unbound": 0,
                    "shared_count": 0,
                    "agy_project_id": "",
                    "repo_fingerprint": "",
                    "latest_updated_ms": 0,
                }
            return projects[norm]

        for t in codex_threads:
            ws = normalize_workspace_path(t.get("workspace_path"))
            if not ws:
                continue
            p = _ensure(ws)
            p["codex_count"] += 1
            if (APP_CODEX, t["native_id"]) not in bound_lookup:
                p["codex_unbound"] += 1
            p["latest_updated_ms"] = max(p["latest_updated_ms"], int(t.get("updated_at_ms") or 0))

        for c in agy_convs:
            ws = normalize_workspace_path(c.get("workspace_path"))
            if not ws:
                continue
            p = _ensure(ws)
            p["antigravity_count"] += 1
            if (APP_ANTIGRAVITY, c["native_id"]) not in bound_lookup:
                p["antigravity_unbound"] += 1
            if c.get("project_id") and c["project_id"] != "outside-of-project" and not p["agy_project_id"]:
                p["agy_project_id"] = str(c["project_id"])
            p["latest_updated_ms"] = max(p["latest_updated_ms"], int(c.get("updated_at_ms") or 0))

        for s in shared_sessions:
            ws = normalize_workspace_path(s.get("workspace_path"))
            if not ws:
                continue
            p = _ensure(ws)
            p["shared_count"] += 1
            if s.get("repo_fingerprint") and not p["repo_fingerprint"]:
                p["repo_fingerprint"] = str(s["repo_fingerprint"])
            p["latest_updated_ms"] = max(p["latest_updated_ms"], int(s.get("updated_at_ms") or 0))

        ordered = sorted(projects.values(), key=lambda item: item["latest_updated_ms"], reverse=True)
        return ordered[:limit]

    def sync_project(
        self,
        workspace_path: str,
        direction: str = "both",
        limit: int = 20,
        push_agy: bool = False,
        dry_run: bool = False,
        project_id: str = "",
    ) -> Dict[str, Any]:
        """Synchronize conversations belonging to the same project/workspace across Codex & Antigravity.

        - Antigravity-only chats -> mirrored into Codex with native bubbles & `🟣 <title>` icon.
        - Codex-only chats       -> created idle (zero tokens!) in Antigravity's matching project with `🟢 <title>` icon.
        - Already-paired chats   -> harvested, mirrored, and dynamically re-badged (`🟢`, `🟣`, or `🟢🟣` once both edit!).
        """
        norm_ws = normalize_workspace_path(workspace_path)
        if not norm_ws:
            return {"ok": False, "error": "workspace_path is required"}
        if direction not in ("both", "to_codex", "to_antigravity"):
            return {"ok": False, "error": f"Invalid direction: {direction}"}

        resolved_pid = (project_id or "").strip() or self.agy.resolve_project_id(norm_ws)
        codex_threads = self.codex.list_threads(workspace_path=norm_ws, limit=limit)
        agy_convs = self.agy.list_conversations(workspace_path=norm_ws, limit=limit)
        shared_list = self.store.list_shared_sessions(workspace_path=norm_ws, limit=max(limit * 2, 50))
        my_did = self.store.device["device_id"]

        unbound_agy = [c for c in agy_convs if not self.store.find_binding(APP_ANTIGRAVITY, c["native_id"])]
        unbound_codex = [t for t in codex_threads if not self.store.find_binding(APP_CODEX, t["native_id"])]

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "workspace_path": norm_ws,
                "resolved_project_id": resolved_pid,
                "direction": direction,
                "existing_shared": [
                    {
                        "shared_id": s["shared_id"],
                        "title": s["title"],
                        "origin_badge": s.get("origin_badge", "⇄"),
                        "badged_title": s.get("badged_title", s["title"]),
                    }
                    for s in shared_list
                ],
                "to_mirror_to_codex": [
                    {
                        "agy_id": c["native_id"],
                        "title": c["title"],
                        "planned_title": format_badged_session_title(c["title"], [APP_ANTIGRAVITY]),
                    }
                    for c in (unbound_agy if direction in ("both", "to_codex") else [])
                ],
                "to_mirror_to_antigravity": [
                    {
                        "codex_id": t["native_id"],
                        "title": t["title"],
                        "planned_title": format_badged_session_title(t["title"], [APP_CODEX]),
                    }
                    for t in (unbound_codex if direction in ("both", "to_antigravity") else [])
                ],
            }

        refreshed_shared: List[Dict[str, Any]] = []
        synced_to_codex: List[Dict[str, Any]] = []
        synced_to_antigravity: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []

        # 1. Refresh already-shared sessions in this workspace (fill missing peer side + mirror + re-badge icons!)
        for s in shared_list:
            sid = str(s["shared_id"])
            self.harvest_all_bindings(sid)
            s_fresh = self.store.get_shared_session(sid) or s
            local_bindings = [
                b for b in s_fresh.get("bindings", [])
                if not b.get("device_id") or b["device_id"] == my_did
            ]
            has_local_cx = any(b["app_kind"] == APP_CODEX for b in local_bindings)
            has_local_ag = any(b["app_kind"] == APP_ANTIGRAVITY for b in local_bindings)
            contributing = self.store.get_contributing_apps(sid)
            badged_title = format_badged_session_title(str(s_fresh.get("title") or ""), contributing)

            if not has_local_cx and direction in ("both", "to_codex"):
                all_ev = self.store.list_events(shared_id=sid, limit=200)
                created_cx = self.codex.create_thread_with_context(
                    cwd=norm_ws,
                    title=badged_title,
                    mirror_events=all_ev if self.config.mirror_codex_native else None,
                    shared_id=sid,
                )
                if created_cx.get("ok") and created_cx.get("thread_id"):
                    tid = str(created_cx["thread_id"])
                    self.store.bind_native_session(
                        shared_id=sid,
                        app_kind=APP_CODEX,
                        native_id=tid,
                        originator="codex-agy-bridge",
                        synced_seq=all_ev[-1]["seq"] if all_ev else 0,
                    )
                    self.store.set_meta(f"title_badge:{APP_CODEX}:{tid}", badged_title)
                elif created_cx.get("error"):
                    errors.append({"shared_id": sid, "step": "create_missing_codex", "error": created_cx["error"]})

            if not has_local_ag and direction in ("both", "to_antigravity"):
                created_ag = self.agy.create_conversation(
                    title=badged_title,
                    prompt_text="",
                    project_id=resolved_pid,
                    workspace_path=norm_ws,
                    tags=["codex-agy-bridge", f"shared:{sid[:8]}"],
                )
                if created_ag.get("ok") and created_ag.get("conversation_id"):
                    cid = str(created_ag["conversation_id"])
                    self.store.bind_native_session(
                        shared_id=sid,
                        app_kind=APP_ANTIGRAVITY,
                        native_id=cid,
                        originator="Antigravity App",
                        synced_seq=0,
                    )
                    self.store.set_meta(f"title_badge:{APP_ANTIGRAVITY}:{cid}", badged_title)
                elif created_ag.get("error"):
                    errors.append({"shared_id": sid, "step": "create_missing_agy", "error": created_ag["error"]})

            mres = self.mirror_to_local_peers(sid, force_agy_push=push_agy)
            tsync = self.sync_session_title_badges(sid)
            refreshed_shared.append(
                {
                    "shared_id": sid,
                    "origin_badge": tsync.get("origin_badge"),
                    "badged_title": tsync.get("badged_title"),
                    "mirrored": len(mres.get("mirrored") or []),
                }
            )

        # 2. Mirror unbound Antigravity conversations -> Codex (native bubbles + 🟣 icon)
        if direction in ("both", "to_codex"):
            for c in unbound_agy:
                cid = str(c["native_id"])
                base_title = strip_origin_title_prefix(str(c.get("title") or "")) or f"Chat {short_id(cid)}"
                bound = self.bind_sessions(
                    agy_conversation_id=cid,
                    title=base_title,
                    workspace_path=norm_ws,
                )
                sid = str(bound["shared_id"])
                all_ev = self.store.list_events(shared_id=sid, limit=200)
                contributing = self.store.get_contributing_apps(sid) or [APP_ANTIGRAVITY]
                badged_title = format_badged_session_title(base_title, contributing)

                created_cx = self.codex.create_thread_with_context(
                    cwd=norm_ws,
                    title=badged_title,
                    mirror_events=all_ev if self.config.mirror_codex_native else None,
                    shared_id=sid,
                )
                if created_cx.get("ok") and created_cx.get("thread_id"):
                    tid = str(created_cx["thread_id"])
                    self.store.bind_native_session(
                        shared_id=sid,
                        app_kind=APP_CODEX,
                        native_id=tid,
                        originator="codex-agy-bridge",
                        synced_seq=all_ev[-1]["seq"] if all_ev else 0,
                    )
                    self.store.set_meta(f"title_badge:{APP_CODEX}:{tid}", badged_title)
                    self.sync_session_title_badges(sid, force=True)
                    synced_to_codex.append(
                        {
                            "shared_id": sid,
                            "agy_id": cid,
                            "codex_id": tid,
                            "origin_badge": origin_icon_for_apps(contributing),
                            "title": badged_title,
                            "events": len(all_ev),
                        }
                    )
                else:
                    errors.append(
                        {"agy_id": cid, "shared_id": sid, "step": "to_codex", "error": created_cx.get("error")}
                    )

        # 3. Mirror unbound Codex threads -> Antigravity (zero-token idle conversation in same project + 🟢 icon)
        if direction in ("both", "to_antigravity"):
            for t in unbound_codex:
                tid = str(t["native_id"])
                base_title = strip_origin_title_prefix(str(t.get("title") or "")) or f"Thread {short_id(tid)}"
                bound = self.bind_sessions(
                    codex_thread_id=tid,
                    title=base_title,
                    workspace_path=norm_ws,
                )
                sid = str(bound["shared_id"])
                all_ev = self.store.list_events(shared_id=sid, limit=200)
                contributing = self.store.get_contributing_apps(sid) or [APP_CODEX]
                badged_title = format_badged_session_title(base_title, contributing)

                created_ag = self.agy.create_conversation(
                    title=badged_title,
                    prompt_text="",
                    project_id=resolved_pid,
                    workspace_path=norm_ws,
                    tags=["codex-agy-bridge", f"shared:{sid[:8]}", "origin:codex"],
                )
                if created_ag.get("ok") and created_ag.get("conversation_id"):
                    cid = str(created_ag["conversation_id"])
                    self.store.bind_native_session(
                        shared_id=sid,
                        app_kind=APP_ANTIGRAVITY,
                        native_id=cid,
                        originator="Antigravity App",
                        synced_seq=0,
                    )
                    self.store.set_meta(f"title_badge:{APP_ANTIGRAVITY}:{cid}", badged_title)
                    self.sync_session_title_badges(sid, force=True)
                    if push_agy or self.config.agy_live_push:
                        self.mirror_to_local_peers(sid, exclude_origin=(APP_CODEX, tid), force_agy_push=push_agy)
                    synced_to_antigravity.append(
                        {
                            "shared_id": sid,
                            "codex_id": tid,
                            "agy_id": cid,
                            "origin_badge": origin_icon_for_apps(contributing),
                            "title": badged_title,
                            "events": len(all_ev),
                            "project_id": resolved_pid,
                        }
                    )
                else:
                    errors.append(
                        {"codex_id": tid, "shared_id": sid, "step": "to_antigravity", "error": created_ag.get("error")}
                    )

        self._trigger_remote_sync(auto_mirror=False)
        return {
            "ok": len(errors) == 0 or bool(synced_to_codex or synced_to_antigravity or refreshed_shared),
            "workspace_path": norm_ws,
            "resolved_project_id": resolved_pid,
            "direction": direction,
            "refreshed_shared": refreshed_shared,
            "synced_to_codex": synced_to_codex,
            "synced_to_antigravity": synced_to_antigravity,
            "errors": errors,
            "summary": {
                "refreshed": len(refreshed_shared),
                "to_codex": len(synced_to_codex),
                "to_antigravity": len(synced_to_antigravity),
                "errors": len(errors),
            },
        }

    # ------------------------------------------------------------------
    # Direct Native In-Chat Mirroring (Codex Rollout + Optional AGY Live Push)
    # ------------------------------------------------------------------

    def mirror_to_local_peers(
        self,
        shared_id: str,
        exclude_origin: Optional[Tuple[str, str]] = None,
        force_agy_push: bool = False,
    ) -> Dict[str, Any]:
        """Push unsynced peer events directly into local native conversations.

        - Codex bindings (default ON when idle): appends structured peer turns into
          `rollout-*.jsonl` and refreshes `thread_history_1.sqlite` via `thread/resume`
          so Antigravity & remote-Codex turns appear as real native chat bubbles with
          origin badges AND full model memory (advancing `synced_seq` to prevent double
          context injection on the next prompt).
        - Antigravity bindings (opt-in `agy_live_push` or explicit `force_agy_push`):
          sends a zero-token mirror trigger via Sidecar `agentapi send-message --as-user`
          which `PreInvocation` intercepts to render full native chat cards + model memory
          and terminates before calling the LLM.
        """
        bindings = self.store.get_bindings_for_shared(shared_id)
        if not bindings:
            return {"ok": True, "shared_id": shared_id, "mirrored": []}

        my_did = self.store.device["device_id"]
        results: List[Dict[str, Any]] = []

        for b in bindings:
            app_kind = str(b["app_kind"])
            native_id = str(b["native_id"])
            if exclude_origin and (app_kind, native_id) == exclude_origin:
                continue
            if b.get("device_id") and b["device_id"] != my_did:
                continue

            synced_seq = int(b.get("synced_seq") or 0)
            delta_events = self.store.list_events(
                shared_id=shared_id,
                after_seq=synced_seq,
                exclude_origin=(app_kind, native_id),
                limit=200,
            )
            if not delta_events:
                continue

            if app_kind == APP_CODEX and self.config.mirror_codex_native:
                mres = self.codex.mirror_events_to_rollout(
                    thread_id=native_id,
                    shared_id=shared_id,
                    events=delta_events,
                    refresh_projection=True,
                )
                if mres.get("ok") and int(mres.get("mirrored_seq") or 0) > 0:
                    # Native rollout now carries both visible bubbles & response_item model memory
                    self.store.update_binding_cursors(
                        APP_CODEX,
                        native_id,
                        synced_seq=int(mres["mirrored_seq"]),
                    )
                results.append({"app_kind": APP_CODEX, "native_id": native_id, **mres})

            elif app_kind == APP_ANTIGRAVITY and (self.config.agy_live_push or force_agy_push):
                if not self.agy.has_ls_credentials or not self.config.agentapi_bin:
                    results.append(
                        {
                            "app_kind": APP_ANTIGRAVITY,
                            "native_id": native_id,
                            "ok": False,
                            "skipped": True,
                            "reason": "Antigravity Sidecar LS credentials or agentapi unavailable; will render natively on next turn.",
                        }
                    )
                    continue
                if self.agy.is_conversation_running(native_id) is True:
                    results.append(
                        {
                            "app_kind": APP_ANTIGRAVITY,
                            "native_id": native_id,
                            "ok": False,
                            "locked": True,
                            "reason": "Antigravity conversation is currently running; deferred live push.",
                        }
                    )
                    continue
                trigger = build_agy_mirror_push_trigger(shared_id, delta_events)
                send_res = self.agy.send_message_as_user(native_id, trigger)
                results.append(
                    {
                        "app_kind": APP_ANTIGRAVITY,
                        "native_id": native_id,
                        "mode": "live_push",
                        "events": len(delta_events),
                        **send_res,
                    }
                )

        return {"ok": True, "shared_id": shared_id, "mirrored": results}

    def mirror_all_pending_local_peers(self, force_agy_push: bool = False) -> Dict[str, Any]:
        """Scan shared sessions with local bindings behind peer events and mirror them natively."""
        my_did = self.store.device["device_id"]
        sessions = self.store.list_shared_sessions(limit=100)
        per_session: List[Dict[str, Any]] = []
        for s in sessions:
            sid = s["shared_id"]
            has_pending = any(
                (not b.get("device_id") or b["device_id"] == my_did)
                and self.store.count_unsynced_peer_events(sid, b["app_kind"], b["native_id"]) > 0
                for b in s.get("bindings", [])
            )
            if has_pending:
                per_session.append(self.mirror_to_local_peers(sid, force_agy_push=force_agy_push))
        return {"ok": True, "sessions_checked": len(sessions), "results": per_session}

    def prepare_passive_sync(
        self,
        app_kind: str,
        native_id: str,
        advance_cursor: bool = True,
    ) -> Dict[str, Any]:
        """Compute unsynced peer delta without acquiring a turn write lock.

        Used by Antigravity `SessionStart` and zero-token `PreInvocation` mirror pushes.
        """
        binding = self.store.find_binding(app_kind, native_id)
        if not binding:
            return {"bound": False, "shared_id": None, "delta_events": []}

        shared_id = str(binding["shared_id"])
        self._trigger_remote_sync(auto_mirror=False)

        my_did = self.store.device["device_id"]
        for peer in self.store.get_bindings_for_shared(shared_id):
            if peer["app_kind"] == app_kind and peer["native_id"] == native_id:
                continue
            if peer.get("device_id") and peer["device_id"] != my_did:
                continue
            self.harvest_native(shared_id, peer["app_kind"], peer["native_id"])

        binding = self.store.find_binding(app_kind, native_id) or binding
        synced_seq = int(binding.get("synced_seq") or 0)
        delta_events = self.store.list_events(
            shared_id=shared_id,
            after_seq=synced_seq,
            exclude_origin=(app_kind, native_id),
            limit=200,
        )

        model_context = ""
        user_markdown = ""
        status_message = ""
        stats: Dict[str, Any] = {"total_events": 0, "included_events": 0, "omitted_events": 0}
        if delta_events:
            model_context, stats = build_model_delta_payload(
                shared_id=shared_id,
                target_app=app_kind,
                events=delta_events,
                char_budget=self.config.sync_char_budget,
            )
            user_markdown = build_agy_user_markdown(shared_id, delta_events)
            status_message = build_codex_status_message(shared_id, delta_events)
            if advance_cursor:
                self.store.update_binding_cursors(
                    app_kind, native_id, synced_seq=delta_events[-1]["seq"]
                )

        sess = self.store.get_shared_session(shared_id)
        return {
            "bound": True,
            "shared_id": shared_id,
            "session": sess,
            "delta_events": delta_events,
            "delta_stats": stats,
            "model_context": model_context,
            "user_markdown": user_markdown,
            "status_message": status_message,
        }

    # ------------------------------------------------------------------
    # Hook Entry / Exit (Global Cross-Device Lock + Delta Sync)
    # ------------------------------------------------------------------

    def prepare_turn_entry(
        self,
        app_kind: str,
        native_id: str,
        client_name: str = "",
        pid: int = 0,
        force_steal: bool = False,
        advance_cursor: bool = True,
    ) -> Dict[str, Any]:
        binding = self.store.find_binding(app_kind, native_id)
        if not binding:
            return {"bound": False, "allowed": True, "shared_id": None, "delta_events": []}

        shared_id = str(binding["shared_id"])

        # Pull latest remote events & leases BEFORE acquiring lock / computing delta
        self._trigger_remote_sync(auto_mirror=False)

        lock_res: LockResult = self.locks.acquire(
            shared_id=shared_id,
            holder_app=app_kind,
            holder_native_id=native_id,
            holder_client=client_name,
            holder_pid=pid,
            force_steal=force_steal,
        )
        if not lock_res.acquired:
            return {
                "bound": True,
                "allowed": False,
                "shared_id": shared_id,
                "lock": lock_res.to_dict(),
                "block_reason": lock_res.reason,
                "delta_events": [],
            }

        my_did = self.store.device["device_id"]
        for peer in self.store.get_bindings_for_shared(shared_id):
            if peer["app_kind"] == app_kind and peer["native_id"] == native_id:
                continue
            if peer.get("device_id") and peer["device_id"] != my_did:
                continue
            self.harvest_native(shared_id, peer["app_kind"], peer["native_id"])

        binding = self.store.find_binding(app_kind, native_id) or binding
        synced_seq = int(binding.get("synced_seq") or 0)
        delta_events = self.store.list_events(
            shared_id=shared_id,
            after_seq=synced_seq,
            exclude_origin=(app_kind, native_id),
            limit=200,
        )

        model_context = ""
        user_markdown = ""
        status_message = ""
        stats: Dict[str, Any] = {"total_events": 0, "included_events": 0, "omitted_events": 0}

        if delta_events:
            model_context, stats = build_model_delta_payload(
                shared_id=shared_id,
                target_app=app_kind,
                events=delta_events,
                char_budget=self.config.sync_char_budget,
            )
            user_markdown = build_agy_user_markdown(shared_id, delta_events)
            status_message = build_codex_status_message(shared_id, delta_events)
            if advance_cursor:
                self.store.update_binding_cursors(
                    app_kind, native_id, synced_seq=delta_events[-1]["seq"]
                )

        return {
            "bound": True,
            "allowed": True,
            "shared_id": shared_id,
            "lock": lock_res.to_dict(),
            "delta_events": delta_events,
            "delta_stats": stats,
            "model_context": model_context,
            "user_markdown": user_markdown,
            "status_message": status_message,
        }

    def complete_turn_exit(
        self,
        app_kind: str,
        native_id: str,
        explicit_transcript_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        binding = self.store.find_binding(app_kind, native_id)
        if not binding:
            return {"bound": False, "harvested": 0, "released": False}

        shared_id = str(binding["shared_id"])
        harvested = self.harvest_native(
            shared_id,
            app_kind,
            native_id,
            explicit_transcript_path=explicit_transcript_path,
        )
        released = self.locks.release(shared_id, holder_app=app_kind, holder_native_id=native_id)
        # Immediately push newly harvested turn to Hub / Folder, mirror into peer chats, and refresh origin icon titles!
        self._trigger_remote_sync(auto_mirror=False)
        mirror_res = self.mirror_to_local_peers(shared_id, exclude_origin=(app_kind, native_id))
        title_sync = self.sync_session_title_badges(shared_id)
        pending_queue = self.store.list_queue(shared_id, status="pending")
        return {
            "bound": True,
            "shared_id": shared_id,
            "harvested": harvested,
            "released": released,
            "mirror": mirror_res,
            "title_sync": title_sync,
            "pending_queue": pending_queue,
        }

    # ------------------------------------------------------------------
    # Unified Timeline Reader
    # ------------------------------------------------------------------

    def read_timeline(
        self,
        shared_id: Optional[str] = None,
        app_kind: Optional[str] = None,
        native_id: Optional[str] = None,
        after_seq: int = 0,
        before_seq: Optional[int] = None,
        limit: int = 80,
        refresh: bool = True,
    ) -> Dict[str, Any]:
        if not shared_id and app_kind and native_id:
            binding = self.store.find_binding(app_kind, native_id)
            if binding:
                shared_id = binding["shared_id"]

        if shared_id:
            session = self.store.get_shared_session(shared_id)
            if not session:
                return {"ok": False, "error": f"Shared session not found: {shared_id}"}
            if refresh:
                self.harvest_all_bindings(shared_id)
                self._trigger_remote_sync()
                session = self.store.get_shared_session(shared_id) or session
            events = self.store.list_events(
                shared_id=shared_id,
                after_seq=after_seq,
                before_seq=before_seq,
                limit=limit,
                causal_order=True,
            )
            lock_info = self.locks.inspect_lock(shared_id)
            queue_items = self.store.list_queue(shared_id, status="pending")
            return {
                "ok": True,
                "mode": "shared",
                "session": {**session, "lock": lock_info},
                "events": events,
                "queue": queue_items,
            }

        if app_kind == APP_CODEX and native_id:
            meta = self.codex.get_thread_meta(native_id)
            events = self.codex.read_thread_events(native_id, limit=limit)
            for idx, ev in enumerate(events, start=1):
                ev["seq"] = idx
                ev.setdefault("origin_device_name", self.store.device["device_name"])
            return {
                "ok": True,
                "mode": "standalone",
                "session": meta or {"app_kind": APP_CODEX, "native_id": native_id, "title": native_id[:8]},
                "events": events,
                "queue": [],
            }

        if app_kind == APP_ANTIGRAVITY and native_id:
            meta = self.agy.get_conversation_meta(native_id)
            events = self.agy.read_conversation_events(native_id, limit=limit)
            for idx, ev in enumerate(events, start=1):
                ev["seq"] = idx
                ev.setdefault("origin_device_name", self.store.device["device_name"])
            return {
                "ok": True,
                "mode": "standalone",
                "session": meta or {"app_kind": APP_ANTIGRAVITY, "native_id": native_id, "title": native_id[:8]},
                "events": events,
                "queue": [],
            }

        return {"ok": False, "error": "Specify shared_id or (app_kind, native_id)"}

    # ------------------------------------------------------------------
    # Seamless Cross-App & Cross-Device Handoff
    # ------------------------------------------------------------------

    def handoff(
        self,
        target_app: str,
        shared_id: Optional[str] = None,
        source_app: Optional[str] = None,
        source_native_id: Optional[str] = None,
        prompt: str = "",
        workspace_path: str = "",
        force_steal: bool = False,
    ) -> Dict[str, Any]:
        if target_app not in VALID_APPS:
            return {"ok": False, "error": f"Invalid target_app: {target_app}"}

        if not shared_id:
            if not source_app or not source_native_id:
                return {"ok": False, "error": "Provide shared_id or (source_app, source_native_id)"}
            bound = self.bind_sessions(
                codex_thread_id=source_native_id if source_app == APP_CODEX else None,
                agy_conversation_id=source_native_id if source_app == APP_ANTIGRAVITY else None,
                workspace_path=workspace_path,
            )
            shared_id = bound["shared_id"]
        else:
            self.harvest_all_bindings(shared_id)
            self._trigger_remote_sync()

        session = self.store.get_shared_session(shared_id)
        if not session:
            return {"ok": False, "error": f"Shared session not found: {shared_id}"}

        lock_info = self.locks.inspect_lock(shared_id)
        my_did = self.store.device["device_id"]
        if lock_info.get("locked") and not force_steal:
            holder = lock_info.get("lease") or {}
            same_local_target = (
                holder.get("holder_app") == target_app
                and (not holder.get("holder_device_id") or holder.get("holder_device_id") == my_did)
            )
            if not same_local_target:
                if prompt:
                    qitem = self.store.enqueue_message(
                        shared_id=shared_id,
                        target_app=target_app,
                        message_text=prompt,
                        sender_app=source_app or "user",
                        sender_native_id=source_native_id or "",
                    )
                    return {
                        "ok": True,
                        "status": "queued",
                        "shared_id": shared_id,
                        "queue_item": qitem,
                        "lock": lock_info,
                        "message": (
                            f"Peer ({holder.get('holder_app')}@{holder.get('holder_device_name') or 'peer'} "
                            f"#{short_id(holder.get('holder_native_id', ''))}) holds the write lock; queued safely."
                        ),
                    }
                return {
                    "ok": False,
                    "status": "locked",
                    "shared_id": shared_id,
                    "lock": lock_info,
                    "error": (
                        f"Shared session is currently locked by {holder.get('holder_app')} "
                        f"on {holder.get('holder_device_name') or 'peer'} "
                        f"(#{short_id(holder.get('holder_native_id', ''))}). Pass force_steal=True to override."
                    ),
                }

        if force_steal:
            self.locks.release(shared_id, force=True)

        # Pick an existing binding on THIS local machine for target_app!
        existing_local_target = next(
            (
                b
                for b in session["bindings"]
                if b["app_kind"] == target_app and (not b.get("device_id") or b["device_id"] == my_did)
            ),
            None,
        )
        all_events = self.store.list_events(
            shared_id=shared_id,
            after_seq=int(existing_local_target["synced_seq"]) if existing_local_target else 0,
            exclude_origin=(target_app, existing_local_target["native_id"]) if existing_local_target else None,
            limit=200,
        )
        delta_text, stats = build_model_delta_payload(
            shared_id=shared_id,
            target_app=target_app,
            events=all_events,
            char_budget=self.config.sync_char_budget,
        )
        ws = workspace_path or session.get("workspace_path") or ""
        base_title = strip_origin_title_prefix(session.get("title") or "") or f"Shared {short_id(shared_id)}"
        contributing = self.store.get_contributing_apps(shared_id)
        badged_title = format_badged_session_title(base_title, contributing)

        if target_app == APP_CODEX:
            if existing_local_target:
                tid = existing_local_target["native_id"]
                mirror_res: Optional[Dict[str, Any]] = None
                if all_events and self.config.mirror_codex_native:
                    mirror_res = self.codex.mirror_events_to_rollout(
                        thread_id=tid,
                        shared_id=shared_id,
                        events=all_events,
                        refresh_projection=True,
                    )
                    if mirror_res.get("ok") and int(mirror_res.get("mirrored_seq") or 0) > 0:
                        self.store.update_binding_cursors(
                            APP_CODEX, tid, synced_seq=int(mirror_res["mirrored_seq"])
                        )
                    elif mirror_res.get("missing_rollout") and delta_text:
                        inj = self.codex.inject_context_into_thread(tid, delta_text)
                        if inj.get("ok"):
                            self.store.update_binding_cursors(APP_CODEX, tid, synced_seq=all_events[-1]["seq"])
                elif delta_text:
                    inj = self.codex.inject_context_into_thread(tid, delta_text)
                    if inj.get("ok") and all_events:
                        self.store.update_binding_cursors(APP_CODEX, tid, synced_seq=all_events[-1]["seq"])
                q_res = self.codex.queue_message(tid, prompt) if prompt else {"ok": True}
                self.sync_session_title_badges(shared_id)
                self._trigger_remote_sync(auto_mirror=False)
                return {
                    "ok": True,
                    "status": "synced_existing",
                    "shared_id": shared_id,
                    "target_app": APP_CODEX,
                    "target_native_id": tid,
                    "delta_stats": stats,
                    "mirror": mirror_res,
                    "queue_result": q_res,
                    "resume_command": f"codex resume {tid}",
                    "hint": f"Open thread '{badged_title}' (#{short_id(tid)}) in Codex Desktop on {self.store.device['device_name']} or run `codex resume {tid}`.",
                }
            created = self.codex.create_thread_with_context(
                cwd=ws,
                title=badged_title,
                initial_context_text=delta_text,
                first_prompt=prompt,
                mirror_events=all_events if self.config.mirror_codex_native else None,
                shared_id=shared_id,
            )
            if not created.get("ok"):
                return {"ok": False, "shared_id": shared_id, "error": created.get("error")}
            tid = created["thread_id"]
            self.store.bind_native_session(
                shared_id=shared_id,
                app_kind=APP_CODEX,
                native_id=tid,
                originator="codex-agy-bridge",
                synced_seq=all_events[-1]["seq"] if all_events else 0,
            )
            self.store.set_meta(f"title_badge:{APP_CODEX}:{tid}", badged_title)
            self.sync_session_title_badges(shared_id, force=True)
            self._trigger_remote_sync(auto_mirror=False)
            return {
                "ok": True,
                "status": "created_and_synced",
                "shared_id": shared_id,
                "target_app": APP_CODEX,
                "target_native_id": tid,
                "delta_stats": stats,
                "mirror": created.get("mirror"),
                "resume_command": f"codex resume {tid}",
                "hint": f"Created Codex thread '{badged_title}' (#{short_id(tid)}) on {self.store.device['device_name']} with native mirrored chat bubbles.",
            }

        combined_prompt = (
            f"{delta_text}\n\n---\nUser continuation request:\n{prompt}"
            if (delta_text and prompt)
            else prompt
        )
        if existing_local_target:
            cid = existing_local_target["native_id"]
            self.sync_session_title_badges(shared_id)
            if prompt:
                send_res = self.agy.send_message_as_user(cid, prompt)
                if send_res.get("ok"):
                    return {
                        "ok": True,
                        "status": "dispatched_existing",
                        "shared_id": shared_id,
                        "target_app": APP_ANTIGRAVITY,
                        "target_native_id": cid,
                        "delta_stats": stats,
                        "hint": f"Dispatched prompt to Antigravity conversation '{badged_title}' (#{short_id(cid)}) on {self.store.device['device_name']}.",
                    }
            return {
                "ok": True,
                "status": "ready_in_existing",
                "shared_id": shared_id,
                "target_app": APP_ANTIGRAVITY,
                "target_native_id": cid,
                "delta_stats": stats,
                "ready_prompt": combined_prompt,
                "hint": f"Open Antigravity conversation '{badged_title}' (#{short_id(cid)}) on {self.store.device['device_name']} and send your next message.",
            }

        # When prompt is empty, creates an idle zero-token Antigravity conversation in the matching project!
        created_agy = self.agy.create_conversation(
            title=badged_title,
            prompt_text=combined_prompt,
            workspace_path=ws,
            tags=["codex-agy-bridge", f"shared:{shared_id[:8]}"],
        )
        if created_agy.get("ok") and created_agy.get("conversation_id"):
            cid = str(created_agy["conversation_id"])
            self.store.bind_native_session(
                shared_id=shared_id,
                app_kind=APP_ANTIGRAVITY,
                native_id=cid,
                originator="Antigravity App",
                synced_seq=(all_events[-1]["seq"] if (all_events and combined_prompt) else 0),
            )
            self.store.set_meta(f"title_badge:{APP_ANTIGRAVITY}:{cid}", badged_title)
            self.sync_session_title_badges(shared_id, force=True)
            if not combined_prompt and self.config.agy_live_push:
                self.mirror_to_local_peers(shared_id)
            self._trigger_remote_sync(auto_mirror=False)
            return {
                "ok": True,
                "status": "created_and_synced",
                "shared_id": shared_id,
                "target_app": APP_ANTIGRAVITY,
                "target_native_id": cid,
                "delta_stats": stats,
                "hint": f"Created Antigravity conversation '{badged_title}' (#{short_id(cid)}) on {self.store.device['device_name']}.",
            }

        return {
            "ok": True,
            "status": "needs_client_launch",
            "shared_id": shared_id,
            "target_app": APP_ANTIGRAVITY,
            "suggested_title": badged_title,
            "ready_prompt": combined_prompt or delta_text,
            "delta_stats": stats,
            "hint": "Use the Antigravity MCP App 'Switch & Sync' button (or start the Sidecar) to spawn the linked conversation on this device.",
        }
