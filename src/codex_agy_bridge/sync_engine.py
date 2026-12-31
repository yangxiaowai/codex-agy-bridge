"""Core multi-device federated synchronization, binding, locking, and cross-app handoff orchestrator."""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

from . import APP_ANTIGRAVITY, APP_CODEX, VALID_APPS
from .agy_adapter import AgyAdapter
from .codex_adapter import CodexAdapter
from .config import BridgeConfig, detect_git_context, normalize_workspace_path
from .continuity import build_task_continuity_brief
from .harness import AgyHarnessAdapter, CodexHarnessAdapter, HarnessRegistry, get_known_harness_spec
from .locks import LeaseLockManager, LockResult
from .remote_sync import RemoteSyncCoordinator
from .security import (
    build_agy_clean_turn1_trigger,
    build_agy_mirror_push_trigger,
    build_agy_user_markdown,
    build_codex_status_message,
    build_model_delta_payload,
    format_badged_session_title,
    hash_user_text,
    origin_icon_for_apps,
    short_id,
    strip_origin_title_prefix,
)
from .store import BridgeStore, is_valid_harness_kind, now_ms


class SyncEngine:
    """Coordinates Codex, Antigravity, and extensible coding-agent harnesses locally and across devices."""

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
        self.harnesses = HarnessRegistry(self.config)
        self.harnesses.register(CodexHarnessAdapter(self.config, self.codex))
        self.harnesses.register(AgyHarnessAdapter(self.config, self.agy))
        self.harnesses.discover_external_plugins()
        self.remote = remote or RemoteSyncCoordinator(self.config, self.store)
        self.locks = locks or LeaseLockManager(
            self.config,
            self.store,
            native_active_probe=self._probe_native_active,
            remote=self.remote,
        )
        self._auto_sync_lock = threading.Lock()
        self.store.set_event_hydrator(self.hydrate_events, source_checker=self._has_local_native_source)

    def _has_local_native_source(self, app_kind: str, native_id: str, raw_ref: str) -> bool:
        adapter = self.harnesses.get(app_kind)
        return bool(adapter is not None and adapter.has_local_native_source(native_id, raw_ref))

    def hydrate_events(self, events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Hydrate pointer-only events directly from local Codex / Antigravity / custom harness stores on demand."""
        if not events:
            return events
        my_did = self.store.device["device_id"]
        by_source: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for ev in events:
            if (
                not ev.get("content_md")
                and ev.get("raw_ref")
                and (not ev.get("origin_device_id") or ev.get("origin_device_id") == my_did)
            ):
                by_source.setdefault((str(ev["origin_app"]), str(ev["origin_native_id"])), []).append(ev)
        for (app_kind, native_id), group in by_source.items():
            if app_kind == APP_CODEX:
                self.codex.hydrate_pointer_events(native_id, group)
            elif app_kind == APP_ANTIGRAVITY:
                self.agy.hydrate_pointer_events(native_id, group)
            else:
                adapter = self.harnesses.get(app_kind)
                if adapter is not None:
                    adapter.hydrate_pointer_events(native_id, group)
        return events

    def _probe_native_active(self, app_kind: str, native_id: str) -> Optional[bool]:
        if app_kind == APP_CODEX:
            return self.codex.is_thread_writer_locked(native_id)
        if app_kind == APP_ANTIGRAVITY:
            return self.agy.is_conversation_running(native_id)
        adapter = self.harnesses.get(app_kind)
        if adapter is not None:
            wl = adapter.is_session_writer_locked(native_id)
            tr = adapter.is_session_running(native_id)
            if wl is None and tr is None:
                return None
            return bool(wl or tr)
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

    def resolve_caller_session(self) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Auto-detect active caller (shared_id, app_kind, native_id) from Antigravity/Codex env vars."""
        agy_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if agy_cid:
            b = self.store.find_binding(APP_ANTIGRAVITY, agy_cid)
            return (str(b["shared_id"]) if b else None, APP_ANTIGRAVITY, agy_cid)
        for env_k in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
            cx_tid = os.environ.get(env_k, "").strip()
            if cx_tid:
                b = self.store.find_binding(APP_CODEX, cx_tid)
                return (str(b["shared_id"]) if b else None, APP_CODEX, cx_tid)
        return (None, None, None)

    def list_unified_sessions(
        self,
        workspace_path: Optional[str] = None,
        query: str = "",
        limit: int = 50,
    ) -> Dict[str, Any]:
        # Fetch native lists first so AgyAdapter's 5s batch ListConversations cache is warm
        codex_threads = self.codex.list_threads(workspace_path=workspace_path, query=query, limit=limit)
        agy_convs = self.agy.list_conversations(workspace_path=workspace_path, query=query, limit=limit)
        in_progress_cx = self.codex.get_all_in_progress_thread_ids()
        agy_running_map = {str(c["native_id"]): bool(c.get("native_active")) for c in agy_convs}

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
            # Only acquire file mutex & validate staleness when a lease row actually exists!
            if s.get("lease") is not None or self.remote.is_spoke:
                lock_info = self.locks.inspect_lock(sid, local_only=True)
            else:
                lock_info = {"locked": False, "shared_id": sid, "lease": None}

            bindings_enriched = []
            for b in s["bindings"]:
                unsynced = int(
                    b.get("unsynced_peer_events")
                    if b.get("unsynced_peer_events") is not None
                    else self.store.count_unsynced_peer_events(sid, b["app_kind"], b["native_id"])
                )
                is_local_binding = (not b.get("device_id")) or (b["device_id"] == my_did)
                turn_running = False
                writer_locked = False
                if is_local_binding:
                    if b["app_kind"] == APP_CODEX:
                        turn_running = b["native_id"] in in_progress_cx
                        writer_locked = bool(self.codex.is_thread_writer_locked(b["native_id"]))
                    elif b["app_kind"] == APP_ANTIGRAVITY:
                        nid = str(b["native_id"])
                        if nid in agy_running_map:
                            turn_running = agy_running_map[nid]
                        else:
                            turn_running = bool(self.agy.is_conversation_running(nid, use_cache=True))
                    else:
                        ext_ad = self.harnesses.get(b["app_kind"])
                        if ext_ad is not None:
                            turn_running = bool(ext_ad.is_session_running(b["native_id"]))
                            writer_locked = bool(ext_ad.is_session_writer_locked(b["native_id"]))
                native_active = turn_running or writer_locked
                bindings_enriched.append(
                    {
                        **b,
                        "is_local_device": is_local_binding,
                        "unsynced_peer_events": unsynced,
                        "sync_state": "in_sync" if unsynced == 0 else "behind",
                        "native_active": native_active,
                        "turn_running": turn_running,
                        "writer_locked": writer_locked,
                    }
                )
            shared_enriched.append(
                {
                    **s,
                    "bindings": bindings_enriched,
                    "lock": lock_info,
                }
            )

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

        extra_sessions: Dict[str, List[Dict[str, Any]]] = {}
        for ext_kind in self.harnesses.extra_kinds():
            ext_ad = self.harnesses.get(ext_kind)
            if ext_ad is None:
                continue
            try:
                rows = ext_ad.list_sessions(workspace_path=workspace_path, query=query, limit=limit)
            except Exception:
                rows = []
            for item in rows:
                item.setdefault("app_kind", ext_kind)
                item["shared_id"] = bound_lookup.get((ext_kind, str(item.get("native_id") or "")))
                item["device_name"] = self.store.device["device_name"]
            extra_sessions[ext_kind] = rows

        devices = self.store.list_peer_devices()
        remote_cfg = self.config.load_remote_config()

        return {
            "shared_sessions": shared_enriched,
            "codex_threads": codex_threads,
            "antigravity_conversations": agy_convs,
            "extra_sessions": extra_sessions,
            "harnesses": self.harnesses.list_specs(),
            "devices": devices,
            "remote": {
                "mode": remote_cfg.mode,
                "hub_url": remote_cfg.hub_url if remote_cfg.mode == "spoke" else "",
                "has_folder_sync": bool(remote_cfg.sync_dir),
                "local_device": self.store.device,
            },
            "auto_sync": self.get_auto_sync_status(),
            "summary": {
                "shared_count": len(shared_enriched),
                "codex_count": len(codex_threads),
                "antigravity_count": len(agy_convs),
                "extra_count": sum(len(v) for v in extra_sessions.values()),
                "harness_count": len(self.harnesses.kinds()),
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
        extra_bindings: Optional[Dict[str, str]] = None,
        app_kind: Optional[str] = None,
        native_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        ext_map: Dict[str, str] = {}
        if extra_bindings:
            for k, v in extra_bindings.items():
                ks = str(k or "").strip().lower()
                vs = str(v or "").strip()
                if not ks or not vs:
                    continue
                if ks == APP_CODEX and not codex_thread_id:
                    codex_thread_id = vs
                elif ks == APP_ANTIGRAVITY and not agy_conversation_id:
                    agy_conversation_id = vs
                else:
                    if not is_valid_harness_kind(ks):
                        raise ValueError(f"Invalid harness kind: {ks}")
                    ext_map[ks] = vs
        if app_kind and native_id:
            ks = str(app_kind).strip().lower()
            vs = str(native_id).strip()
            if ks == APP_CODEX and not codex_thread_id:
                codex_thread_id = vs
            elif ks == APP_ANTIGRAVITY and not agy_conversation_id:
                agy_conversation_id = vs
            elif vs:
                if not is_valid_harness_kind(ks):
                    raise ValueError(f"Invalid harness kind: {ks}")
                ext_map[ks] = vs

        if not codex_thread_id and not agy_conversation_id and not ext_map:
            raise ValueError("Provide at least one session ID to bind (codex_thread_id, agy_conversation_id, or extra_bindings)")

        codex_meta = self.codex.get_thread_meta(codex_thread_id) if codex_thread_id else None
        agy_meta = self.agy.get_conversation_meta(agy_conversation_id) if agy_conversation_id else None
        ext_metas: Dict[str, Optional[Dict[str, Any]]] = {}
        for k, nid in ext_map.items():
            ad = self.harnesses.get(k)
            ext_metas[k] = ad.get_session_meta(nid) if ad is not None else None

        resolved_sid = shared_id
        if not resolved_sid and codex_thread_id:
            b = self.store.find_binding(APP_CODEX, codex_thread_id)
            if b:
                resolved_sid = b["shared_id"]
        if not resolved_sid and agy_conversation_id:
            b = self.store.find_binding(APP_ANTIGRAVITY, agy_conversation_id)
            if b:
                resolved_sid = b["shared_id"]
        if not resolved_sid:
            for k, nid in ext_map.items():
                b = self.store.find_binding(k, nid)
                if b:
                    resolved_sid = b["shared_id"]
                    break

        first_ext_meta = next((m for m in ext_metas.values() if m), None)
        inferred_title = (
            title
            or (agy_meta or {}).get("title")
            or (codex_meta or {}).get("title")
            or (first_ext_meta or {}).get("title")
            or "Shared Session"
        )
        inferred_ws = normalize_workspace_path(
            workspace_path
            or (agy_meta or {}).get("workspace_path")
            or (codex_meta or {}).get("workspace_path")
            or (first_ext_meta or {}).get("workspace_path")
            or ""
        )

        if not resolved_sid or not self.store.get_shared_session(resolved_sid):
            all_metas = [agy_meta, codex_meta, *ext_metas.values()]
            c_cands = [
                int(m.get("created_at_ms") or 0)
                for m in all_metas
                if m and int(m.get("created_at_ms") or 0) > 0
            ]
            u_cands = [
                int(m.get("updated_at_ms") or 0)
                for m in all_metas
                if m and int(m.get("updated_at_ms") or 0) > 0
            ]
            created = self.store.create_shared_session(
                title=inferred_title,
                workspace_path=inferred_ws,
                shared_id=resolved_sid,
                created_at_ms=min(c_cands) if c_cands else None,
                updated_at_ms=max(u_cands) if u_cands else None,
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
        for k, nid in ext_map.items():
            em = ext_metas.get(k) or {}
            spec = get_known_harness_spec(k)
            self.store.bind_native_session(
                shared_id=resolved_sid,
                app_kind=k,
                native_id=nid,
                originator=str(em.get("originator") or (spec.display_name if spec else k)),
                model=str(em.get("model") or ""),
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
            skip_hashes = self.store.get_agy_mirrored_user_hashes(native_id)
            # Exclude user prompts authored by peer apps in O(1) using stored content_hash (zero hydration!)
            skip_hashes.update(self.store.get_peer_user_hashes(shared_id, exclude_app=APP_ANTIGRAVITY))
            events = self.agy.read_conversation_events(
                native_id,
                explicit_transcript_path=explicit_transcript_path,
                skip_user_hashes=skip_hashes,
            )
        else:
            ext_ad = self.harnesses.get(app_kind)
            if ext_ad is None:
                return 0
            events = ext_ad.read_session_events(native_id)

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
                skip_hashes = self.store.get_agy_mirrored_user_hashes(b["native_id"])
                skip_hashes.update(self.store.get_peer_user_hashes(shared_id, exclude_app=APP_ANTIGRAVITY))
                all_events.extend(self.agy.read_conversation_events(b["native_id"], skip_user_hashes=skip_hashes))
            else:
                ext_ad = self.harnesses.get(b["app_kind"])
                if ext_ad is not None:
                    all_events.extend(ext_ad.read_session_events(b["native_id"]))
        self._stamp_local_event_metadata(shared_id, all_events)
        all_events.sort(key=lambda e: (int(e.get("created_at_ms") or 0), str(e.get("dedup_key") or "")))
        inserted, _ = self.store.append_events(shared_id, all_events, advance_origin_binding=True)
        return inserted

    # ------------------------------------------------------------------
    # Dynamic Origin Icon Badges (🟢 Codex / 🟣 Antigravity / 🟢🟣 Both)
    # ------------------------------------------------------------------

    def _canonical_session_timestamps(self, shared_id: str) -> Tuple[int, int]:
        """Return canonical (created_at_ms, updated_at_ms) across events and authentic source metadata."""
        ev_c, ev_u = self.store.get_session_time_bounds(shared_id)
        if ev_c > 0 and ev_u > 0:
            # Verify whether events already exist (hydrate=False keeps this a pure index check)
            has_events = bool(self.store.list_events(shared_id=shared_id, limit=1, hydrate=False))
            if has_events:
                return self.store.sync_session_timestamps(shared_id, ev_c, ev_u)

        # Fallback to authentic local source metadata (skipping empty step_count==0 AGY placeholders)
        my_did = self.store.device["device_id"]
        c_cands: List[int] = [ev_c] if ev_c > 0 else []
        u_cands: List[int] = [ev_u] if ev_u > 0 else []
        for b in self.store.get_bindings_for_shared(shared_id):
            if b.get("device_id") and b["device_id"] != my_did:
                continue
            if b["app_kind"] == APP_CODEX and b.get("originator") != "codex-agy-bridge":
                cm = self.codex.get_thread_meta(b["native_id"])
                if cm:
                    if int(cm.get("created_at_ms") or 0) > 0:
                        c_cands.append(int(cm["created_at_ms"]))
                    if int(cm.get("updated_at_ms") or 0) > 0:
                        u_cands.append(int(cm["updated_at_ms"]))
            elif b["app_kind"] == APP_ANTIGRAVITY:
                am = self.agy.get_conversation_meta(b["native_id"])
                if am and int(am.get("step_count") or 0) > 0:
                    if int(am.get("created_at_ms") or 0) > 0:
                        c_cands.append(int(am["created_at_ms"]))
                    if int(am.get("updated_at_ms") or 0) > 0:
                        u_cands.append(int(am["updated_at_ms"]))
        eff_c = min(c_cands) if c_cands else 0
        eff_u = max(u_cands) if u_cands else eff_c
        return self.store.sync_session_timestamps(shared_id, eff_c, eff_u)

    def _is_agy_conversation_empty(self, conversation_id: str) -> bool:
        """Return True when an Antigravity conversation exists in summaries DB with 0 steps."""
        meta = self.agy.get_conversation_meta(conversation_id)
        return bool(meta is not None and int(meta.get("step_count") or 0) == 0)

    @staticmethod
    def _origin_bucket(contributing_apps: List[str]) -> str:
        present = {str(a) for a in (contributing_apps or []) if a}
        if APP_CODEX in present and APP_ANTIGRAVITY in present:
            return "both"
        if APP_CODEX in present:
            return "codex"
        if APP_ANTIGRAVITY in present:
            return "antigravity"
        return "both"

    def sync_session_title_badges(
        self,
        shared_id: str,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Synchronize native sidebar titles (foreign-only single-glyph badges) & foldable folders.

        - Inside Antigravity: AGY-only -> clean title; Codex-only -> `❖ <title>`; Both -> `⇄ <title>`
        - Inside Codex      : Codex-only -> clean title; AGY-only -> `✦ <title>`; Both -> `⇄ <title>`
          plus automatically organizes synced Codex threads into foldable Codex Desktop sections
          (`❖ Codex`, `✦ Antigravity`, `⇄ Codex + Antigravity`) while preserving user-pinned threads!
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
        base_title = str(sess.get("title") or "")
        neutral_title = format_badged_session_title(base_title, contributing)
        badge = origin_icon_for_apps(contributing)
        bucket = self._origin_bucket(contributing)
        rcfg = self.config.load_remote_config()
        my_did = self.store.device["device_id"]
        updated: List[Dict[str, Any]] = []

        for b in bindings:
            if b.get("device_id") and b["device_id"] != my_did:
                continue
            app_kind = str(b["app_kind"])
            native_id = str(b["native_id"])
            app_title = format_badged_session_title(base_title, contributing, target_app=app_kind)
            cache_key = f"title_badge:{app_kind}:{native_id}"
            prev_applied = self.store.get_meta(cache_key, "")

            if app_kind == APP_ANTIGRAVITY:
                if self.agy.has_ls_credentials and (force or prev_applied != app_title):
                    ok = self.agy.update_conversation_title(native_id, app_title)
                    if ok:
                        self.store.set_meta(cache_key, app_title)
                    updated.append({"app_kind": APP_ANTIGRAVITY, "native_id": native_id, "ok": ok, "title": app_title})
                # Optional: assign to user-configured Antigravity native conversation group
                target_gid = str((rcfg.agy_group_ids or {}).get(bucket) or "").strip()
                if target_gid and self.agy.has_ls_credentials:
                    g_key = f"agy_group:{native_id}"
                    if force or self.store.get_meta(g_key, "") != target_gid:
                        if self.agy.update_conversation_group(native_id, target_gid):
                            self.store.set_meta(g_key, target_gid)
            elif app_kind == APP_CODEX:
                touched_cx = False
                if self.config.codex_bin and (force or prev_applied != app_title):
                    res = self.codex.set_thread_name(native_id, app_title)
                    if res.get("ok"):
                        self.store.set_meta(cache_key, app_title)
                        touched_cx = True
                    updated.append({"app_kind": APP_CODEX, "native_id": native_id, "title": app_title, **res})
                if rcfg.codex_sections_enabled and self.config.codex_bin:
                    sec_key = f"codex_section:{native_id}"
                    if force or self.store.get_meta(sec_key, "") != bucket:
                        sres = self.codex.assign_thread_section(native_id, bucket)
                        if sres.get("ok"):
                            self.store.set_meta(sec_key, bucket)
                            if sres.get("moved"):
                                touched_cx = True
                if touched_cx:
                    # thread/name/set or section move can bump updated_at; re-align canonical timestamps!
                    s_c, s_u = self._canonical_session_timestamps(shared_id)
                    if s_c > 0 or s_u > 0:
                        self.codex.sync_thread_timestamps(native_id, created_at_ms=s_c, updated_at_ms=s_u)
            else:
                ext_ad = self.harnesses.get(app_kind)
                if ext_ad is not None and (force or prev_applied != app_title):
                    tres = ext_ad.set_session_title(native_id, app_title)
                    if tres.get("ok") and not tres.get("skipped"):
                        self.store.set_meta(cache_key, app_title)
                        updated.append({"app_kind": app_kind, "native_id": native_id, "title": app_title, **tres})

        return {
            "ok": True,
            "shared_id": shared_id,
            "contributing_apps": contributing,
            "origin_badge": badge,
            "origin_bucket": bucket,
            "badged_title": neutral_title,
            "updated": updated,
        }

    # ------------------------------------------------------------------
    # Federated Shared Projects (Merge by Folder, Git Repo, OR Same Name)
    # ------------------------------------------------------------------

    def list_projects(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Discover and merge shared projects across Codex, Antigravity, and persisted SharedProjects.

        Merge rules:
        1. Same folder path (normalized workspace_path overlap) -> merged into ONE shared project.
           If Codex and Antigravity give that folder different project names, BOTH names are preserved
           and returned (`codex_name`, `agy_name`, `names_differ=True`, `display_name="{codex} / {agy}"`).
        2. Same project name (case-insensitive) across apps (even with different paths such as
           internal SSD vs external drive or MBP vs Mac mini) -> merged into ONE shared project
           showing that single shared name (`names_differ=False`).
        3. Same Git `repo_fingerprint` -> merged into ONE shared project.
        """
        codex_projects = self.codex.list_projects(limit=200)
        agy_projects = self.agy.list_projects(limit=200)
        codex_threads = self.codex.list_threads(limit=300)
        agy_convs = self.agy.list_conversations(limit=300)
        shared_sessions = self.store.list_shared_sessions(limit=200)
        saved_projects = self.store.list_saved_shared_projects(limit=200)

        bound_lookup: Dict[Tuple[str, str], str] = {}
        for s in shared_sessions:
            for b in s.get("bindings", []):
                bound_lookup[(str(b["app_kind"]), str(b["native_id"]))] = str(s["shared_id"])

        # Build atomic project nodes to cluster via Union-Find
        nodes: List[Dict[str, Any]] = []

        def _add_node(
            app_kind: Optional[str],
            name: str,
            roots: List[str],
            project_id: str = "",
            repo_fp: str = "",
            updated_ms: int = 0,
            saved_codex_name: str = "",
            saved_agy_name: str = "",
            saved_codex_pid: str = "",
            saved_agy_pid: str = "",
            saved_apps: Optional[List[str]] = None,
        ) -> None:
            norm_roots = [normalize_workspace_path(r) for r in roots if normalize_workspace_path(r)]
            clean_name = strip_origin_title_prefix(name).strip()
            if not clean_name and norm_roots:
                clean_name = norm_roots[0].rstrip("/").split("/")[-1]
            if not norm_roots and not clean_name and not repo_fp:
                return
            nodes.append(
                {
                    "app_kind": app_kind,
                    "name": clean_name,
                    "roots": norm_roots,
                    "project_id": project_id,
                    "repo_fp": repo_fp,
                    "updated_ms": int(updated_ms or 0),
                    "saved_codex_name": saved_codex_name,
                    "saved_agy_name": saved_agy_name,
                    "saved_codex_pid": saved_codex_pid,
                    "saved_agy_pid": saved_agy_pid,
                    "saved_apps": list(saved_apps or []),
                }
            )

        for sp in saved_projects:
            _add_node(
                app_kind=None,
                name=sp.get("display_name") or sp.get("codex_name") or sp.get("agy_name") or "",
                roots=sp.get("workspace_paths") or [],
                repo_fp=str(sp.get("repo_fingerprint") or ""),
                updated_ms=int(sp.get("updated_at_ms") or 0),
                saved_codex_name=str(sp.get("codex_name") or ""),
                saved_agy_name=str(sp.get("agy_name") or ""),
                saved_codex_pid=str(sp.get("codex_project_id") or ""),
                saved_agy_pid=str(sp.get("agy_project_id") or ""),
                saved_apps=sp.get("contributing_apps") or [],
            )

        for cp in codex_projects:
            _add_node(
                app_kind=APP_CODEX,
                name=str(cp.get("name") or ""),
                roots=cp.get("roots") or [],
                project_id=str(cp.get("project_id") or ""),
                updated_ms=int(cp.get("updated_at_ms") or 0),
            )

        for ap in agy_projects:
            _add_node(
                app_kind=APP_ANTIGRAVITY,
                name=str(ap.get("name") or ""),
                roots=ap.get("roots") or [],
                project_id=str(ap.get("project_id") or ""),
                updated_ms=int(ap.get("updated_at_ms") or 0),
            )

        # Also ensure workspaces seen only in threads/conversations/shared_sessions appear as nodes
        existing_cx_roots = {r for n in nodes if n["app_kind"] == APP_CODEX for r in n["roots"]}
        for t in codex_threads:
            ws = normalize_workspace_path(t.get("workspace_path"))
            if ws and ws not in existing_cx_roots:
                existing_cx_roots.add(ws)
                _add_node(
                    app_kind=APP_CODEX,
                    name=ws.rstrip("/").split("/")[-1],
                    roots=[ws],
                    updated_ms=int(t.get("updated_at_ms") or 0),
                )

        existing_ag_roots = {r for n in nodes if n["app_kind"] == APP_ANTIGRAVITY for r in n["roots"]}
        for c in agy_convs:
            ws = normalize_workspace_path(c.get("workspace_path"))
            if ws and ws not in existing_ag_roots:
                existing_ag_roots.add(ws)
                pid = str(c.get("project_id") or "")
                _add_node(
                    app_kind=APP_ANTIGRAVITY,
                    name=ws.rstrip("/").split("/")[-1],
                    roots=[ws],
                    project_id="" if pid == "outside-of-project" else pid,
                    updated_ms=int(c.get("updated_at_ms") or 0),
                )

        for s in shared_sessions:
            ws = normalize_workspace_path(s.get("workspace_path"))
            fp = str(s.get("repo_fingerprint") or "")
            if ws or fp:
                _add_node(
                    app_kind=None,
                    name=ws.rstrip("/").split("/")[-1] if ws else "",
                    roots=[ws] if ws else [],
                    repo_fp=fp,
                    updated_ms=int(s.get("updated_at_ms") or 0),
                    saved_apps=s.get("contributing_apps") or [],
                )

        if not nodes:
            return []

        # Union-Find merging by: (1) exact folder path, (2) repo_fingerprint, (3) case-insensitive project name
        parent = list(range(len(nodes)))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        by_root: Dict[str, int] = {}
        by_fp: Dict[str, int] = {}
        by_name: Dict[str, int] = {}

        # Optional fast git fingerprint lookup only when a root exists on disk
        git_fp_cache: Dict[str, str] = {}
        for idx, n in enumerate(nodes):
            fp = n["repo_fp"]
            if not fp:
                for r in n["roots"]:
                    if r not in git_fp_cache:
                        git_fp_cache[r] = detect_git_context(r).get("repo_fingerprint", "")
                    if git_fp_cache[r]:
                        fp = git_fp_cache[r]
                        n["repo_fp"] = fp
                        break

            for r in n["roots"]:
                if r in by_root:
                    union(idx, by_root[r])
                else:
                    by_root[r] = idx

            if fp:
                if fp in by_fp:
                    union(idx, by_fp[fp])
                else:
                    by_fp[fp] = idx

            # Merge by matching name across apps (using codex_name / agy_name / name)
            candidate_names = [
                nm.strip().lower()
                for nm in (n["name"], n["saved_codex_name"], n["saved_agy_name"])
                if nm and nm.strip() and nm.strip().lower() not in ("downloads", "desktop", "documents")
            ]
            for nm_key in candidate_names:
                if nm_key in by_name:
                    union(idx, by_name[nm_key])
                else:
                    by_name[nm_key] = idx

        clusters: Dict[int, List[Dict[str, Any]]] = {}
        for idx, n in enumerate(nodes):
            clusters.setdefault(find(idx), []).append(n)

        # Pre-index sessions/threads/convs by normalized workspace path for O(1) aggregation
        cx_by_ws: Dict[str, List[Dict[str, Any]]] = {}
        for t in codex_threads:
            ws = normalize_workspace_path(t.get("workspace_path"))
            if ws:
                cx_by_ws.setdefault(ws, []).append(t)

        ag_by_ws: Dict[str, List[Dict[str, Any]]] = {}
        for c in agy_convs:
            ws = normalize_workspace_path(c.get("workspace_path"))
            if ws:
                ag_by_ws.setdefault(ws, []).append(c)

        sh_by_ws: Dict[str, List[Dict[str, Any]]] = {}
        sh_by_fp: Dict[str, List[Dict[str, Any]]] = {}
        for s in shared_sessions:
            ws = normalize_workspace_path(s.get("workspace_path"))
            if ws:
                sh_by_ws.setdefault(ws, []).append(s)
            fp = str(s.get("repo_fingerprint") or "")
            if fp:
                sh_by_fp.setdefault(fp, []).append(s)

        merged_projects: List[Dict[str, Any]] = []
        for group in clusters.values():
            all_roots: List[str] = []
            codex_roots: List[str] = []
            agy_roots: List[str] = []
            codex_name = ""
            agy_name = ""
            codex_pid = ""
            agy_pid = ""
            repo_fp = ""
            latest_ms = 0
            apps_present: set[str] = set()

            # Sort nodes by recency so most recent explicit names/IDs win
            group_sorted = sorted(group, key=lambda x: x["updated_ms"], reverse=True)
            for n in group_sorted:
                latest_ms = max(latest_ms, n["updated_ms"])
                if n["repo_fp"] and not repo_fp:
                    repo_fp = n["repo_fp"]
                for r in n["roots"]:
                    if r not in all_roots:
                        all_roots.append(r)
                if n["app_kind"] == APP_CODEX:
                    apps_present.add(APP_CODEX)
                    if n["name"] and not codex_name:
                        codex_name = n["name"]
                    if n["project_id"] and not codex_pid:
                        codex_pid = n["project_id"]
                    for r in n["roots"]:
                        if r not in codex_roots:
                            codex_roots.append(r)
                elif n["app_kind"] == APP_ANTIGRAVITY:
                    apps_present.add(APP_ANTIGRAVITY)
                    if n["name"] and not agy_name:
                        agy_name = n["name"]
                    if n["project_id"] and not agy_pid:
                        agy_pid = n["project_id"]
                    for r in n["roots"]:
                        if r not in agy_roots:
                            agy_roots.append(r)
                else:
                    for a in n["saved_apps"]:
                        apps_present.add(a)
                    if n["saved_codex_name"] and not codex_name:
                        codex_name = n["saved_codex_name"]
                    if n["saved_agy_name"] and not agy_name:
                        agy_name = n["saved_agy_name"]
                    if n["saved_codex_pid"] and not codex_pid:
                        codex_pid = n["saved_codex_pid"]
                    if n["saved_agy_pid"] and not agy_pid:
                        agy_pid = n["saved_agy_pid"]

            # Count deduplicated threads, conversations, and shared sessions across ALL merged roots
            cx_seen: Dict[str, Dict[str, Any]] = {}
            ag_seen: Dict[str, Dict[str, Any]] = {}
            sh_seen: Dict[str, Dict[str, Any]] = {}
            for r in all_roots:
                for t in cx_by_ws.get(r, []):
                    cx_seen[t["native_id"]] = t
                for c in ag_by_ws.get(r, []):
                    ag_seen[c["native_id"]] = c
                for s in sh_by_ws.get(r, []):
                    sh_seen[s["shared_id"]] = s
            if repo_fp:
                for s in sh_by_fp.get(repo_fp, []):
                    sh_seen[s["shared_id"]] = s

            for t in cx_seen.values():
                latest_ms = max(latest_ms, int(t.get("updated_at_ms") or 0))
                apps_present.add(APP_CODEX)
            for c in ag_seen.values():
                latest_ms = max(latest_ms, int(c.get("updated_at_ms") or 0))
                apps_present.add(APP_ANTIGRAVITY)
                if c.get("project_id") and c["project_id"] != "outside-of-project" and not agy_pid:
                    agy_pid = str(c["project_id"])
            for s in sh_seen.values():
                latest_ms = max(latest_ms, int(s.get("updated_at_ms") or 0))
                for a in s.get("contributing_apps") or []:
                    apps_present.add(a)

            cx_unbound = sum(1 for tid in cx_seen if (APP_CODEX, tid) not in bound_lookup)
            ag_unbound = sum(1 for cid in ag_seen if (APP_ANTIGRAVITY, cid) not in bound_lookup)

            # Display name rule requested by user:
            # - Same name -> show single shared name
            # - Same folder/repo with different Codex vs AGY names -> display BOTH distinctly!
            if codex_name and agy_name and codex_name.strip().lower() != agy_name.strip().lower():
                names_differ = True
                display_name = f"{codex_name} / {agy_name}"
            else:
                names_differ = False
                display_name = codex_name or agy_name or (all_roots[0].rstrip("/").split("/")[-1] if all_roots else "Project")

            primary_ws = all_roots[0] if all_roots else ""
            # Deterministic stable key for cross-device project sharing
            if repo_fp:
                pkey = f"repo:{repo_fp}"
            elif display_name:
                pkey = f"name:{(codex_name or agy_name or display_name).strip().lower()}"
            else:
                pkey = f"path:{primary_ws}"

            contributing = [a for a in (APP_CODEX, APP_ANTIGRAVITY) if a in apps_present]
            merged_projects.append(
                {
                    "project_key": pkey,
                    "name": display_name,
                    "display_name": display_name,
                    "codex_name": codex_name,
                    "agy_name": agy_name,
                    "names_differ": names_differ,
                    "workspace_path": primary_ws,
                    "workspace_paths": all_roots,
                    "codex_roots": codex_roots,
                    "agy_roots": agy_roots,
                    "codex_project_id": codex_pid,
                    "agy_project_id": agy_pid,
                    "repo_fingerprint": repo_fp,
                    "contributing_apps": contributing,
                    "origin_badge": origin_icon_for_apps(contributing),
                    "codex_count": len(cx_seen),
                    "codex_unbound": cx_unbound,
                    "antigravity_count": len(ag_seen),
                    "antigravity_unbound": ag_unbound,
                    "shared_count": len(sh_seen),
                    "latest_updated_ms": latest_ms,
                }
            )

        merged_projects.sort(key=lambda item: item["latest_updated_ms"], reverse=True)
        return merged_projects[:limit]

    def _find_merged_project(self, workspace_or_key: str) -> Optional[Dict[str, Any]]:
        query = (workspace_or_key or "").strip()
        if not query:
            return None
        norm_q = normalize_workspace_path(query)
        q_low = query.lower()
        for p in self.list_projects(limit=200):
            if p["project_key"] == query or p["project_key"].lower() == q_low:
                return p
            if norm_q and norm_q in (p.get("workspace_paths") or []):
                return p
            if q_low in {
                p["display_name"].lower(),
                (p.get("codex_name") or "").lower(),
                (p.get("agy_name") or "").lower(),
            }:
                return p
        return None

    def _create_agy_peer_conversation(
        self,
        shared_id: str,
        title: str,
        project_id: str,
        workspace_path: str,
        events: List[Dict[str, Any]],
        tags: List[str],
        hydrate: bool = True,
    ) -> Dict[str, Any]:
        """Create a peer Antigravity conversation and optionally hydrate it atomically in multi-turn chat format.

        When `hydrate=True` and `events` is non-empty (and LS credentials are present):
        registers a short-lived hash-keyed mirror push in `bridge.sqlite` and passes Turn 1's
        EXACT clean user message as `CreateConversation.prompt`. `PreInvocation` intercepts it
        silently (<15ms, 0 LLM tokens) and injects alternating User <-> Assistant bubbles,
        so the conversation opens immediately in native multi-turn chat format with ZERO
        visible sync markers and ZERO duplicate round-trips!
        """
        if hydrate and events and self.agy.has_ls_credentials:
            # If history truncation sliced an earlier turn leaving leading non-user fragments,
            # align the hydrated window to the first real user message so Step 0 is ALWAYS a real user turn!
            first_u_idx = next((i for i, e in enumerate(events) if str(e.get("role") or "") == "user"), None)
            hydrate_events = events[first_u_idx:] if (first_u_idx is not None and first_u_idx > 0) else events
            trigger, skip_first_user = build_agy_clean_turn1_trigger(shared_id, hydrate_events)
            thash = hash_user_text(trigger)
            self.store.register_pending_agy_push_by_hash(
                text_hash=thash,
                shared_id=shared_id,
                skip_first_user=skip_first_user,
            )
            created_ag = self.agy.create_conversation(
                title=title,
                prompt_text=trigger,
                project_id=project_id,
                workspace_path=workspace_path,
                tags=tags,
            )
            if created_ag.get("ok") and created_ag.get("conversation_id"):
                cid = str(created_ag["conversation_id"])
                self.store.record_agy_mirrored_user_hashes(cid, [thash])
                wres = self.agy.wait_until_hydrated(cid, timeout_sec=4.5)
                self.store.bind_native_session(
                    shared_id=shared_id,
                    app_kind=APP_ANTIGRAVITY,
                    native_id=cid,
                    originator="Antigravity App",
                    synced_seq=events[-1]["seq"],
                )
                self.store.set_meta(f"title_badge:{APP_ANTIGRAVITY}:{cid}", title)
                return {**created_ag, "hydrated": bool(wres.get("ok")), "wait": wres}
            self.store.consume_pending_agy_push_by_hash(thash)
            return created_ag

        created_ag = self.agy.create_conversation(
            title=title,
            prompt_text="",
            project_id=project_id,
            workspace_path=workspace_path,
            tags=tags,
        )
        if created_ag.get("ok") and created_ag.get("conversation_id"):
            cid = str(created_ag["conversation_id"])
            self.store.bind_native_session(
                shared_id=shared_id,
                app_kind=APP_ANTIGRAVITY,
                native_id=cid,
                originator="Antigravity App",
                synced_seq=0,
            )
            self.store.set_meta(f"title_badge:{APP_ANTIGRAVITY}:{cid}", title)
        return {**created_ag, "hydrated": False}

    def sync_project(
        self,
        workspace_path: str = "",
        direction: str = "both",
        limit: int = 20,
        push_agy: Optional[bool] = None,
        dry_run: bool = False,
        project_id: str = "",
        project_key: str = "",
        since_ms: int = 0,
        require_agy_project: bool = False,
    ) -> Dict[str, Any]:
        """Share and synchronize all conversations under a merged project across Codex & Antigravity.

        Accepts either a `workspace_path`, a `project_key`, or a project display name.
        When multiple local folders belong to the same merged project (same name or same Git repo),
        syncs conversations across ALL linked roots, ensures the Codex Project exists via
        `project/create`, creates idle zero-token Antigravity chats in the matching `projectId`,
        and persists the shared project record for cross-device sync.
        """
        if direction not in ("both", "to_codex", "to_antigravity"):
            return {"ok": False, "error": f"Invalid direction: {direction}"}

        merged = self._find_merged_project(project_key or workspace_path)
        norm_ws = normalize_workspace_path(workspace_path) if workspace_path else ""
        if merged:
            all_roots = list(merged.get("workspace_paths") or [])
            if norm_ws and norm_ws not in all_roots:
                all_roots.insert(0, norm_ws)
            primary_ws = norm_ws or merged.get("workspace_path") or (all_roots[0] if all_roots else "")
            resolved_pid = (project_id or "").strip() or str(merged.get("agy_project_id") or "")
            codex_pid = str(merged.get("codex_project_id") or "")
            proj_display_name = str(merged.get("display_name") or "")
            proj_codex_name = str(merged.get("codex_name") or merged.get("agy_name") or proj_display_name)
            proj_agy_name = str(merged.get("agy_name") or merged.get("codex_name") or proj_display_name)
            repo_fp = str(merged.get("repo_fingerprint") or "")
            pkey = str(merged.get("project_key") or "")
        else:
            if not norm_ws:
                return {"ok": False, "error": "workspace_path or project_key is required"}
            all_roots = [norm_ws]
            primary_ws = norm_ws
            resolved_pid = (project_id or "").strip()
            codex_pid = ""
            proj_display_name = norm_ws.rstrip("/").split("/")[-1]
            proj_codex_name = proj_display_name
            proj_agy_name = proj_display_name
            repo_fp = detect_git_context(norm_ws).get("repo_fingerprint", "")
            pkey = f"repo:{repo_fp}" if repo_fp else f"name:{proj_display_name.lower()}"

        if not resolved_pid:
            for r in all_roots:
                resolved_pid = self.agy.resolve_project_id(r)
                if resolved_pid:
                    break

        # Gather deduplicated Codex threads, Antigravity conversations, and SharedSessions across ALL merged roots
        cx_map: Dict[str, Dict[str, Any]] = {}
        ag_map: Dict[str, Dict[str, Any]] = {}
        sh_map: Dict[str, Dict[str, Any]] = {}
        for r in all_roots:
            for t in self.codex.list_threads(workspace_path=r, limit=limit):
                cx_map[t["native_id"]] = t
            for c in self.agy.list_conversations(workspace_path=r, limit=limit):
                ag_map[c["native_id"]] = c
            for s in self.store.list_shared_sessions(workspace_path=r, limit=max(limit * 2, 50)):
                sh_map[s["shared_id"]] = s
        if repo_fp:
            for s in self.store.list_shared_sessions(repo_fingerprint=repo_fp, limit=max(limit * 2, 50)):
                sh_map[s["shared_id"]] = s

        codex_threads = sorted(cx_map.values(), key=lambda x: int(x.get("updated_at_ms") or 0), reverse=True)[:limit]
        agy_convs = sorted(ag_map.values(), key=lambda x: int(x.get("updated_at_ms") or 0), reverse=True)[:limit]
        # Sort ASC (oldest first -> newest last) when creating/hydrating peer chats so both
        # Antigravity and Codex preserve authentic chronological sidebar ordering!
        shared_list = sorted(
            sh_map.values(),
            key=lambda s: int(self._canonical_session_timestamps(str(s["shared_id"]))[1] or s.get("updated_at_ms") or 0),
        )
        my_did = self.store.device["device_id"]
        effective_push_agy = self.config.agy_live_push if push_agy is None else bool(push_agy)

        unbound_agy = sorted(
            [
                c for c in agy_convs
                if not self.store.find_binding(APP_ANTIGRAVITY, c["native_id"])
                and (since_ms <= 0 or int(c.get("updated_at_ms") or 0) >= since_ms)
            ],
            key=lambda x: int(x.get("updated_at_ms") or x.get("created_at_ms") or 0),
        )
        unbound_codex = sorted(
            [
                t for t in codex_threads
                if not self.store.find_binding(APP_CODEX, t["native_id"])
                and (since_ms <= 0 or int(t.get("updated_at_ms") or 0) >= since_ms)
            ],
            key=lambda x: int(x.get("updated_at_ms") or x.get("created_at_ms") or 0),
        )

        # Title-based lookup of unbound native chats in this project to prevent duplicate creations
        unbound_agy_by_title: Dict[str, Dict[str, Any]] = {}
        for c in unbound_agy:
            k = strip_origin_title_prefix(str(c.get("title") or "")).strip().lower()
            if k and k not in unbound_agy_by_title:
                unbound_agy_by_title[k] = c
        unbound_codex_by_title: Dict[str, Dict[str, Any]] = {}
        for t in unbound_codex:
            k = strip_origin_title_prefix(str(t.get("title") or "")).strip().lower()
            if k and k not in unbound_codex_by_title:
                unbound_codex_by_title[k] = t

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "project_key": pkey,
                "display_name": proj_display_name,
                "codex_name": (merged or {}).get("codex_name", ""),
                "agy_name": (merged or {}).get("agy_name", ""),
                "names_differ": bool((merged or {}).get("names_differ")),
                "workspace_path": primary_ws,
                "workspace_paths": all_roots,
                "resolved_project_id": resolved_pid,
                "codex_project_id": codex_pid,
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
                        "planned_title": format_badged_session_title(c["title"], [APP_ANTIGRAVITY], target_app=APP_CODEX),
                    }
                    for c in (unbound_agy if direction in ("both", "to_codex") else [])
                ],
                "to_mirror_to_antigravity": [
                    {
                        "codex_id": t["native_id"],
                        "title": t["title"],
                        "planned_title": format_badged_session_title(t["title"], [APP_CODEX], target_app=APP_ANTIGRAVITY),
                    }
                    for t in (unbound_codex if direction in ("both", "to_antigravity") else [])
                ],
            }

        # Ensure a real Codex Project exists when syncing into Codex
        if direction in ("both", "to_codex") and not codex_pid and primary_ws and self.config.codex_bin:
            ensured = self.codex.ensure_project(proj_codex_name or proj_display_name, all_roots)
            if ensured.get("ok") and ensured.get("project_id"):
                codex_pid = str(ensured["project_id"])

        refreshed_shared: List[Dict[str, Any]] = []
        synced_to_codex: List[Dict[str, Any]] = []
        synced_to_antigravity: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []

        # 1. Refresh already-shared sessions in this project (fill missing peer side + mirror + re-badge!)
        for s in shared_list:
            sid = str(s["shared_id"])
            self.harvest_all_bindings(sid)
            s_fresh = self.store.get_shared_session(sid) or s
            s_ws = normalize_workspace_path(s_fresh.get("workspace_path")) or primary_ws
            local_bindings = [
                b for b in s_fresh.get("bindings", [])
                if not b.get("device_id") or b["device_id"] == my_did
            ]
            has_local_cx = any(b["app_kind"] == APP_CODEX for b in local_bindings)
            has_local_ag = any(b["app_kind"] == APP_ANTIGRAVITY for b in local_bindings)
            contributing = self.store.get_contributing_apps(sid)
            badged_title_cx = format_badged_session_title(str(s_fresh.get("title") or ""), contributing, target_app=APP_CODEX)
            badged_title_ag = format_badged_session_title(str(s_fresh.get("title") or ""), contributing, target_app=APP_ANTIGRAVITY)

            if not has_local_cx and direction in ("both", "to_codex"):
                all_ev = self.store.list_events(shared_id=sid, limit=500, causal_order=True)
                s_c, s_u = self._canonical_session_timestamps(sid)
                created_cx = self.codex.create_thread_with_context(
                    cwd=s_ws,
                    title=badged_title_cx,
                    mirror_events=all_ev if self.config.mirror_codex_native else None,
                    shared_id=sid,
                    project_id=codex_pid or None,
                    session_created_ms=s_c,
                    session_updated_ms=s_u,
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
                    self.store.set_meta(f"title_badge:{APP_CODEX}:{tid}", badged_title_cx)
                elif created_cx.get("error"):
                    errors.append({"shared_id": sid, "step": "create_missing_codex", "error": created_cx["error"]})

            if not has_local_ag and direction in ("both", "to_antigravity") and (resolved_pid or not require_agy_project):
                all_ev = self.store.list_events(shared_id=sid, limit=500, causal_order=True)
                created_ag = self._create_agy_peer_conversation(
                    shared_id=sid,
                    title=badged_title_ag,
                    project_id=resolved_pid,
                    workspace_path=s_ws,
                    events=all_ev,
                    tags=["codex-agy-bridge", f"shared:{sid[:8]}"],
                    hydrate=effective_push_agy,
                )
                if not (created_ag.get("ok") and created_ag.get("conversation_id")) and created_ag.get("error"):
                    errors.append({"shared_id": sid, "step": "create_missing_agy", "error": created_ag["error"]})

            try:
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
            except Exception as exc:
                errors.append({"shared_id": sid, "step": "refresh_shared", "error": str(exc)})

        # 2. Mirror unbound Antigravity conversations -> Codex (oldest first -> newest last, deduped by title!)
        if direction in ("both", "to_codex"):
            for c in unbound_agy:
                cid = str(c["native_id"])
                if self.store.find_binding(APP_ANTIGRAVITY, cid):
                    continue
                c_ws = normalize_workspace_path(c.get("workspace_path")) or primary_ws
                base_title = strip_origin_title_prefix(str(c.get("title") or "")) or f"Chat {short_id(cid)}"
                tkey = base_title.strip().lower()
                # If an unbound Codex thread with the exact same stripped title already exists in this project, pair instead of duplicating!
                existing_cx = unbound_codex_by_title.get(tkey)
                if existing_cx and not self.store.find_binding(APP_CODEX, existing_cx["native_id"]):
                    self.bind_sessions(
                        codex_thread_id=existing_cx["native_id"],
                        agy_conversation_id=cid,
                        title=base_title,
                        workspace_path=c_ws,
                    )
                    continue
                bound = self.bind_sessions(
                    agy_conversation_id=cid,
                    title=base_title,
                    workspace_path=c_ws,
                )
                sid = str(bound["shared_id"])
                all_ev = self.store.list_events(shared_id=sid, limit=500, causal_order=True)
                s_c, s_u = self._canonical_session_timestamps(sid)
                if s_c <= 0:
                    s_c = int(c.get("created_at_ms") or c.get("updated_at_ms") or 0)
                if s_u <= 0:
                    s_u = int(c.get("updated_at_ms") or s_c)
                contributing = self.store.get_contributing_apps(sid) or [APP_ANTIGRAVITY]
                badged_title = format_badged_session_title(base_title, contributing, target_app=APP_CODEX)

                created_cx = self.codex.create_thread_with_context(
                    cwd=c_ws,
                    title=badged_title,
                    mirror_events=all_ev if self.config.mirror_codex_native else None,
                    shared_id=sid,
                    project_id=codex_pid or None,
                    session_created_ms=s_c,
                    session_updated_ms=s_u,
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
                            "updated_at_ms": s_u,
                        }
                    )
                else:
                    errors.append(
                        {"agy_id": cid, "shared_id": sid, "step": "to_codex", "error": created_cx.get("error")}
                    )

        # 3. Mirror unbound Codex threads -> Antigravity (oldest first -> newest last, atomic multi-turn chat format!)
        if direction in ("both", "to_antigravity") and (resolved_pid or not require_agy_project):
            for t in unbound_codex:
                tid = str(t["native_id"])
                if self.store.find_binding(APP_CODEX, tid):
                    continue
                t_ws = normalize_workspace_path(t.get("workspace_path")) or primary_ws
                base_title = strip_origin_title_prefix(str(t.get("title") or "")) or f"Thread {short_id(tid)}"
                tkey = base_title.strip().lower()
                # If an unbound Antigravity chat with the exact same stripped title already exists in this project, pair instead of duplicating!
                existing_ag = unbound_agy_by_title.get(tkey)
                if existing_ag and not self.store.find_binding(APP_ANTIGRAVITY, existing_ag["native_id"]):
                    self.bind_sessions(
                        codex_thread_id=tid,
                        agy_conversation_id=existing_ag["native_id"],
                        title=base_title,
                        workspace_path=t_ws,
                    )
                    continue
                bound = self.bind_sessions(
                    codex_thread_id=tid,
                    title=base_title,
                    workspace_path=t_ws,
                )
                sid = str(bound["shared_id"])
                all_ev = self.store.list_events(shared_id=sid, limit=500, causal_order=True)
                _, s_u = self._canonical_session_timestamps(sid)
                contributing = self.store.get_contributing_apps(sid) or [APP_CODEX]
                badged_title = format_badged_session_title(base_title, contributing, target_app=APP_ANTIGRAVITY)

                created_ag = self._create_agy_peer_conversation(
                    shared_id=sid,
                    title=badged_title,
                    project_id=resolved_pid,
                    workspace_path=t_ws,
                    events=all_ev,
                    tags=["codex-agy-bridge", f"shared:{sid[:8]}", "origin:codex"],
                    hydrate=effective_push_agy,
                )
                if created_ag.get("ok") and created_ag.get("conversation_id"):
                    cid = str(created_ag["conversation_id"])
                    self.sync_session_title_badges(sid, force=True)
                    synced_to_antigravity.append(
                        {
                            "shared_id": sid,
                            "codex_id": tid,
                            "agy_id": cid,
                            "origin_badge": origin_icon_for_apps(contributing),
                            "title": badged_title,
                            "events": len(all_ev),
                            "project_id": resolved_pid,
                            "hydrated": bool(created_ag.get("hydrated")),
                            "updated_at_ms": s_u,
                        }
                    )
                else:
                    errors.append(
                        {"codex_id": tid, "shared_id": sid, "step": "to_antigravity", "error": created_ag.get("error")}
                    )

        # Persist merged shared project for cross-device sharing (MBP <-> Mac mini)
        apps_after = set((merged or {}).get("contributing_apps") or [])
        if codex_pid or synced_to_codex or codex_threads:
            apps_after.add(APP_CODEX)
        if resolved_pid or synced_to_antigravity or agy_convs:
            apps_after.add(APP_ANTIGRAVITY)
        saved_proj = self.store.upsert_shared_project(
            {
                "project_key": pkey,
                "display_name": proj_display_name,
                "codex_name": proj_codex_name,
                "agy_name": proj_agy_name,
                "codex_project_id": codex_pid,
                "agy_project_id": resolved_pid,
                "workspace_paths": all_roots,
                "repo_fingerprint": repo_fp,
                "contributing_apps": [a for a in (APP_CODEX, APP_ANTIGRAVITY) if a in apps_after],
            }
        )

        self._trigger_remote_sync(auto_mirror=False)
        return {
            "ok": len(errors) == 0 or bool(synced_to_codex or synced_to_antigravity or refreshed_shared),
            "project": saved_proj,
            "workspace_path": primary_ws,
            "workspace_paths": all_roots,
            "resolved_project_id": resolved_pid,
            "codex_project_id": codex_pid,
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
    # Hands-Free Auto-Sync (Automatic Continuous Project & Session Sync)
    # ------------------------------------------------------------------

    def get_auto_sync_status(self, running: bool = False) -> Dict[str, Any]:
        rcfg = self.config.load_remote_config()
        last_raw = self.store.get_meta("auto_sync_last_state", "")
        last_state: Dict[str, Any] = {}
        if last_raw:
            try:
                loaded = json.loads(last_raw)
                if isinstance(loaded, dict):
                    last_state = loaded
            except json.JSONDecodeError:
                pass
        return {
            "enabled": self.config.auto_sync_enabled,
            "running": running,
            "interval_sec": rcfg.auto_sync_interval_sec,
            "max_projects": rcfg.auto_sync_max_projects,
            "max_per_project": rcfg.auto_sync_max_per_project,
            "agy_live_push_mode": self.config.agy_live_push_mode,
            "last_run_ms": int(last_state.get("last_run_ms") or 0),
            "last_summary": last_state.get("summary") or {},
        }

    def configure_auto_sync(
        self,
        enabled: Optional[bool] = None,
        interval_sec: Optional[float] = None,
        max_projects: Optional[int] = None,
        max_per_project: Optional[int] = None,
        agy_live_push_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        rcfg = self.config.load_remote_config()
        if enabled is not None:
            rcfg.auto_sync = bool(enabled)
            self.config.auto_sync_override = None
        if interval_sec is not None:
            rcfg.auto_sync_interval_sec = max(5.0, float(interval_sec))
        if max_projects is not None:
            rcfg.auto_sync_max_projects = max(1, min(100, int(max_projects)))
        if max_per_project is not None:
            rcfg.auto_sync_max_per_project = max(1, min(100, int(max_per_project)))
        if agy_live_push_mode is not None:
            mode = str(agy_live_push_mode).strip().lower()
            if mode in ("initial_only", "always", "off"):
                rcfg.agy_live_push_mode = mode
                rcfg.agy_live_push = mode != "off"
                self.config.agy_live_push_override = None
        self.config.save_remote_config(rcfg)
        return self.get_auto_sync_status()

    def run_auto_sync_pass(
        self,
        max_projects: Optional[int] = None,
        max_per_project: Optional[int] = None,
        push_agy: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Run one idempotent, zero-token auto-sync sweep across all active projects & sessions.

        When Auto-Sync is enabled, this runs automatically in the background daemon:
        1. Pulls remote multi-device snapshots (if Hub/Folder sync configured).
        2. Persists all merged shared projects (same folder / same Git repo / same name).
        3. Syncs any active project that has unbound Codex/Antigravity conversations or behind sessions.
        4. Mirrors pending turns natively and updates dynamic `[Codex]` / `[AGY]` / `[Codex·AGY]` badges.
        """
        if not self._auto_sync_lock.acquire(blocking=False):
            return {"ok": True, "skipped": True, "reason": "auto-sync already running"}
        try:
            rcfg = self.config.load_remote_config()
            proj_cap = int(max_projects or rcfg.auto_sync_max_projects or 12)
            per_proj_cap = int(max_per_project or rcfg.auto_sync_max_per_project or 15)

            remote_res = self._trigger_remote_sync(auto_mirror=False)
            projects = self.list_projects(limit=max(proj_cap * 2, 30))

            projects_synced = 0
            total_to_codex = 0
            total_to_agy = 0
            total_refreshed = 0
            total_errors = 0

            synced_project_budget = 0
            for p in projects:
                if synced_project_budget >= proj_cap:
                    break
                roots = p.get("workspace_paths") or ([p["workspace_path"]] if p.get("workspace_path") else [])
                # Only auto-sync projects that exist on this machine's disk or already have shared sessions
                has_local_root = any(r and os.path.isdir(r) for r in roots)
                if not has_local_root and int(p.get("shared_count") or 0) == 0:
                    continue

                # Always persist merged project metadata so both apps & devices share it
                self.store.upsert_shared_project(
                    {
                        "project_key": p["project_key"],
                        "display_name": p["display_name"],
                        "codex_name": p.get("codex_name", ""),
                        "agy_name": p.get("agy_name", ""),
                        "codex_project_id": p.get("codex_project_id", ""),
                        "agy_project_id": p.get("agy_project_id", ""),
                        "workspace_paths": roots,
                        "repo_fingerprint": p.get("repo_fingerprint", ""),
                        "contributing_apps": p.get("contributing_apps") or [],
                    }
                )

                # When auto_sync_only_shared_projects=True (default), skip single-app projects that
                # have no counterpart in the other app yet so Auto-Sync never dumps Codex-only
                # projects into Antigravity's default fallback project.
                contrib_apps = set(p.get("contributing_apps") or [])
                has_both_apps = (APP_CODEX in contrib_apps and APP_ANTIGRAVITY in contrib_apps) or (
                    bool(p.get("codex_project_id")) and bool(p.get("agy_project_id"))
                )
                if rcfg.auto_sync_only_shared_projects and not has_both_apps and int(p.get("shared_count") or 0) == 0:
                    continue

                needs_work = (
                    int(p.get("codex_unbound") or 0) > 0
                    or int(p.get("antigravity_unbound") or 0) > 0
                    or int(p.get("shared_count") or 0) > 0
                )
                if not needs_work:
                    continue

                synced_project_budget += 1
                # Background Auto-Sync keeps ALL already-shared sessions synced, and only creates
                # new peer chats for recent conversations (default last 24h) so it never floods
                # sidebars with months-old historical conversations. (Manual sync_project has since_ms=0.)
                recent_hours = float(rcfg.auto_sync_recent_hours)
                since_ms = int(now_ms() - recent_hours * 3600 * 1000) if recent_hours > 0 else 0
                try:
                    sres = self.sync_project(
                        project_key=p["project_key"],
                        workspace_path=p.get("workspace_path") or "",
                        direction="both",
                        limit=per_proj_cap,
                        push_agy=push_agy,
                        since_ms=since_ms,
                        require_agy_project=rcfg.auto_sync_only_shared_projects,
                    )
                    sm = sres.get("summary") or {}
                    to_cx = int(sm.get("to_codex") or 0)
                    to_ag = int(sm.get("to_antigravity") or 0)
                    ref = int(sm.get("refreshed") or 0)
                    errs = int(sm.get("errors") or 0)
                    if to_cx > 0 or to_ag > 0 or ref > 0:
                        projects_synced += 1
                    total_to_codex += to_cx
                    total_to_agy += to_ag
                    total_refreshed += ref
                    total_errors += errs
                except Exception:
                    total_errors += 1

            try:
                mirror_res = self.mirror_all_pending_local_peers(force_agy_push=push_agy)
            except Exception:
                mirror_res = {"results": []}
                total_errors += 1
            for s in self.store.list_shared_sessions(limit=100):
                try:
                    self.sync_session_title_badges(s["shared_id"])
                except Exception:
                    total_errors += 1

            try:
                q_drain = self.drain_pending_queue()
                drained_cnt = int(q_drain.get("dispatched_count") or 0)
            except Exception:
                drained_cnt = 0

            ts = now_ms()
            summary = {
                "projects_checked": synced_project_budget,
                "projects_synced": projects_synced,
                "to_codex": total_to_codex,
                "to_antigravity": total_to_agy,
                "refreshed": total_refreshed,
                "mirrored_sessions": len(mirror_res.get("results") or []),
                "queue_dispatched": drained_cnt,
                "errors": total_errors,
            }
            self.store.set_meta(
                "auto_sync_last_state",
                json.dumps({"last_run_ms": ts, "summary": summary}, ensure_ascii=False),
            )
            return {
                "ok": True,
                "last_run_ms": ts,
                "summary": summary,
                "remote": remote_res,
            }
        finally:
            self._auto_sync_lock.release()

    # ------------------------------------------------------------------
    # Session Archiving, Deletion & Batch Tidy / Cleanup
    # ------------------------------------------------------------------

    def archive_session(
        self,
        shared_id: Optional[str] = None,
        app_kind: Optional[str] = None,
        native_id: Optional[str] = None,
        archived: bool = True,
    ) -> Dict[str, Any]:
        """Reversibly archive a shared session (across both apps) or a standalone conversation."""
        sid = (shared_id or "").strip()
        if not sid and app_kind and native_id:
            b = self.store.find_binding(app_kind, native_id)
            if b:
                sid = str(b["shared_id"])

        results: List[Dict[str, Any]] = []
        if sid:
            my_did = self.store.device["device_id"]
            for b in self.store.get_bindings_for_shared(sid):
                if b.get("device_id") and b["device_id"] != my_did:
                    continue
                if b["app_kind"] == APP_CODEX and archived:
                    results.append({"app_kind": APP_CODEX, **self.codex.archive_thread(b["native_id"])})
                elif b["app_kind"] == APP_ANTIGRAVITY:
                    results.append(
                        {"app_kind": APP_ANTIGRAVITY, **self.agy.archive_conversation(b["native_id"], archived=archived)}
                    )
                else:
                    ext_ad = self.harnesses.get(b["app_kind"])
                    if ext_ad is not None and ext_ad.spec.capabilities.archive:
                        results.append({"app_kind": b["app_kind"], **ext_ad.archive_session(b["native_id"], archived=archived)})
            self.store.archive_shared_session(sid, archived=archived)
            return {"ok": True, "shared_id": sid, "archived": archived, "results": results}

        if app_kind == APP_CODEX and native_id:
            res = self.codex.archive_thread(native_id)
            return {"ok": bool(res.get("ok")), "app_kind": APP_CODEX, "native_id": native_id, **res}
        if app_kind == APP_ANTIGRAVITY and native_id:
            res = self.agy.archive_conversation(native_id, archived=archived)
            return {"ok": bool(res.get("ok")), "app_kind": APP_ANTIGRAVITY, "native_id": native_id, **res}
        if app_kind and native_id and self.harnesses.get(app_kind) is not None:
            res = self.harnesses.get(app_kind).archive_session(native_id, archived=archived)  # type: ignore[union-attr]
            return {"ok": bool(res.get("ok")), "app_kind": app_kind, "native_id": native_id, **res}
        return {"ok": False, "error": "Provide shared_id or (app_kind, native_id)"}

    def delete_session(
        self,
        shared_id: Optional[str] = None,
        app_kind: Optional[str] = None,
        native_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Permanently delete a standalone conversation or a shared session (never deleting the active caller chat)."""
        caller_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        sid = (shared_id or "").strip()
        if not sid and app_kind and native_id:
            b = self.store.find_binding(app_kind, native_id)
            if b:
                sid = str(b["shared_id"])

        results: List[Dict[str, Any]] = []
        if sid:
            my_did = self.store.device["device_id"]
            bindings = self.store.get_bindings_for_shared(sid)
            if caller_cid and any(b["app_kind"] == APP_ANTIGRAVITY and b["native_id"] == caller_cid for b in bindings):
                return {"ok": False, "error": "Refusing to delete the currently active conversation."}
            for b in bindings:
                if b.get("device_id") and b["device_id"] != my_did:
                    continue
                if b["app_kind"] == APP_CODEX:
                    results.append({"app_kind": APP_CODEX, **self.codex.delete_thread(b["native_id"])})
                elif b["app_kind"] == APP_ANTIGRAVITY:
                    results.append({"app_kind": APP_ANTIGRAVITY, **self.agy.delete_conversation(b["native_id"])})
                else:
                    ext_ad = self.harnesses.get(b["app_kind"])
                    if ext_ad is not None and ext_ad.spec.capabilities.delete:
                        results.append({"app_kind": b["app_kind"], **ext_ad.delete_session(b["native_id"])})
            self.store.delete_shared_session(sid)
            return {"ok": True, "shared_id": sid, "deleted": True, "results": results}

        if app_kind == APP_ANTIGRAVITY and native_id:
            if caller_cid and native_id == caller_cid:
                return {"ok": False, "error": "Refusing to delete the currently active conversation."}
            res = self.agy.delete_conversation(native_id)
            self.store.unbind_native_session(APP_ANTIGRAVITY, native_id)
            return {"ok": bool(res.get("ok")), "app_kind": APP_ANTIGRAVITY, "native_id": native_id, **res}
        if app_kind == APP_CODEX and native_id:
            res = self.codex.delete_thread(native_id)
            self.store.unbind_native_session(APP_CODEX, native_id)
            return {"ok": bool(res.get("ok")), "app_kind": APP_CODEX, "native_id": native_id, **res}
        if app_kind and native_id and self.harnesses.get(app_kind) is not None:
            res = self.harnesses.get(app_kind).delete_session(native_id)  # type: ignore[union-attr]
            self.store.unbind_native_session(app_kind, native_id)
            return {"ok": bool(res.get("ok")), "app_kind": app_kind, "native_id": native_id, **res}
        return {"ok": False, "error": "Provide shared_id or (app_kind, native_id)"}

    def cleanup_sessions(
        self,
        codex_archive_days: float = 30.0,
        agy_archive_days: float = 14.0,
        remove_duplicates: bool = True,
        dry_run: bool = True,
    ) -> Dict[str, Any]:
        """Preview or run safe batch tidying: archive outdated sessions & delete exact duplicates.

        Strictly preserves pinned/starred conversations, running/writer-locked threads,
        and the currently active Antigravity conversation.
        """
        now = now_ms()
        caller_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        cx_cutoff = int(now - float(codex_archive_days) * 86400_000) if codex_archive_days and codex_archive_days > 0 else 0
        ag_cutoff = int(now - float(agy_archive_days) * 86400_000) if agy_archive_days and agy_archive_days > 0 else 0

        cx_threads = self.codex.list_threads(limit=1000)
        ag_convs = self.agy.list_conversations(limit=500)

        # 1. Exact duplicate detection (run BEFORE archiving so duplicates are cleanly removed, not archived)
        cx_dup_deletes: List[Dict[str, Any]] = []
        ag_dup_deletes: List[Dict[str, Any]] = []
        dup_cx_ids: set[str] = set()
        dup_ag_ids: set[str] = set()

        if remove_duplicates:
            cx_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for t in cx_threads:
                clean = strip_origin_title_prefix(str(t.get("title") or "")).strip().lower()
                if len(clean) < 6:
                    continue
                cx_groups.setdefault((str(t.get("workspace_path") or ""), clean), []).append(t)
            for group in cx_groups.values():
                if len(group) < 2:
                    continue
                # Prefer keeping pinned, active, shared-bound, token-bearing, newest thread
                group.sort(
                    key=lambda x: (
                        bool(x.get("pinned")),
                        bool(x.get("native_active")),
                        bool(self.store.find_binding(APP_CODEX, x["native_id"])),
                        int(x.get("tokens_used") or 0) > 0,
                        int(x.get("updated_at_ms") or 0),
                    ),
                    reverse=True,
                )
                for extra in group[1:]:
                    if extra.get("pinned") or extra.get("native_active"):
                        continue
                    dup_cx_ids.add(extra["native_id"])
                    cx_dup_deletes.append(
                        {"native_id": extra["native_id"], "title": extra["title"], "workspace_path": extra["workspace_path"]}
                    )

            ag_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for c in ag_convs:
                clean = strip_origin_title_prefix(str(c.get("title") or "")).strip().lower()
                if len(clean) < 6:
                    continue
                scope = str(c.get("project_id") or c.get("workspace_path") or "")
                ag_groups.setdefault((scope, clean), []).append(c)
            for group in ag_groups.values():
                if len(group) < 2:
                    continue
                group.sort(
                    key=lambda x: (
                        x["native_id"] == caller_cid,
                        bool(x.get("pinned")),
                        bool(x.get("starred")),
                        bool(x.get("native_active")),
                        bool(self.store.find_binding(APP_ANTIGRAVITY, x["native_id"])),
                        int(x.get("step_count") or 0),
                        int(x.get("updated_at_ms") or 0),
                    ),
                    reverse=True,
                )
                for extra in group[1:]:
                    if (
                        extra["native_id"] == caller_cid
                        or extra.get("pinned")
                        or extra.get("starred")
                        or extra.get("native_active")
                    ):
                        continue
                    dup_ag_ids.add(extra["native_id"])
                    ag_dup_deletes.append(
                        {"native_id": extra["native_id"], "title": extra["title"], "project_id": extra.get("project_id", "")}
                    )

        # 2. Outdated conversations -> reversible Archive (excluding duplicates, pinned, starred, active, caller)
        cx_to_archive: List[Dict[str, Any]] = []
        if cx_cutoff > 0:
            for t in cx_threads:
                tid = t["native_id"]
                ts = int(t.get("updated_at_ms") or 0)
                if tid in dup_cx_ids or ts <= 0 or ts >= cx_cutoff:
                    continue
                if t.get("pinned") or t.get("native_active"):
                    continue
                cx_to_archive.append(
                    {"native_id": tid, "title": t["title"], "workspace_path": t["workspace_path"], "updated_at_ms": ts}
                )

        ag_to_archive: List[Dict[str, Any]] = []
        if ag_cutoff > 0:
            for c in ag_convs:
                cid = c["native_id"]
                ts = int(c.get("updated_at_ms") or 0)
                if cid in dup_ag_ids or cid == caller_cid or ts <= 0 or ts >= ag_cutoff:
                    continue
                if c.get("pinned") or c.get("starred") or c.get("native_active"):
                    continue
                ag_to_archive.append(
                    {"native_id": cid, "title": c["title"], "project_id": c.get("project_id", ""), "updated_at_ms": ts}
                )

        summary = {
            "codex_to_archive": len(cx_to_archive),
            "agy_to_archive": len(ag_to_archive),
            "codex_duplicates_to_delete": len(cx_dup_deletes),
            "agy_duplicates_to_delete": len(ag_dup_deletes),
            "codex_archive_days": codex_archive_days,
            "agy_archive_days": agy_archive_days,
        }
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "summary": summary,
                "codex_archive_preview": cx_to_archive[:25],
                "agy_archive_preview": ag_to_archive[:25],
                "codex_duplicate_preview": cx_dup_deletes[:25],
                "agy_duplicate_preview": ag_dup_deletes[:25],
            }

        # Execute safely!
        archived_cx_ids: set[str] = set()
        archived_ag_ids: set[str] = set()
        deleted_cx_ids: set[str] = set()
        deleted_ag_ids: set[str] = set()
        errors: List[Dict[str, Any]] = []

        if cx_to_archive:
            bres = self.codex.archive_threads_batch([x["native_id"] for x in cx_to_archive])
            archived_cx_ids.update(bres.get("archived_ids") or [])
            errors.extend(bres.get("errors") or [])

        for item in ag_to_archive:
            ares = self.agy.archive_conversation(item["native_id"], archived=True)
            if ares.get("ok"):
                archived_ag_ids.add(item["native_id"])
            else:
                errors.append({"app_kind": APP_ANTIGRAVITY, "native_id": item["native_id"], "error": ares.get("error")})

        for item in cx_dup_deletes:
            dres = self.codex.delete_thread(item["native_id"])
            if dres.get("ok"):
                deleted_cx_ids.add(item["native_id"])
                self.store.unbind_native_session(APP_CODEX, item["native_id"])
            else:
                errors.append({"app_kind": APP_CODEX, "native_id": item["native_id"], "error": dres.get("error")})

        for item in ag_dup_deletes:
            dres = self.agy.delete_conversation(item["native_id"])
            if dres.get("ok"):
                deleted_ag_ids.add(item["native_id"])
                self.store.unbind_native_session(APP_ANTIGRAVITY, item["native_id"])
            else:
                errors.append({"app_kind": APP_ANTIGRAVITY, "native_id": item["native_id"], "error": dres.get("error")})

        # Archive or prune shared sessions whose local bindings were all archived/removed
        shared_archived = 0
        for s in self.store.list_shared_sessions(limit=500):
            bindings = s.get("bindings") or []
            if not bindings:
                self.store.archive_shared_session(s["shared_id"], archived=True)
                shared_archived += 1
                continue
            all_archived = True
            for b in bindings:
                if b["app_kind"] == APP_CODEX and b["native_id"] not in archived_cx_ids and b["native_id"] not in deleted_cx_ids:
                    all_archived = False
                    break
                if b["app_kind"] == APP_ANTIGRAVITY and b["native_id"] not in archived_ag_ids and b["native_id"] not in deleted_ag_ids:
                    all_archived = False
                    break
            if all_archived:
                self.store.archive_shared_session(s["shared_id"], archived=True)
                shared_archived += 1

        stale_locks_removed = self.locks.cleanup_stale_lock_files()

        return {
            "ok": len(errors) == 0,
            "dry_run": False,
            "summary": {
                **summary,
                "codex_archived": len(archived_cx_ids),
                "agy_archived": len(archived_ag_ids),
                "codex_duplicates_deleted": len(deleted_cx_ids),
                "agy_duplicates_deleted": len(deleted_ag_ids),
                "shared_archived": shared_archived,
                "stale_locks_removed": stale_locks_removed,
                "errors": len(errors),
            },
            "errors": errors[:20],
        }

    # ------------------------------------------------------------------
    # Direct Native In-Chat Mirroring (Codex Rollout + Optional AGY Live Push)
    # ------------------------------------------------------------------

    def mirror_to_local_peers(
        self,
        shared_id: str,
        exclude_origin: Optional[Tuple[str, str]] = None,
        force_agy_push: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Push unsynced peer events directly into local native conversations & align timestamps.

        - Codex bindings (default ON when idle): appends structured peer turns into
          `rollout-*.jsonl`, refreshes `thread_history_1.sqlite` via `thread/resume`, and aligns
          `state_5.sqlite` sort timestamps (`created_at`/`updated_at`/`recency_at`) with canonical
          activity timestamps so Codex Desktop sorts chronologically across all sort keys.
        - Antigravity bindings (default ON via `agy_live_push`): sends a zero-token mirror trigger
          via Sidecar `agentapi send-message --as-user` which `PreInvocation` intercepts to render
          full native chat cards + model memory and terminates before calling the LLM, then waits
          briefly for `RUN_STATE_IDLE` so sequential hydrations preserve exact chronological order.
        """
        bindings = self.store.get_bindings_for_shared(shared_id)
        if not bindings:
            return {"ok": True, "shared_id": shared_id, "mirrored": []}

        my_did = self.store.device["device_id"]
        results: List[Dict[str, Any]] = []
        s_created_ms, s_updated_ms = self._canonical_session_timestamps(shared_id)
        if force_agy_push is True:
            agy_push_mode = "always"
        elif force_agy_push is False:
            agy_push_mode = "off"
        else:
            agy_push_mode = self.config.agy_live_push_mode

        for b in bindings:
            app_kind = str(b["app_kind"])
            native_id = str(b["native_id"])
            if exclude_origin and (app_kind, native_id) == exclude_origin:
                continue
            if b.get("device_id") and b["device_id"] != my_did:
                continue

            synced_seq = int(b.get("synced_seq") or 0)
            is_agy_empty = False
            # Self-heal empty Antigravity placeholder conversations whose synced_seq drifted ahead
            if app_kind == APP_ANTIGRAVITY:
                is_agy_empty = self._is_agy_conversation_empty(native_id)
                if synced_seq > 0 and is_agy_empty:
                    synced_seq = 0
            delta_events = self.store.list_events(
                shared_id=shared_id,
                after_seq=synced_seq,
                exclude_origin=(app_kind, native_id),
                limit=500,
                causal_order=True,
            )

            if app_kind == APP_CODEX and self.config.mirror_codex_native:
                if delta_events:
                    mres = self.codex.mirror_events_to_rollout(
                        thread_id=native_id,
                        shared_id=shared_id,
                        events=delta_events,
                        refresh_projection=True,
                        session_created_ms=s_created_ms,
                        session_updated_ms=s_updated_ms,
                        sync_timestamps=True,
                    )
                    if mres.get("ok") and int(mres.get("mirrored_seq") or 0) > 0:
                        self.store.update_binding_cursors(
                            APP_CODEX,
                            native_id,
                            synced_seq=int(mres["mirrored_seq"]),
                        )
                    results.append({"app_kind": APP_CODEX, "native_id": native_id, **mres})
                if self.codex.has_legacy_ms_turns(native_id) or self.codex.has_out_of_order_turns(native_id):
                    rres = self.codex.repair_mirrored_thread(
                        native_id,
                        created_at_ms=s_created_ms,
                        updated_at_ms=s_updated_ms,
                    )
                    if rres.get("ok") or rres.get("locked"):
                        results.append(
                            {
                                "app_kind": APP_CODEX,
                                "native_id": native_id,
                                "mode": "chronological_turn_repair",
                                **rres,
                            }
                        )
                elif not delta_events and (s_created_ms > 0 or s_updated_ms > 0):
                    # Keep historical timestamps synchronized on existing bridge-created Codex threads
                    ts_res = self.codex.sync_thread_timestamps(
                        native_id,
                        created_at_ms=s_created_ms,
                        updated_at_ms=s_updated_ms,
                    )
                    if ts_res.get("updated"):
                        results.append(
                            {
                                "app_kind": APP_CODEX,
                                "native_id": native_id,
                                "mode": "timestamp_align",
                                **ts_res,
                            }
                        )

            elif app_kind == APP_ANTIGRAVITY and delta_events and agy_push_mode != "off":
                # In `initial_only` mode (default), NEVER fire background `send-message --as-user`
                # onto an already-hydrated Antigravity chat — avoiding Antigravity's native blue
                # unread/completed dot on every ongoing Codex update! New Codex turns still sync
                # in real time to bridge.sqlite / Session Bridge UI and inject seamlessly via
                # PreInvocation when the user sends their next message in Antigravity.
                if agy_push_mode == "initial_only" and not is_agy_empty:
                    results.append(
                        {
                            "app_kind": APP_ANTIGRAVITY,
                            "native_id": native_id,
                            "ok": True,
                            "skipped": True,
                            "reason": "silent_initial_only_mode",
                        }
                    )
                    continue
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
                # If delta_events starts with an older orphan tool_summary before a real user turn,
                # trim leading tool_summary entries so genuine new user turns are never blocked!
                first_u_idx = next((i for i, e in enumerate(delta_events) if str(e.get("role") or "") == "user"), None)
                push_events = (
                    delta_events[first_u_idx:]
                    if (
                        first_u_idx is not None
                        and first_u_idx > 0
                        and all(str(e.get("role") or "") == "tool_summary" for e in delta_events[:first_u_idx])
                    )
                    else delta_events
                )
                trigger, skip_first_user = build_agy_clean_turn1_trigger(shared_id, push_events)
                # CRITICAL UX GUARD: Never send synthetic `[Codex 同步记录 (...)]` user bubbles
                # into Antigravity via `send-message --as-user`!
                # - If delta_events has NO user message and only tool_summary rows (e.g. historical
                #   tool backfill for an already-synced turn), advance cursor silently.
                # - If delta_events has an assistant continuation with no user prompt, defer it so
                #   Antigravity's PreInvocation/SessionStart injects it as a clean systemMessage
                #   without inventing a fake user bubble!
                if not skip_first_user:
                    has_non_tool = any(str(e.get("role") or "") != "tool_summary" for e in delta_events)
                    if not has_non_tool:
                        self.store.update_binding_cursors(
                            APP_ANTIGRAVITY,
                            native_id,
                            synced_seq=int(delta_events[-1]["seq"]),
                        )
                        results.append(
                            {
                                "app_kind": APP_ANTIGRAVITY,
                                "native_id": native_id,
                                "ok": True,
                                "skipped": True,
                                "reason": "skipped_orphan_tool_summary_live_push",
                            }
                        )
                    else:
                        results.append(
                            {
                                "app_kind": APP_ANTIGRAVITY,
                                "native_id": native_id,
                                "ok": True,
                                "skipped": True,
                                "reason": "deferred_no_user_bubble_live_push",
                            }
                        )
                    continue
                prev_live = self.agy.get_live_conversation(native_id) or {}
                prev_ut = str((prev_live.get("state") or {}).get("updateTime") or "")
                self.store.register_pending_agy_push(
                    conversation_id=native_id,
                    shared_id=shared_id,
                    skip_first_user=skip_first_user,
                    first_user_text=trigger,
                )
                self.store.record_agy_mirrored_user_hashes(native_id, [hash_user_text(trigger)])
                send_res = self.agy.send_message_as_user(native_id, trigger)
                wait_res: Dict[str, Any] = {}
                if send_res.get("ok"):
                    wait_res = self.agy.wait_until_hydrated(native_id, prev_update_time=prev_ut, timeout_sec=4.0)
                else:
                    self.store.consume_pending_agy_push(native_id)
                results.append(
                    {
                        "app_kind": APP_ANTIGRAVITY,
                        "native_id": native_id,
                        "mode": "live_push",
                        "events": len(delta_events),
                        "hydrated": wait_res,
                        **send_res,
                    }
                )
            elif delta_events and app_kind not in (APP_CODEX, APP_ANTIGRAVITY):
                ext_ad = self.harnesses.get(app_kind)
                if ext_ad is not None and ext_ad.spec.capabilities.native_mirror:
                    mres = ext_ad.mirror_events_natively(
                        native_id=native_id,
                        shared_id=shared_id,
                        events=delta_events,
                        session_created_ms=s_created_ms,
                        session_updated_ms=s_updated_ms,
                    )
                    mseq = int(mres.get("mirrored_seq") or (delta_events[-1]["seq"] if mres.get("ok") and not mres.get("skipped") else 0))
                    if mseq > 0:
                        self.store.update_binding_cursors(app_kind, native_id, synced_seq=mseq)
                    results.append({"app_kind": app_kind, "native_id": native_id, **mres})

        return {"ok": True, "shared_id": shared_id, "mirrored": results}

    def mirror_all_pending_local_peers(self, force_agy_push: Optional[bool] = None) -> Dict[str, Any]:
        """Scan shared sessions needing local mirroring, empty-AGY hydration, or Codex timestamp sync (oldest first!)."""
        my_did = self.store.device["device_id"]
        sessions = self.store.list_shared_sessions(limit=200)
        # Reconcile canonical timestamps and sort ASC (oldest first -> newest last) so Antigravity
        # hydration stamps updateTime in strict chronological order!
        ordered: List[Tuple[int, int, Dict[str, Any]]] = []
        for s in sessions:
            sid = str(s["shared_id"])
            s_c, s_u = self._canonical_session_timestamps(sid)
            ordered.append((int(s_c or s.get("created_at_ms") or 0), int(s_u or s.get("updated_at_ms") or 0), s))
        ordered.sort(key=lambda tup: tup[1])

        per_session: List[Dict[str, Any]] = []
        for s_c, s_u, s in ordered:
            sid = str(s["shared_id"])
            needs_work = False
            eff_agy_mode = (
                "always" if force_agy_push is True else ("off" if force_agy_push is False else self.config.agy_live_push_mode)
            )
            for b in s.get("bindings", []):
                if b.get("device_id") and b["device_id"] != my_did:
                    continue
                if b["app_kind"] == APP_ANTIGRAVITY:
                    is_empty = int(s.get("latest_seq") or 0) > 0 and self._is_agy_conversation_empty(b["native_id"])
                    if is_empty and eff_agy_mode != "off":
                        needs_work = True
                        break
                    if eff_agy_mode == "always" and self.store.count_unsynced_peer_events(sid, b["app_kind"], b["native_id"]) > 0:
                        needs_work = True
                        break
                    continue
                if self.store.count_unsynced_peer_events(sid, b["app_kind"], b["native_id"]) > 0:
                    needs_work = True
                    break
                if b["app_kind"] == APP_CODEX and self.config.mirror_codex_native:
                    if self.codex.has_legacy_ms_turns(b["native_id"]) or self.codex.has_out_of_order_turns(b["native_id"]):
                        needs_work = True
                        break
                    if s_c > 0 or s_u > 0:
                        cm = self.codex.get_thread_meta(b["native_id"])
                        if cm and (
                            (s_u > 0 and abs(int(cm.get("updated_at_ms") or 0) - s_u) > 5000)
                            or (s_c > 0 and abs(int(cm.get("created_at_ms") or 0) - s_c) > 5000)
                        ):
                            needs_work = True
                            break
            if needs_work:
                res = self.mirror_to_local_peers(sid, force_agy_push=force_agy_push)
                if res.get("mirrored"):
                    per_session.append(res)
        return {"ok": True, "sessions_checked": len(sessions), "results": per_session}

    def rebuild_agy_chronological(
        self,
        shared_id: str,
        archive_old: bool = True,
    ) -> Dict[str, Any]:
        """Rebuild an Antigravity peer chat in strict chronological order across ALL Codex + Antigravity turns.

        Because Antigravity's ConversationService / hook API is append-only (cannot splice into an
        existing .pb trajectory mid-stream), this creates a fresh peer conversation hydrated in exact
        `causal_order=True` chronological order, rebinds the shared session, and reversibly archives
        the superseded Antigravity conversation (strictly refusing to touch the active caller chat).
        """
        sess = self.store.get_shared_session(shared_id)
        if not sess:
            return {"ok": False, "error": f"Shared session not found: {shared_id}"}
        if not self.agy.has_ls_credentials:
            return {"ok": False, "error": "Antigravity ConversationService credentials unavailable"}

        self.harvest_all_bindings(shared_id)
        sess = self.store.get_shared_session(shared_id) or sess
        my_did = self.store.device["device_id"]
        caller_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        old_ag = next(
            (
                b for b in (sess.get("bindings") or [])
                if b["app_kind"] == APP_ANTIGRAVITY and (not b.get("device_id") or b["device_id"] == my_did)
            ),
            None,
        )
        old_cid = str(old_ag["native_id"]) if old_ag else ""
        if old_cid and caller_cid and old_cid == caller_cid:
            return {"ok": False, "error": "Refusing to archive/replace the currently active Antigravity conversation."}
        if old_cid and self.agy.is_conversation_running(old_cid) is True:
            return {"ok": False, "locked": True, "error": "Antigravity conversation is currently running."}

        all_ev = self.store.list_events(shared_id=shared_id, limit=500, causal_order=True)
        if not all_ev:
            return {"ok": False, "error": "No events to rebuild"}

        ws = normalize_workspace_path(sess.get("workspace_path")) or ""
        pid = ""
        if old_cid:
            om = self.agy.get_conversation_meta(old_cid) or {}
            pid = str(om.get("project_id") or "")
        if not pid and ws:
            pid = self.agy.resolve_project_id(ws)
        contributing = self.store.get_contributing_apps(shared_id)
        title = format_badged_session_title(str(sess.get("title") or ""), contributing, target_app=APP_ANTIGRAVITY)

        if old_cid:
            self.store.unbind_native_session(APP_ANTIGRAVITY, old_cid)

        created = self._create_agy_peer_conversation(
            shared_id=shared_id,
            title=title,
            project_id=pid,
            workspace_path=ws,
            events=all_ev,
            tags=["codex-agy-bridge", f"shared:{shared_id[:8]}"],
            hydrate=True,
        )
        if not (created.get("ok") and created.get("conversation_id")):
            if old_cid:
                self.store.bind_native_session(
                    shared_id=shared_id,
                    app_kind=APP_ANTIGRAVITY,
                    native_id=old_cid,
                    originator="Antigravity App",
                    synced_seq=int((old_ag or {}).get("synced_seq") or 0),
                )
            return {"ok": False, "error": created.get("error") or "Failed to create chronological Antigravity chat"}

        new_cid = str(created["conversation_id"])
        archived_old = False
        if old_cid and archive_old:
            ares = self.agy.archive_conversation(old_cid, archived=True)
            archived_old = bool(ares.get("ok"))

        return {
            "ok": True,
            "shared_id": shared_id,
            "old_conversation_id": old_cid,
            "new_conversation_id": new_cid,
            "archived_old": archived_old,
            "events": len(all_ev),
        }

    def prepare_passive_sync(
        self,
        app_kind: str,
        native_id: str,
        advance_cursor: bool = True,
        fallback_shared_id: str = "",
        skip_harvest: bool = False,
        skip_remote: bool = False,
    ) -> Dict[str, Any]:
        """Compute unsynced peer delta without acquiring a turn write lock.

        Used by Antigravity `SessionStart` and zero-token `PreInvocation` mirror pushes.
        """
        binding = self.store.find_binding(app_kind, native_id)
        if not binding and fallback_shared_id and self.store.get_shared_session(fallback_shared_id):
            self.store.bind_native_session(
                shared_id=fallback_shared_id,
                app_kind=app_kind,
                native_id=native_id,
                originator="Antigravity App" if app_kind == APP_ANTIGRAVITY else "Codex",
                synced_seq=0,
            )
            binding = self.store.find_binding(app_kind, native_id)
        if not binding:
            return {"bound": False, "shared_id": None, "delta_events": []}

        shared_id = str(binding["shared_id"])
        if not skip_remote:
            self._trigger_remote_sync(auto_mirror=False)

        if not skip_harvest:
            my_did = self.store.device["device_id"]
            for peer in self.store.get_bindings_for_shared(shared_id):
                if peer["app_kind"] == app_kind and peer["native_id"] == native_id:
                    continue
                if peer.get("device_id") and peer["device_id"] != my_did:
                    continue
                self.harvest_native(shared_id, peer["app_kind"], peer["native_id"])

        binding = self.store.find_binding(app_kind, native_id) or binding
        synced_seq = int(binding.get("synced_seq") or 0)
        if app_kind == APP_ANTIGRAVITY and synced_seq > 0 and self._is_agy_conversation_empty(native_id):
            synced_seq = 0
        delta_events = self.store.list_events(
            shared_id=shared_id,
            after_seq=synced_seq,
            exclude_origin=(app_kind, native_id),
            limit=500,
            causal_order=True,
        )

        sess = self.store.get_shared_session(shared_id)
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
                workspace_path=str((sess or {}).get("workspace_path") or ""),
            )
            user_markdown = build_agy_user_markdown(shared_id, delta_events)
            status_message = build_codex_status_message(shared_id, delta_events)
            if advance_cursor:
                self.store.update_binding_cursors(
                    app_kind, native_id, synced_seq=delta_events[-1]["seq"]
                )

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
            sess = self.store.get_shared_session(shared_id)
            model_context, stats = build_model_delta_payload(
                shared_id=shared_id,
                target_app=app_kind,
                events=delta_events,
                char_budget=self.config.sync_char_budget,
                workspace_path=str((sess or {}).get("workspace_path") or ""),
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
        # Immediately push newly harvested turn to Hub / Folder, mirror into peer chats, refresh titles, and drain queued messages!
        self._trigger_remote_sync(auto_mirror=False)
        mirror_res = self.mirror_to_local_peers(shared_id, exclude_origin=(app_kind, native_id))
        title_sync = self.sync_session_title_badges(shared_id)
        queue_drain = self.drain_pending_queue(shared_id)
        pending_queue = self.store.list_queue(shared_id, status="pending")
        return {
            "bound": True,
            "shared_id": shared_id,
            "harvested": harvested,
            "released": released,
            "mirror": mirror_res,
            "title_sync": title_sync,
            "queue_drain": queue_drain,
            "pending_queue": pending_queue,
        }

    def drain_pending_queue(
        self,
        shared_id: Optional[str] = None,
        max_items: int = 10,
    ) -> Dict[str, Any]:
        """Automatically dispatch FIFO queued messages once a shared session's write lock is idle."""
        sids = [shared_id] if shared_id else self.store.list_pending_queue_session_ids(limit=30)
        if not sids:
            return {"ok": True, "dispatched_count": 0, "dispatched": [], "deferred": []}

        my_did = self.store.device["device_id"]
        dispatched: List[Dict[str, Any]] = []
        deferred: List[Dict[str, Any]] = []

        for sid in sids:
            if len(dispatched) >= max_items:
                break
            pending = self.store.list_queue(sid, status="pending")
            if not pending:
                continue
            lock_info = self.locks.inspect_lock(sid)
            if lock_info.get("locked"):
                deferred.append({"shared_id": sid, "reason": "session_locked", "count": len(pending)})
                continue
            sess = self.store.get_shared_session(sid)
            if not sess:
                continue
            local_bindings = [
                b for b in (sess.get("bindings") or [])
                if not b.get("device_id") or b["device_id"] == my_did
            ]
            for item in pending:
                if len(dispatched) >= max_items:
                    break
                tdid = str(item.get("target_device_id") or "")
                if tdid and tdid != my_did:
                    continue
                qid = int(item["id"])
                target_app = str(item.get("target_app") or "")
                msg_txt = str(item.get("message_text") or "").strip()
                if not msg_txt:
                    self.store.update_queue_status(qid, "cancelled", "empty message")
                    continue

                if target_app == APP_CODEX:
                    cx_b = next((b for b in local_bindings if b["app_kind"] == APP_CODEX), None)
                    if not cx_b or not self.config.codex_bin:
                        deferred.append({"queue_id": qid, "shared_id": sid, "reason": "no_local_codex_binding_or_bin"})
                        continue
                    tid = str(cx_b["native_id"])
                    # Mirror latest peer context before queueing prompt onto Codex
                    self.mirror_to_local_peers(sid, force_agy_push=False)
                    qres = self.codex.queue_message(tid, msg_txt)
                    if qres.get("ok"):
                        self.store.update_queue_status(qid, "dispatched")
                        dispatched.append({"queue_id": qid, "shared_id": sid, "target_app": APP_CODEX, "native_id": tid})
                    else:
                        err_s = str(qres.get("error") or "codex queue failed")
                        self.store.update_queue_status(qid, "pending", err_s[:240])
                        deferred.append({"queue_id": qid, "shared_id": sid, "reason": err_s[:160]})
                elif target_app == APP_ANTIGRAVITY:
                    ag_b = next((b for b in local_bindings if b["app_kind"] == APP_ANTIGRAVITY), None)
                    if not ag_b or not self.config.agentapi_bin:
                        deferred.append({"queue_id": qid, "shared_id": sid, "reason": "no_local_agy_binding_or_agentapi"})
                        continue
                    cid = str(ag_b["native_id"])
                    if self.agy.is_conversation_running(cid, use_cache=False) is True:
                        deferred.append({"queue_id": qid, "shared_id": sid, "reason": "agy_conversation_running"})
                        continue
                    sres = self.agy.send_message_as_user(cid, msg_txt)
                    if sres.get("ok"):
                        self.store.update_queue_status(qid, "dispatched")
                        dispatched.append({"queue_id": qid, "shared_id": sid, "target_app": APP_ANTIGRAVITY, "native_id": cid})
                        # Dispatch at most one message per idle Antigravity conversation per pass
                        break
                    else:
                        err_s = str(sres.get("error") or "agentapi send-message failed")
                        self.store.update_queue_status(qid, "pending", err_s[:240])
                        deferred.append({"queue_id": qid, "shared_id": sid, "reason": err_s[:160]})
                else:
                    ext_ad = self.harnesses.get(target_app)
                    ext_b = next((b for b in local_bindings if b["app_kind"] == target_app), None)
                    if not ext_ad or not ext_b or not ext_ad.spec.capabilities.live_queue:
                        deferred.append({"queue_id": qid, "shared_id": sid, "reason": f"no_local_{target_app}_live_queue"})
                        continue
                    nid = str(ext_b["native_id"])
                    if ext_ad.is_session_running(nid) is True:
                        deferred.append({"queue_id": qid, "shared_id": sid, "reason": f"{target_app}_session_running"})
                        continue
                    dres = ext_ad.dispatch_message(nid, msg_txt)
                    if dres.get("ok"):
                        self.store.update_queue_status(qid, "dispatched")
                        dispatched.append({"queue_id": qid, "shared_id": sid, "target_app": target_app, "native_id": nid})
                    else:
                        err_s = str(dres.get("error") or f"{target_app} dispatch failed")
                        self.store.update_queue_status(qid, "pending", err_s[:240])
                        deferred.append({"queue_id": qid, "shared_id": sid, "reason": err_s[:160]})

        return {
            "ok": True,
            "dispatched_count": len(dispatched),
            "dispatched": dispatched,
            "deferred": deferred,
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
        if not shared_id and not (app_kind and native_id):
            c_sid, c_app, c_nid = self.resolve_caller_session()
            shared_id = shared_id or c_sid
            app_kind = app_kind or c_app
            native_id = native_id or c_nid
        if not shared_id and app_kind and native_id:
            binding = self.store.find_binding(app_kind, native_id)
            if binding:
                shared_id = binding["shared_id"]

        if shared_id:
            session = self.store.get_shared_session(shared_id)
            if not session:
                return {"ok": False, "error": f"Shared session not found: {shared_id}"}
            if refresh and before_seq is None:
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
            min_seq = min((int(e.get("seq") or 0) for e in events), default=0)
            has_older = False
            if min_seq > 1:
                older_probe = self.store.list_events(
                    shared_id=shared_id,
                    before_seq=min_seq,
                    limit=1,
                    hydrate=False,
                )
                has_older = len(older_probe) > 0
            lock_info = self.locks.inspect_lock(shared_id)
            queue_items = self.store.list_queue(shared_id, status="pending")
            # Enrich bindings with turn_running / writer_locked flags for accurate detail-header status
            my_did = self.store.device["device_id"]
            in_prog_cx = self.codex.get_all_in_progress_thread_ids()
            enriched_bindings = []
            for b in session.get("bindings") or []:
                is_loc = (not b.get("device_id")) or (b["device_id"] == my_did)
                tr = False
                wl = False
                if is_loc:
                    if b["app_kind"] == APP_CODEX:
                        tr = b["native_id"] in in_prog_cx
                        wl = bool(self.codex.is_thread_writer_locked(b["native_id"]))
                    elif b["app_kind"] == APP_ANTIGRAVITY:
                        tr = bool(self.agy.is_conversation_running(b["native_id"], use_cache=True))
                    else:
                        ext_ad = self.harnesses.get(b["app_kind"])
                        if ext_ad is not None:
                            tr = bool(ext_ad.is_session_running(b["native_id"]))
                            wl = bool(ext_ad.is_session_writer_locked(b["native_id"]))
                unsynced = self.store.count_unsynced_peer_events(shared_id, b["app_kind"], b["native_id"])
                enriched_bindings.append(
                    {
                        **b,
                        "is_local_device": is_loc,
                        "unsynced_peer_events": unsynced,
                        "sync_state": "in_sync" if unsynced == 0 else "behind",
                        "native_active": tr or wl,
                        "turn_running": tr,
                        "writer_locked": wl,
                    }
                )
            continuity = build_task_continuity_brief(
                events,
                workspace_path=str(session.get("workspace_path") or ""),
            )
            return {
                "ok": True,
                "mode": "shared",
                "session": {**session, "bindings": enriched_bindings, "lock": lock_info},
                "events": events,
                "has_older": has_older,
                "oldest_seq": min_seq,
                "queue": queue_items,
                "continuity": continuity,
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
                "continuity": build_task_continuity_brief(
                    events,
                    workspace_path=str((meta or {}).get("workspace_path") or ""),
                ),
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
                "continuity": build_task_continuity_brief(
                    events,
                    workspace_path=str((meta or {}).get("workspace_path") or ""),
                ),
            }

        if app_kind and native_id and self.harnesses.get(app_kind) is not None:
            ext_ad = self.harnesses.get(app_kind)
            assert ext_ad is not None
            meta = ext_ad.get_session_meta(native_id)
            events = ext_ad.read_session_events(native_id, limit=limit)
            for idx, ev in enumerate(events, start=1):
                ev["seq"] = idx
                ev.setdefault("origin_device_name", self.store.device["device_name"])
            return {
                "ok": True,
                "mode": "standalone",
                "session": meta or {"app_kind": app_kind, "native_id": native_id, "title": native_id[:8]},
                "events": events,
                "queue": [],
                "continuity": build_task_continuity_brief(
                    events,
                    workspace_path=str((meta or {}).get("workspace_path") or ""),
                ),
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
        auto_resume: bool = False,
    ) -> Dict[str, Any]:
        target_app = str(target_app or "").strip().lower()
        if target_app not in VALID_APPS and not self.harnesses.is_registered(target_app):
            return {"ok": False, "error": f"Invalid or unregistered target_app: {target_app}"}

        if not shared_id and (not source_app or not source_native_id):
            c_sid, c_app, c_nid = self.resolve_caller_session()
            shared_id = shared_id or c_sid
            source_app = source_app or c_app
            source_native_id = source_native_id or c_nid

        if not shared_id:
            if not source_app or not source_native_id:
                return {"ok": False, "error": "Provide shared_id or (source_app, source_native_id)"}
            bound = self.bind_sessions(
                codex_thread_id=source_native_id if source_app == APP_CODEX else None,
                agy_conversation_id=source_native_id if source_app == APP_ANTIGRAVITY else None,
                app_kind=source_app if source_app not in (APP_CODEX, APP_ANTIGRAVITY) else None,
                native_id=source_native_id if source_app not in (APP_CODEX, APP_ANTIGRAVITY) else None,
                workspace_path=workspace_path,
            )
            shared_id = bound["shared_id"]
        else:
            self.harvest_all_bindings(shared_id)
            self._trigger_remote_sync()

        session = self.store.get_shared_session(shared_id)
        if not session:
            return {"ok": False, "error": f"Shared session not found: {shared_id}"}

        ws = workspace_path or session.get("workspace_path") or ""
        continuity_events = self.store.list_events(shared_id=shared_id, limit=80, causal_order=True)
        continuity = build_task_continuity_brief(continuity_events, workspace_path=ws)
        if auto_resume and not prompt.strip():
            prompt = str(continuity.get("resume_prompt") or "").strip()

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
                        "continuity": continuity,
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
                    "continuity": continuity,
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
            limit=500,
            causal_order=True,
        )
        delta_text, stats = build_model_delta_payload(
            shared_id=shared_id,
            target_app=target_app,
            events=all_events,
            char_budget=self.config.sync_char_budget,
            workspace_path=ws,
        )
        base_title = strip_origin_title_prefix(session.get("title") or "") or f"Shared {short_id(shared_id)}"
        contributing = self.store.get_contributing_apps(shared_id)
        badged_title = format_badged_session_title(base_title, contributing, target_app=target_app)

        if target_app not in (APP_CODEX, APP_ANTIGRAVITY):
            ext_ad = self.harnesses.get(target_app)
            if ext_ad is None:
                return {"ok": False, "error": f"Unregistered target harness: {target_app}"}
            s_c, s_u = self._canonical_session_timestamps(shared_id)
            combined_ext = (
                f"{delta_text}\n\n---\nUser continuation request:\n{prompt}"
                if (delta_text and prompt)
                else (prompt or delta_text)
            )
            if existing_local_target:
                nid = str(existing_local_target["native_id"])
                mres = (
                    ext_ad.mirror_events_natively(nid, shared_id, all_events, s_c, s_u)
                    if all_events and ext_ad.spec.capabilities.native_mirror
                    else None
                )
                if mres and mres.get("ok") and not mres.get("skipped") and all_events:
                    self.store.update_binding_cursors(target_app, nid, synced_seq=all_events[-1]["seq"])
                dres = ext_ad.dispatch_message(nid, prompt) if (prompt and ext_ad.spec.capabilities.live_queue) else None
                self.sync_session_title_badges(shared_id)
                self._trigger_remote_sync(auto_mirror=False)
                return {
                    "ok": True,
                    "status": "dispatched_existing" if (dres and dres.get("ok")) else "synced_existing",
                    "shared_id": shared_id,
                    "target_app": target_app,
                    "target_native_id": nid,
                    "delta_stats": stats,
                    "continuity": continuity,
                    "used_resume_prompt": prompt if auto_resume else "",
                    "ready_prompt": combined_ext,
                    "resume_command": ext_ad.resume_command(nid, ws),
                    "hint": f"Resume {ext_ad.spec.display_name} session '{badged_title}' (#{short_id(nid)}) using `{ext_ad.resume_command(nid, ws)}`.",
                }
            created_ext = ext_ad.create_session_with_context(
                workspace_path=ws,
                title=badged_title,
                context_text=delta_text,
                first_prompt=prompt,
                mirror_events=all_events,
                shared_id=shared_id,
                session_created_ms=s_c,
                session_updated_ms=s_u,
            )
            if created_ext.get("ok") and created_ext.get("native_id"):
                nid = str(created_ext["native_id"])
                self.store.bind_native_session(
                    shared_id=shared_id,
                    app_kind=target_app,
                    native_id=nid,
                    originator=ext_ad.spec.display_name,
                    synced_seq=all_events[-1]["seq"] if all_events else 0,
                )
                self.sync_session_title_badges(shared_id, force=True)
                self._trigger_remote_sync(auto_mirror=False)
                return {
                    "ok": True,
                    "status": "created_and_synced",
                    "shared_id": shared_id,
                    "target_app": target_app,
                    "target_native_id": nid,
                    "delta_stats": stats,
                    "continuity": continuity,
                    "used_resume_prompt": prompt if auto_resume else "",
                    "resume_command": ext_ad.resume_command(nid, ws),
                    "hint": f"Created {ext_ad.spec.display_name} session '{badged_title}' (#{short_id(nid)}).",
                }
            return {
                "ok": True,
                "status": "needs_client_launch",
                "shared_id": shared_id,
                "target_app": target_app,
                "suggested_title": badged_title,
                "ready_prompt": combined_ext,
                "delta_stats": stats,
                "continuity": continuity,
                "used_resume_prompt": prompt if auto_resume else "",
                "hint": f"Copy the Task Continuity Capsule prompt into {ext_ad.spec.display_name} to continue seamlessly.",
            }

        if target_app == APP_CODEX:
            s_c, s_u = self._canonical_session_timestamps(shared_id)
            if existing_local_target:
                tid = existing_local_target["native_id"]
                mirror_res: Optional[Dict[str, Any]] = None
                if all_events and self.config.mirror_codex_native:
                    mirror_res = self.codex.mirror_events_to_rollout(
                        thread_id=tid,
                        shared_id=shared_id,
                        events=all_events,
                        refresh_projection=True,
                        session_created_ms=s_c,
                        session_updated_ms=s_u,
                        sync_timestamps=True,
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
                    "continuity": continuity,
                    "used_resume_prompt": prompt if auto_resume else "",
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
                session_created_ms=s_c,
                session_updated_ms=s_u,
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
                "continuity": continuity,
                "used_resume_prompt": prompt if auto_resume else "",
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
                        "continuity": continuity,
                        "used_resume_prompt": prompt if auto_resume else "",
                        "hint": f"Dispatched prompt to Antigravity conversation '{badged_title}' (#{short_id(cid)}) on {self.store.device['device_name']}.",
                    }
            elif self.config.agy_live_push and (all_events or self._is_agy_conversation_empty(cid)):
                self.mirror_to_local_peers(shared_id, force_agy_push=True)
            return {
                "ok": True,
                "status": "ready_in_existing",
                "shared_id": shared_id,
                "target_app": APP_ANTIGRAVITY,
                "target_native_id": cid,
                "delta_stats": stats,
                "continuity": continuity,
                "ready_prompt": combined_prompt,
                "hint": f"Open Antigravity conversation '{badged_title}' (#{short_id(cid)}) on {self.store.device['device_name']} and send your next message.",
            }

        # Create an Antigravity conversation in the matching project (atomic multi-turn hydration when prompt is empty!)
        if not combined_prompt:
            created_agy = self._create_agy_peer_conversation(
                shared_id=shared_id,
                title=badged_title,
                project_id="",
                workspace_path=ws,
                events=all_events,
                tags=["codex-agy-bridge", f"shared:{shared_id[:8]}"],
                hydrate=self.config.agy_live_push,
            )
            if created_agy.get("ok") and created_agy.get("conversation_id"):
                cid = str(created_agy["conversation_id"])
                self.sync_session_title_badges(shared_id, force=True)
                self._trigger_remote_sync(auto_mirror=False)
                return {
                    "ok": True,
                    "status": "created_and_synced",
                    "shared_id": shared_id,
                    "target_app": APP_ANTIGRAVITY,
                    "target_native_id": cid,
                    "delta_stats": stats,
                    "hydrated": bool(created_agy.get("hydrated")),
                    "hint": f"Created Antigravity conversation '{badged_title}' (#{short_id(cid)}) on {self.store.device['device_name']}.",
                }
        else:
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
                    synced_seq=(all_events[-1]["seq"] if all_events else 0),
                )
                self.store.set_meta(f"title_badge:{APP_ANTIGRAVITY}:{cid}", badged_title)
                self.sync_session_title_badges(shared_id, force=True)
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
