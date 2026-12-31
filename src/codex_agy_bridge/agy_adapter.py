"""Antigravity local storage reader, ConversationService client, and agentapi wrapper."""

from __future__ import annotations

import datetime
import errno
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import APP_ANTIGRAVITY
from .config import BridgeConfig, normalize_workspace_path
from .security import has_bridge_marker, hash_user_text, redact_secrets, strip_nul_and_surrogates

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_ADDITIONAL_METADATA_RE = re.compile(r"\s*<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>\s*", re.DOTALL)


def _clean_agy_user_input(raw: str) -> str:
    """Strip Antigravity's internal <USER_REQUEST>/<ADDITIONAL_METADATA> envelope from transcript text."""
    text = raw.strip()
    m = _USER_REQUEST_RE.search(text)
    if m:
        return m.group(1).strip()
    cleaned = _ADDITIONAL_METADATA_RE.sub("", text).strip()
    return cleaned


def _iso_to_ms(value: Optional[str]) -> int:
    if not value:
        return 0
    try:
        s = value.strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s)
        if dt.year <= 1970:
            return 0
        ts = int(dt.timestamp() * 1000)
        return ts if ts > 0 else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def _open_ro_sqlite(db_path: Path) -> Optional[sqlite3.Connection]:
    if not db_path.exists():
        return None
    for uri in (
        f"file:{db_path}?mode=ro",
        f"file:{db_path}?mode=ro&immutable=1",
    ):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=3.0)
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT 1").fetchone()
            return conn
        except sqlite3.Error:
            continue
    return None


class AgyAdapter:
    """Interfaces with Antigravity summaries DB, transcript logs, ConversationService, and agentapi."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self._live_cache: Optional[Dict[str, Dict[str, Any]]] = None
        self._live_cache_ts: float = 0.0
        self._first_ts_cache: Dict[str, int] = {}
        self._transcript_events_cache: Dict[
            tuple[str, int],
            tuple[int, int, frozenset[str], List[Dict[str, Any]]],
        ] = {}

    def _invalidate_live_cache(self) -> None:
        self._live_cache = None
        self._live_cache_ts = 0.0

    @property
    def ls_address(self) -> str:
        return os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()

    @property
    def csrf_token(self) -> str:
        return os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()

    @property
    def has_ls_credentials(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    # ------------------------------------------------------------------
    # Documented ConversationService Connect HTTP+JSON API
    # ------------------------------------------------------------------

    def _call_conversation_service(
        self,
        method: str,
        body: Dict[str, Any],
        timeout_sec: float = 6.0,
    ) -> Optional[Dict[str, Any]]:
        if not self.has_ls_credentials:
            return None
        url = f"http://{self.ls_address}/product.v1.ConversationService/{method}"
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return None

    def get_live_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        return self._call_conversation_service("GetConversation", {"conversationId": conversation_id})

    def _is_host_agy_home(self) -> bool:
        """True only when config.agy_home matches the running Antigravity host's own home directory."""
        default_home = Path(os.environ.get("ANTIGRAVITY_HOME", "~/.gemini/antigravity")).expanduser()
        try:
            return self.config.agy_home.expanduser().resolve() == default_home.resolve()
        except OSError:
            return str(self.config.agy_home) == str(default_home)

    def list_live_conversations(
        self,
        include_archived: bool = False,
        limit: int = 300,
        use_cache: bool = True,
    ) -> Optional[Dict[str, Dict[str, Any]]]:
        """Fetch live interactive conversations from Antigravity ConversationService (returns None if unavailable)."""
        if not self.has_ls_credentials or not self._is_host_agy_home():
            return None
        if not include_archived and use_cache and self._live_cache is not None and (time.monotonic() - self._live_cache_ts) < 5.0:
            return self._live_cache
        out: Dict[str, Dict[str, Any]] = {}
        page_token = ""
        pages = 0
        while len(out) < limit and pages < 10:
            body: Dict[str, Any] = {
                "pageSize": min(100, max(1, limit - len(out))),
                "includeArchived": bool(include_archived),
            }
            if page_token:
                body["pageToken"] = page_token
            res = self._call_conversation_service("ListConversations", body, timeout_sec=5.0)
            if not isinstance(res, dict):
                return None if pages == 0 else out
            for c in res.get("conversations") or []:
                cid = str(c.get("id") or "").strip()
                if cid:
                    out[cid] = c
            page_token = str(res.get("nextPageToken") or "").strip()
            pages += 1
            if not page_token:
                break
        if not include_archived:
            self._live_cache = out
            self._live_cache_ts = time.monotonic()
        return out

    def archive_conversation(self, conversation_id: str, archived: bool = True) -> Dict[str, Any]:
        """Archive or unarchive an Antigravity conversation via ConversationService (reversible)."""
        if not self.has_ls_credentials:
            return {"ok": False, "error": "Antigravity ConversationService credentials unavailable"}
        res = self._call_conversation_service(
            "UpdateConversation",
            {"conversationId": conversation_id, "annotations": {"archived": bool(archived)}},
            timeout_sec=8.0,
        )
        if res is None:
            return {"ok": False, "error": f"Failed to archive Antigravity conversation #{conversation_id[:8]}"}
        self._invalidate_live_cache()
        return {"ok": True, "conversation_id": conversation_id, "archived": bool(archived)}

    def delete_conversation(self, conversation_id: str) -> Dict[str, Any]:
        """Permanently delete an Antigravity conversation via ConversationService."""
        if not self.has_ls_credentials:
            return {"ok": False, "error": "Antigravity ConversationService credentials unavailable"}
        res = self._call_conversation_service(
            "DeleteConversation",
            {"conversationId": conversation_id},
            timeout_sec=8.0,
        )
        if res is None:
            return {"ok": False, "error": f"Failed to delete Antigravity conversation #{conversation_id[:8]}"}
        self._invalidate_live_cache()
        return {"ok": True, "conversation_id": conversation_id, "deleted": True}

    def list_projects(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Discover Antigravity projects and their workspace roots from conversation_summaries.db (RO)."""
        live_map = self.list_live_conversations(include_archived=False)
        conn = _open_ro_sqlite(self.config.agy_summaries_db)
        if conn is None:
            return []
        try:
            rows = conn.execute(
                """
                SELECT conversation_id, project_id, workspace_uris, last_modified_time
                  FROM conversation_summaries
                 WHERE killed = 0
                   AND (parent_conversation_id = '' OR parent_conversation_id IS NULL)
                   AND nesting_depth = 0
                   AND (TRIM(COALESCE(title, '')) != '' OR TRIM(COALESCE(preview, '')) != '')
                 ORDER BY last_modified_time DESC
                 LIMIT 600
                """
            ).fetchall()
            by_pid: Dict[str, Dict[str, Any]] = {}
            by_ws: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                cid = str(r["conversation_id"] or "")
                if live_map is not None and cid not in live_map:
                    continue
                pid = str(r["project_id"] or "").strip()
                ws_list = self._parse_workspace_uris(r["workspace_uris"])
                ts_ms = _iso_to_ms(r["last_modified_time"])
                if live_map is not None and cid in live_map:
                    live_c = live_map[cid]
                    live_ts = _iso_to_ms(str((live_c.get("state") or {}).get("updateTime") or ""))
                    if live_ts > 0:
                        ts_ms = max(ts_ms, live_ts)
                    live_pid = str((live_c.get("metadata") or {}).get("projectId") or "").strip()
                    if live_pid and not pid:
                        pid = live_pid
                if pid and pid != "outside-of-project":
                    entry = by_pid.setdefault(
                        pid,
                        {
                            "app_kind": APP_ANTIGRAVITY,
                            "project_id": pid,
                            "name": "",
                            "roots": [],
                            "updated_at_ms": 0,
                        },
                    )
                    for w in ws_list:
                        if w not in entry["roots"]:
                            entry["roots"].append(w)
                    entry["updated_at_ms"] = max(entry["updated_at_ms"], ts_ms)
                else:
                    for w in ws_list:
                        entry = by_ws.setdefault(
                            w,
                            {
                                "app_kind": APP_ANTIGRAVITY,
                                "project_id": "",
                                "name": w.rstrip("/").split("/")[-1],
                                "roots": [w],
                                "updated_at_ms": 0,
                            },
                        )
                        entry["updated_at_ms"] = max(entry["updated_at_ms"], ts_ms)

            out: List[Dict[str, Any]] = []
            for entry in by_pid.values():
                if not entry["name"] and entry["roots"]:
                    # Prefer the most recently used root's basename as the Antigravity project display name
                    entry["name"] = entry["roots"][0].rstrip("/").split("/")[-1]
                if entry["roots"] or entry["name"]:
                    out.append(entry)
            seen_roots = {w for e in out for w in e["roots"]}
            for w, entry in by_ws.items():
                if w not in seen_roots:
                    out.append(entry)
            out.sort(key=lambda e: int(e["updated_at_ms"]), reverse=True)
            return out[:limit]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def resolve_project_id(self, workspace_path: Optional[str]) -> str:
        """Resolve Antigravity's projectId for a given local workspace path from summaries DB (RO)."""
        norm = normalize_workspace_path(workspace_path) if workspace_path else ""
        if norm:
            conn = _open_ro_sqlite(self.config.agy_summaries_db)
            if conn is not None:
                try:
                    rows = conn.execute(
                        """
                        SELECT project_id, workspace_uris
                          FROM conversation_summaries
                         WHERE killed = 0
                           AND project_id IS NOT NULL
                           AND project_id != ''
                           AND project_id != 'outside-of-project'
                         ORDER BY last_modified_time DESC
                         LIMIT 400
                        """
                    ).fetchall()
                    for r in rows:
                        ws_list = self._parse_workspace_uris(r["workspace_uris"])
                        if norm in ws_list:
                            return str(r["project_id"])
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()
        return os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

    def create_conversation(
        self,
        title: str,
        prompt_text: str = "",
        project_id: Optional[str] = None,
        workspace_path: Optional[str] = None,
        model: str = "flash",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Create an Antigravity conversation via ConversationService (zero-token when prompt empty) or agentapi fallback."""
        if self.has_ls_credentials:
            body: Dict[str, Any] = {
                "title": strip_nul_and_surrogates(title)[:160],
                "model": model,
                "tags": tags or ["codex-agy-bridge"],
            }
            pid = (project_id or "").strip() or self.resolve_project_id(workspace_path)
            if pid:
                body["projectId"] = pid
            if prompt_text:
                body["prompt"] = [{"text": strip_nul_and_surrogates(prompt_text)}]
            res = self._call_conversation_service("CreateConversation", body, timeout_sec=10.0)
            if res and isinstance(res.get("conversation"), dict):
                self._invalidate_live_cache()
                conv = res["conversation"]
                return {"ok": True, "conversation_id": conv.get("id", ""), "conversation": conv, "project_id": pid}

        # Fallback: agentapi new-conversation (available in Sidecar)
        if self.config.agentapi_bin and prompt_text:
            cmd = [self.config.agentapi_bin, "new-conversation", f"--title={title[:140]}", f"--model={model}", strip_nul_and_surrogates(prompt_text)]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                if proc.returncode == 0:
                    return {"ok": True, "stdout": proc.stdout.strip(), "via": "agentapi"}
                return {"ok": False, "error": proc.stderr.strip() or f"agentapi exit {proc.returncode}"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        return {
            "ok": False,
            "error": (
                "Antigravity ConversationService credentials are not available in this process. "
                "Ensure the codex-agy-bridge Sidecar is running inside Antigravity App."
            ),
        }

    def send_message_as_user(
        self,
        conversation_id: str,
        content: str,
        model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send a user-role prompt into an existing Antigravity conversation (Sidecar only)."""
        if not self.config.agentapi_bin:
            return {"ok": False, "error": "agentapi binary not found"}
        cmd = [self.config.agentapi_bin, "send-message", "--as-user"]
        if model:
            cmd.append(f"--model={model}")
        cmd.extend([conversation_id, strip_nul_and_surrogates(content)])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if proc.returncode == 0:
                return {"ok": True, "conversation_id": conversation_id, "stdout": proc.stdout.strip()}
            return {"ok": False, "error": proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def update_conversation_title(self, conversation_id: str, title: str) -> bool:
        res = self._call_conversation_service(
            "UpdateConversation",
            {"conversationId": conversation_id, "annotations": {"title": title[:160]}},
        )
        return res is not None

    def update_conversation_group(self, conversation_id: str, group_id: str) -> bool:
        """Assign an Antigravity conversation to an existing user-configured conversation group."""
        res = self._call_conversation_service(
            "UpdateConversation",
            {"conversationId": conversation_id, "annotations": {"conversationGroupId": str(group_id)}},
        )
        return res is not None

    def wait_until_hydrated(
        self,
        conversation_id: str,
        prev_update_time: str = "",
        timeout_sec: float = 4.0,
    ) -> Dict[str, Any]:
        """Wait briefly for a zero-token mirror push to settle to RUN_STATE_IDLE with an updateTime.

        Ensures consecutive sequential hydrations finish in strict chronological order so
        Antigravity's sidebar time sorting matches the source conversation timeline.
        """
        if not self.has_ls_credentials:
            return {"ok": True, "skipped_wait": True}
        deadline = time.monotonic() + max(0.3, float(timeout_sec))
        last_state: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            live = self.get_live_conversation(conversation_id)
            if isinstance(live, dict):
                st = live.get("state") or {}
                last_state = st
                run_state = str(st.get("runState") or "")
                upd = str(st.get("updateTime") or "")
                if run_state == "RUN_STATE_IDLE" and upd and upd != prev_update_time:
                    time.sleep(0.06)
                    return {"ok": True, "update_time": upd, "run_state": run_state}
            time.sleep(0.15)
        return {
            "ok": bool(last_state.get("updateTime")),
            "timed_out": True,
            "update_time": str(last_state.get("updateTime") or ""),
            "run_state": str(last_state.get("runState") or ""),
        }

    # ------------------------------------------------------------------
    # Active State Detection (Live API + Summaries DB + Presence Lock)
    # ------------------------------------------------------------------

    def is_conversation_running(self, conversation_id: str, use_cache: bool = True) -> Optional[bool]:
        # Fast path: reuse recent batch ListConversations cache (<5s TTL) to avoid N+1 GetConversation RPCs!
        if (
            use_cache
            and self._live_cache is not None
            and (time.monotonic() - self._live_cache_ts) < 5.0
            and conversation_id in self._live_cache
        ):
            cached_st = self._live_cache[conversation_id].get("state")
            if isinstance(cached_st, dict):
                run_state = str(cached_st.get("runState") or "")
                if run_state == "RUN_STATE_RUNNING":
                    return True
                if run_state in ("RUN_STATE_IDLE", "RUN_STATE_CANCELLING"):
                    return False

        live = self.get_live_conversation(conversation_id)
        if live and isinstance(live.get("state"), dict):
            run_state = str(live["state"].get("runState") or "")
            if run_state == "RUN_STATE_RUNNING":
                return True
            if run_state in ("RUN_STATE_IDLE", "RUN_STATE_CANCELLING"):
                return False

        # Fallback: check presence lock or summaries DB status
        conn = _open_ro_sqlite(self.config.agy_summaries_db)
        if conn is not None:
            try:
                row = conn.execute(
                    "SELECT status, not_fully_idle FROM conversation_summaries WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                if row:
                    status = str(row["status"] or "")
                    if "RUNNING" in status:
                        return True
                    if "IDLE" in status or "DONE" in status:
                        return False
            except sqlite3.Error:
                pass
            finally:
                conn.close()

        lock_path = self.config.agy_presence_dir / f"{conversation_id}.lock"
        if lock_path.exists():
            fd = -1
            try:
                fd = os.open(str(lock_path), os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    return False
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        return True
            except OSError:
                pass
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        return None

    # ------------------------------------------------------------------
    # Discovery (Read-Only from conversation_summaries.db)
    # ------------------------------------------------------------------

    def list_conversations(
        self,
        workspace_path: Optional[str] = None,
        query: str = "",
        include_subagents: bool = False,
        include_archived: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        live_map = (
            self.list_live_conversations(include_archived=include_archived)
            if (not include_subagents and self.has_ls_credentials)
            else None
        )
        conn = _open_ro_sqlite(self.config.agy_summaries_db)
        if conn is None:
            return []
        try:
            clauses = ["killed = 0"]
            params: List[Any] = []
            if not include_subagents:
                clauses.append("(parent_conversation_id = '' OR parent_conversation_id IS NULL)")
                clauses.append("nesting_depth = 0")
                clauses.append("(TRIM(COALESCE(title, '')) != '' OR TRIM(COALESCE(preview, '')) != '')")
            if query:
                like = f"%{query}%"
                clauses.append("(title LIKE ? OR preview LIKE ? OR conversation_id LIKE ?)")
                params.extend([like, like, like])
            where = "WHERE " + " AND ".join(clauses)
            # Fetch a wider slice when workspace filtering or live-set filtering is active
            sql_limit = max(int(limit * 6), 300) if (workspace_path or live_map is not None) else int(limit)
            params.append(sql_limit)
            rows = conn.execute(
                f"""
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris, status, source, project_id, agent_name, last_user_input_time
                  FROM conversation_summaries
                  {where}
                 ORDER BY last_modified_time DESC
                 LIMIT ?
                """,
                params,
            ).fetchall()

            norm_filter = normalize_workspace_path(workspace_path) if workspace_path else ""
            out: List[Dict[str, Any]] = []
            seen_ids: set[str] = set()
            for r in rows:
                cid = str(r["conversation_id"])
                if live_map is not None and cid not in live_map:
                    continue
                ws_list = self._parse_workspace_uris(r["workspace_uris"])
                primary_ws = ws_list[0] if ws_list else ""
                if norm_filter and norm_filter not in ws_list:
                    continue
                status = str(r["status"] or "")
                updated_ms = _iso_to_ms(r["last_modified_time"])
                title = (r["title"] or r["preview"] or cid[:8]).strip()[:160]
                pid = str(r["project_id"] or "")
                pinned = False
                starred = False
                archived = False
                if live_map is not None and cid in live_map:
                    lc = live_map[cid]
                    ann = lc.get("annotations") or {}
                    st = lc.get("state") or {}
                    meta = lc.get("metadata") or {}
                    live_title = str(ann.get("title") or st.get("summary") or "").strip()
                    if live_title:
                        title = live_title[:160]
                    live_ts = _iso_to_ms(str(st.get("updateTime") or ""))
                    if live_ts > 0:
                        updated_ms = live_ts
                    live_crt = _iso_to_ms(str(meta.get("createTime") or ""))
                    if meta.get("projectId"):
                        pid = str(meta["projectId"])
                    pinned = bool(ann.get("pinned"))
                    starred = bool(ann.get("starred"))
                    archived = bool(ann.get("archived"))
                    if st.get("runState") == "RUN_STATE_RUNNING":
                        status = "RUNNING"
                else:
                    live_crt = 0
                if live_crt > 0:
                    created_ms = live_crt
                else:
                    first_tr = self._first_transcript_timestamp_ms(cid)
                    if first_tr > 0:
                        created_ms = first_tr
                    else:
                        lui = _iso_to_ms(r["last_user_input_time"])
                        created_ms = min(lui, updated_ms) if (lui > 0 and updated_ms > 0) else (lui or updated_ms)
                seen_ids.add(cid)
                out.append(
                    {
                        "app_kind": APP_ANTIGRAVITY,
                        "native_id": cid,
                        "title": title,
                        "preview": (r["preview"] or "")[:240],
                        "workspace_path": primary_ws,
                        "workspaces": ws_list,
                        "originator": r["source"] or "Antigravity App",
                        "project_id": pid,
                        "step_count": int(r["step_count"] or 0),
                        "model": "",
                        "updated_at_ms": updated_ms,
                        "created_at_ms": created_ms,
                        "native_active": "RUNNING" in status,
                        "pinned": pinned,
                        "starred": starred,
                        "archived": archived,
                    }
                )
            # Also include very fresh live conversations not yet flushed to conversation_summaries.db
            if live_map is not None and not norm_filter:
                q_low = query.strip().lower()
                for cid, lc in live_map.items():
                    if cid in seen_ids:
                        continue
                    ann = lc.get("annotations") or {}
                    st = lc.get("state") or {}
                    meta = lc.get("metadata") or {}
                    title = str(ann.get("title") or st.get("summary") or cid[:8]).strip()[:160]
                    if q_low and q_low not in title.lower() and q_low not in cid.lower():
                        continue
                    upd_ms = _iso_to_ms(str(st.get("updateTime") or "")) or _iso_to_ms(str(meta.get("createTime") or ""))
                    out.append(
                        {
                            "app_kind": APP_ANTIGRAVITY,
                            "native_id": cid,
                            "title": title,
                            "preview": "",
                            "workspace_path": "",
                            "workspaces": [],
                            "originator": "Antigravity App",
                            "project_id": str(meta.get("projectId") or ""),
                            "step_count": 0,
                            "model": "",
                            "updated_at_ms": upd_ms,
                            "created_at_ms": _iso_to_ms(str(meta.get("createTime") or "")) or upd_ms,
                            "native_active": st.get("runState") == "RUN_STATE_RUNNING",
                            "pinned": bool(ann.get("pinned")),
                            "starred": bool(ann.get("starred")),
                            "archived": bool(ann.get("archived")),
                        }
                    )
            out.sort(key=lambda item: int(item.get("updated_at_ms") or 0), reverse=True)
            return out[:limit]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def get_conversation_meta(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        conn = _open_ro_sqlite(self.config.agy_summaries_db)
        if conn is None:
            return None
        try:
            r = conn.execute(
                """
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris, status, source, project_id, last_user_input_time
                  FROM conversation_summaries
                 WHERE conversation_id = ?
                """,
                (conversation_id,),
            ).fetchone()
            if not r:
                return None
            ws_list = self._parse_workspace_uris(r["workspace_uris"])
            updated_ms = _iso_to_ms(r["last_modified_time"])
            created_ms = 0
            live_map = self.list_live_conversations(include_archived=False)
            if live_map is not None and conversation_id in live_map:
                lc = live_map[conversation_id]
                live_crt = _iso_to_ms(str((lc.get("metadata") or {}).get("createTime") or ""))
                live_upd = _iso_to_ms(str((lc.get("state") or {}).get("updateTime") or ""))
                if live_crt > 0:
                    created_ms = live_crt
                if live_upd > 0:
                    updated_ms = max(updated_ms, live_upd)
            if created_ms <= 0:
                created_ms = self._first_transcript_timestamp_ms(conversation_id)
            if created_ms <= 0:
                lui = _iso_to_ms(r["last_user_input_time"])
                created_ms = min(lui, updated_ms) if (lui > 0 and updated_ms > 0) else (lui or updated_ms)
            return {
                "app_kind": APP_ANTIGRAVITY,
                "native_id": str(r["conversation_id"]),
                "title": (r["title"] or r["preview"] or conversation_id[:8]).strip()[:160],
                "preview": (r["preview"] or "")[:240],
                "workspace_path": ws_list[0] if ws_list else "",
                "workspaces": ws_list,
                "originator": r["source"] or "Antigravity App",
                "project_id": r["project_id"] or "",
                "step_count": int(r["step_count"] or 0),
                "model": "",
                "updated_at_ms": updated_ms,
                "created_at_ms": created_ms,
                "native_active": "RUNNING" in str(r["status"] or ""),
            }
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Transcript Harvesting (brain/<id>/.system_generated/logs/transcript.jsonl)
    # ------------------------------------------------------------------

    def transcript_path(self, conversation_id: str) -> Optional[Path]:
        base = self.config.agy_brain_dir / conversation_id / ".system_generated" / "logs"
        for name in ("transcript.jsonl", "transcript_full.jsonl"):
            p = base / name
            if p.is_file():
                return p
        return None

    def _first_transcript_timestamp_ms(self, conversation_id: str) -> int:
        """Read the earliest valid step timestamp from the head of transcript.jsonl (cached)."""
        cached = self._first_ts_cache.get(conversation_id)
        if cached is not None and cached > 0:
            return cached
        tpath = self.transcript_path(conversation_id)
        if tpath is None:
            return 0
        try:
            with open(tpath, "r", encoding="utf-8", errors="replace") as fh:
                for idx, line in enumerate(fh):
                    if idx >= 40:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("type") == "USER_INPUT" and str(obj.get("source") or "") == "SYSTEM_SDK":
                        continue
                    ts = _iso_to_ms(obj.get("created_at"))
                    if ts > 0:
                        self._first_ts_cache[conversation_id] = ts
                        return ts
        except OSError:
            pass
        return 0

    def read_conversation_events(
        self,
        conversation_id: str,
        limit: int = 300,
        explicit_transcript_path: Optional[str] = None,
        skip_user_hashes: Optional[set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Parse Antigravity transcript.jsonl into normalized chronological bridge events."""
        tpath = Path(explicit_transcript_path) if explicit_transcript_path and os.path.isfile(explicit_transcript_path) else self.transcript_path(conversation_id)
        if tpath is None:
            return []

        frozen_skips = frozenset(skip_user_hashes) if skip_user_hashes else frozenset()
        cache_key = (str(tpath), int(limit))
        st_mtime_ns = 0
        st_size = 0
        try:
            st = tpath.stat()
            st_mtime_ns = int(st.st_mtime_ns)
            st_size = int(st.st_size)
            cached = self._transcript_events_cache.get(cache_key)
            if (
                cached is not None
                and cached[0] == st_mtime_ns
                and cached[1] == st_size
                and cached[2] == frozen_skips
            ):
                return [dict(ev) for ev in cached[3]]
        except OSError:
            return []

        meta = self.get_conversation_meta(conversation_id)
        origin_client = (meta or {}).get("originator") or "Antigravity App"
        is_running_mid_turn = bool((meta or {}).get("native_active")) and not explicit_transcript_path
        fallback_ts_ms = int((meta or {}).get("created_at_ms") or (meta or {}).get("updated_at_ms") or 0)

        events: List[Dict[str, Any]] = []
        tool_buf: List[str] = []
        files_buf: List[str] = []
        last_tool_step = 0
        last_tool_ts = 0
        last_emitted_ts = 0
        last_model = ""

        def _normalize_step_ts(raw_ms: int) -> int:
            """Keep step timestamps authentic yet strictly monotonic in transcript order.

            Antigravity records enqueue time on queued USER_INPUT steps, which can predate
            the preceding PLANNER_RESPONSE completion time. Clamping to `last_emitted_ts + 1000`
            preserves exact turn execution order and prevents causal_order sorting from swapping
            the next user prompt ahead of the previous assistant reply.
            """
            nonlocal last_emitted_ts
            eff = int(raw_ms or 0)
            if eff <= 0:
                eff = (last_emitted_ts + 1000) if last_emitted_ts > 0 else fallback_ts_ms
            elif last_emitted_ts > 0 and eff < last_emitted_ts:
                eff = last_emitted_ts + 1000
            if eff > last_emitted_ts:
                last_emitted_ts = eff
            return eff

        def flush_tools() -> None:
            nonlocal tool_buf, files_buf
            if not tool_buf and not files_buf:
                return
            lines = tool_buf[:12]
            if len(tool_buf) > 12:
                lines.append(f"... (+{len(tool_buf) - 12} more tool calls)")
            events.append(
                {
                    "dedup_key": f"agy:{conversation_id}:tools:{last_tool_step}",
                    "origin_app": APP_ANTIGRAVITY,
                    "origin_native_id": conversation_id,
                    "origin_client": origin_client,
                    "model": last_model,
                    "turn_id": f"step-{last_tool_step}",
                    "role": "tool_summary",
                    "content_md": "\n".join(lines),
                    "changed_files": sorted(set(files_buf)),
                    "raw_ref": f"transcript:{conversation_id}:step={last_tool_step}",
                    "created_at_ms": last_tool_ts,
                }
            )
            tool_buf = []
            files_buf = []

        try:
            with open(tpath, "r", encoding="utf-8", errors="replace") as fh:
                for line_no, line in enumerate(fh, start=1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    stype = str(obj.get("type") or "")
                    step_idx = int(obj.get("step_index") if obj.get("step_index") is not None else line_no)
                    raw_ts_ms = _iso_to_ms(obj.get("created_at"))

                    if stype == "USER_INPUT":
                        flush_tools()
                        # Hook-injected mirrored user bubbles carry source == "SYSTEM_SDK"; never echo them back!
                        if str(obj.get("source") or "") == "SYSTEM_SDK":
                            continue
                        content = _clean_agy_user_input(str(obj.get("content") or ""))
                        if not content or has_bridge_marker(content):
                            continue
                        if skip_user_hashes and hash_user_text(content) in skip_user_hashes:
                            continue
                        ts_ms = _normalize_step_ts(raw_ts_ms)
                        events.append(
                            {
                                "dedup_key": f"agy:{conversation_id}:step:{step_idx}",
                                "origin_app": APP_ANTIGRAVITY,
                                "origin_native_id": conversation_id,
                                "origin_client": origin_client,
                                "model": last_model,
                                "turn_id": f"step-{step_idx}",
                                "role": "user",
                                "content_md": content,
                                "changed_files": [],
                                "raw_ref": f"transcript:{conversation_id}:step={step_idx}",
                                "created_at_ms": ts_ms,
                            }
                        )
                    elif stype == "PLANNER_RESPONSE":
                        model = str(obj.get("model") or last_model)
                        if model:
                            last_model = model
                        tcalls = obj.get("tool_calls") or []
                        step_ts_ms = 0
                        for tc in tcalls:
                            if not isinstance(tc, dict):
                                continue
                            tname = str(tc.get("name") or "")
                            if tname.startswith("mcp_codex-agy-bridge") or tname in ("update_focus", "update_steps"):
                                continue
                            args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                            if tname in ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content"):
                                fpath = args.get("Path") or args.get("TargetFile")
                                if fpath:
                                    files_buf.append(str(fpath))
                                    tool_buf.append(f"{tname}: {fpath}")
                            elif tname == "run_command":
                                cmd = str(args.get("CommandLine") or "").strip().splitlines()[0] if args.get("CommandLine") else ""
                                tool_buf.append(f"$ {cmd[:140]}")
                            elif tname:
                                tool_buf.append(f"tool:{tname}")
                            if step_ts_ms <= 0:
                                step_ts_ms = _normalize_step_ts(raw_ts_ms)
                            last_tool_step = step_idx
                            last_tool_ts = step_ts_ms

                        content = str(obj.get("content") or "").strip()
                        if content and not has_bridge_marker(content):
                            flush_tools()
                            ts_ms = step_ts_ms if step_ts_ms > 0 else _normalize_step_ts(raw_ts_ms)
                            events.append(
                                {
                                    "dedup_key": f"agy:{conversation_id}:step:{step_idx}",
                                    "origin_app": APP_ANTIGRAVITY,
                                    "origin_native_id": conversation_id,
                                    "origin_client": origin_client,
                                    "model": model,
                                    "turn_id": f"step-{step_idx}",
                                    "role": "assistant",
                                    "content_md": content,
                                    "changed_files": [],
                                    "raw_ref": f"transcript:{conversation_id}:step={step_idx}",
                                    "created_at_ms": ts_ms,
                                }
                            )
        except OSError:
            return []

        # Do not flush trailing in-flight tool_buf while an Antigravity turn is still actively RUNNING
        # (prevents Auto-Sync from recording redundant tools:5, tools:8, tools:12 snapshots mid-turn).
        if not is_running_mid_turn:
            flush_tools()
        trimmed = events[-limit:]
        if st_size > 0 and not is_running_mid_turn:
            if len(self._transcript_events_cache) > 256:
                self._transcript_events_cache.clear()
            self._transcript_events_cache[cache_key] = (
                st_mtime_ns,
                st_size,
                frozen_skips,
                [dict(ev) for ev in trimmed],
            )
        return trimmed

    def hydrate_pointer_events(
        self,
        conversation_id: str,
        target_events: List[Dict[str, Any]],
    ) -> None:
        """Populate `content_md` & `changed_files` on pointer-only events directly from Antigravity transcript.jsonl."""
        if not target_events:
            return
        full_events = self.read_conversation_events(conversation_id, limit=100_000)
        if not full_events:
            return
        by_key = {str(e["dedup_key"]): e for e in full_events}
        by_ref = {str(e["raw_ref"]): e for e in full_events if e.get("raw_ref")}
        for ev in target_events:
            src = by_key.get(str(ev.get("dedup_key") or "")) or by_ref.get(str(ev.get("raw_ref") or ""))
            if src is not None:
                ev["content_md"] = strip_nul_and_surrogates(redact_secrets(str(src.get("content_md") or "")))
                ev["changed_files"] = list(src.get("changed_files") or [])

    @staticmethod
    def _parse_workspace_uris(raw: Any) -> List[str]:
        if not raw:
            return []
        try:
            items = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(items, list):
                return []
            return [normalize_workspace_path(str(u)) for u in items if u]
        except json.JSONDecodeError:
            return []
