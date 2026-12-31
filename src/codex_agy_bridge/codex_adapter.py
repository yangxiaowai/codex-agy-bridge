"""Codex local storage reader, native writer-lock detector, and app-server RPC client."""

from __future__ import annotations

import datetime
import errno
import fcntl
import json
import os
import re
import select
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import APP_CODEX, __version__
from .config import BridgeConfig, normalize_workspace_path
from .security import (
    BRIDGE_MIRROR_MSG_PREFIX,
    BRIDGE_MIRROR_TURN_PREFIX,
    format_codex_mirror_turn,
    group_events_into_mirror_turns,
    has_bridge_marker,
    is_bridge_mirror_id,
    redact_secrets,
    strip_nul_and_surrogates,
)


_SHELL_WRAP_RE = re.compile(r"^(?:/bin/(?:z|ba|da)?sh|zsh|bash|sh)\s+-(?:lc|c)\s+(.+)$", re.DOTALL)
_CODEX_SYS_WRAPPER_PREFIXES = (
    "<environment_context>",
    "<permissions",
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
    "<collaboration_mode>",
    "<turn_aborted>",
)


def _is_codex_system_wrapper_text(text: str) -> bool:
    s = (text or "").lstrip()
    return any(s.startswith(prefix) for prefix in _CODEX_SYS_WRAPPER_PREFIXES)


def _clean_shell_command(cmd: str) -> str:
    s = (cmd or "").strip()
    m = _SHELL_WRAP_RE.match(s)
    if m:
        inner = m.group(1).strip()
        if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"'):
            inner = inner[1:-1]
        s = inner.strip()
    return s.splitlines()[0][:180] if s else ""
def _ms_to_iso_z(ts_ms: int) -> str:
    try:
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
    except (OSError, ValueError, OverflowError):
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _iso_to_ms(value: Optional[str]) -> int:
    if not value:
        return 0
    try:
        s = value.replace("Z", "+00:00")
        return int(datetime.datetime.fromisoformat(s).timestamp() * 1000)
    except (ValueError, TypeError):
        return 0


_HARVESTABLE_CODEX_ITEM_TYPES = (
    "userMessage",
    "agentMessage",
    "commandExecution",
    "fileChange",
    "mcpToolCall",
    "webSearch",
    "imageView",
    "subAgentActivity",
    "collabAgentToolCall",
)
_SQLITE_JSON_PROBED: Optional[bool] = None


def _has_sqlite_json(conn: sqlite3.Connection) -> bool:
    global _SQLITE_JSON_PROBED
    if _SQLITE_JSON_PROBED is not None:
        return _SQLITE_JSON_PROBED
    try:
        val = conn.execute("SELECT json_extract('{\"ok\":1}', '$.ok')").fetchone()
        _SQLITE_JSON_PROBED = bool(val and val[0] == 1)
    except sqlite3.Error:
        _SQLITE_JSON_PROBED = False
    return _SQLITE_JSON_PROBED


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


class CodexAdapter:
    """Interfaces with Codex local databases, rollouts, locks, and app-server RPC."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self._events_cache: Dict[
            Tuple[str, int, bool],
            Tuple[Tuple[int, int, Tuple[Tuple[str, str, str], ...]], List[Dict[str, Any]]],
        ] = {}

    def _invalidate_thread_cache(self, thread_id: str) -> None:
        if not self._events_cache:
            return
        stale_keys = [k for k in self._events_cache if k[0] == thread_id]
        for k in stale_keys:
            self._events_cache.pop(k, None)

    # ------------------------------------------------------------------
    # Native Writer Lock Detection (~/.codex/thread-writer-locks/<id>.lock)
    # ------------------------------------------------------------------

    def is_thread_writer_locked(self, thread_id: str) -> Optional[bool]:
        """Non-invasively check whether another Codex process holds the writer flock.

        Returns True if actively locked, False if lock file exists and is unlocked,
        or None if no lock file exists (e.g. standalone/pre-turn state).
        """
        lock_path = self.config.codex_writer_locks_dir / f"{thread_id}.lock"
        if not lock_path.exists():
            return None
        fd = -1
        try:
            fd = os.open(str(lock_path), os.O_RDONLY)
            try:
                # Shared non-blocking lock fails with EWOULDBLOCK iff an exclusive writer holds it
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                return False
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    return True
                return None
        except OSError:
            return None
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Thread Discovery (Read-Only from state_5.sqlite)
    # ------------------------------------------------------------------

    def list_projects(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Read Codex native projects + roots from state_5.sqlite (strictly read-only)."""
        conn = _open_ro_sqlite(self.config.codex_state_db)
        if conn is None:
            return []
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "projects" not in tables:
                return []
            rows = conn.execute(
                """
                SELECT id, name, created_at_ms, updated_at_ms
                  FROM projects
                 ORDER BY updated_at_ms DESC
                 LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            roots_map: Dict[str, List[str]] = {}
            if "project_roots" in tables:
                for rr in conn.execute(
                    "SELECT project_id, path FROM project_roots ORDER BY position ASC"
                ).fetchall():
                    pid = str(rr["project_id"])
                    norm = normalize_workspace_path(rr["path"])
                    if norm:
                        roots_map.setdefault(pid, []).append(norm)
            out: List[Dict[str, Any]] = []
            for r in rows:
                pid = str(r["id"])
                roots = roots_map.get(pid, [])
                name = str(r["name"] or "").strip()
                if not name and roots:
                    name = roots[0].rstrip("/").split("/")[-1]
                out.append(
                    {
                        "app_kind": APP_CODEX,
                        "project_id": pid,
                        "name": name,
                        "roots": roots,
                        "created_at_ms": int(r["created_at_ms"] or 0),
                        "updated_at_ms": int(r["updated_at_ms"] or 0),
                    }
                )
            return out
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def ensure_project(self, name: str, roots: List[str]) -> Dict[str, Any]:
        """Ensure a Codex project exists for the given name & workspace roots via official `project/create`."""
        norm_roots = [normalize_workspace_path(r) for r in roots if normalize_workspace_path(r)]
        clean_name = strip_nul_and_surrogates(name).strip()[:120]
        if not clean_name and norm_roots:
            clean_name = norm_roots[0].rstrip("/").split("/")[-1]
        if not norm_roots or not clean_name:
            return {"ok": False, "error": "name and at least one root path required"}

        existing = self.list_projects(limit=200)
        for p in existing:
            p_roots = set(p.get("roots") or [])
            if p_roots & set(norm_roots) or (p.get("name", "").strip().lower() == clean_name.lower()):
                return {"ok": True, "created": False, "project_id": p["project_id"], "name": p["name"], "roots": p["roots"]}

        if not self.config.codex_bin:
            return {"ok": False, "error": "codex binary not found"}

        key_seed = f"{clean_name.lower()}::{'|'.join(sorted(norm_roots))}"
        idem_key = f"codex-agy-bridge-{abs(hash(key_seed))}"
        results, err = self._run_rpc_session(
            [
                (
                    "project/create",
                    {
                        "idempotencyKey": idem_key,
                        "name": clean_name,
                        "roots": [{"path": r} for r in norm_roots],
                    },
                )
            ],
            timeout_sec=12.0,
        )
        if err or not results:
            return {"ok": False, "error": err or "project/create returned empty result"}
        proj = (results[0].get("result") or {}).get("project") or (results[0].get("result") or {})
        pid = str(proj.get("id") or proj.get("projectId") or "")
        return {"ok": bool(pid), "created": True, "project_id": pid, "name": clean_name, "roots": norm_roots}

    def list_threads(
        self,
        workspace_path: Optional[str] = None,
        query: str = "",
        include_archived: bool = False,
        include_subagents: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        conn = _open_ro_sqlite(self.config.codex_state_db)
        if conn is None:
            return []
        try:
            clauses = []
            params: List[Any] = []
            if not include_archived:
                clauses.append("archived = 0")
            if not include_subagents:
                clauses.append("(thread_source IS NULL OR thread_source != 'subagent')")
                clauses.append("source NOT LIKE '{\"subagent\"%'")
            if query:
                like = f"%{query}%"
                clauses.append("(title LIKE ? OR preview LIKE ? OR name LIKE ? OR id LIKE ?)")
                params.extend([like, like, like, like])
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            norm_filter = normalize_workspace_path(workspace_path) if workspace_path else ""
            sql_limit = int(limit * 6) if norm_filter else int(limit)
            params.append(sql_limit)
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
            pinned_sel = ", COALESCE(is_pinned, 0) AS is_pinned" if "is_pinned" in cols else ", 0 AS is_pinned"
            rows = conn.execute(
                f"""
                SELECT id, rollout_path, created_at, updated_at, created_at_ms, updated_at_ms,
                       source, thread_source, originator, model_provider, model, cwd,
                       title, name, preview, first_user_message, archived, history_mode, tokens_used{pinned_sel}
                  FROM threads
                  {where}
                 ORDER BY COALESCE(updated_at_ms, updated_at * 1000) DESC
                 LIMIT ?
                """,
                params,
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                norm_cwd = normalize_workspace_path(r["cwd"])
                if norm_filter and norm_cwd != norm_filter:
                    continue
                tid = str(r["id"])
                updated_ms = int(r["updated_at_ms"] or (int(r["updated_at"] or 0) * 1000))
                created_ms = int(r["created_at_ms"] or (int(r["created_at"] or 0) * 1000))
                title = (r["name"] or r["title"] or r["preview"] or r["first_user_message"] or tid[:8]).strip()
                out.append(
                    {
                        "app_kind": APP_CODEX,
                        "native_id": tid,
                        "title": title[:160],
                        "preview": (r["preview"] or r["first_user_message"] or "")[:240],
                        "workspace_path": norm_cwd,
                        "originator": r["originator"] or r["source"] or "Codex",
                        "source": r["source"] or "",
                        "model": r["model"] or "",
                        "rollout_path": r["rollout_path"] or "",
                        "archived": bool(r["archived"]),
                        "pinned": bool(r["is_pinned"]),
                        "tokens_used": int(r["tokens_used"] or 0),
                        "created_at_ms": created_ms,
                        "updated_at_ms": updated_ms,
                        "native_active": bool(self.is_thread_writer_locked(tid)),
                    }
                )
                if len(out) >= limit:
                    break
            return out
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def get_thread_meta(self, thread_id: str) -> Optional[Dict[str, Any]]:
        conn = _open_ro_sqlite(self.config.codex_state_db)
        if conn is None:
            return None
        try:
            r = conn.execute(
                """
                SELECT id, rollout_path, created_at, updated_at, created_at_ms, updated_at_ms,
                       source, thread_source, originator, model_provider, model, cwd,
                       title, name, preview, first_user_message, archived
                  FROM threads WHERE id = ?
                """,
                (thread_id,),
            ).fetchone()
            if not r:
                return None
            updated_ms = int(r["updated_at_ms"] or (int(r["updated_at"] or 0) * 1000))
            created_ms = int(r["created_at_ms"] or (int(r["created_at"] or 0) * 1000))
            title = (r["name"] or r["title"] or r["preview"] or r["first_user_message"] or thread_id[:8]).strip()
            return {
                "app_kind": APP_CODEX,
                "native_id": str(r["id"]),
                "title": title[:160],
                "preview": (r["preview"] or r["first_user_message"] or "")[:240],
                "workspace_path": normalize_workspace_path(r["cwd"]),
                "originator": r["originator"] or r["source"] or "Codex",
                "model": r["model"] or "",
                "rollout_path": r["rollout_path"] or "",
                "archived": bool(r["archived"]),
                "created_at_ms": created_ms,
                "updated_at_ms": updated_ms,
                "native_active": bool(self.is_thread_writer_locked(thread_id)),
            }
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Event Harvesting (thread_history_1.sqlite primary, rollout JSONL fallback)
    # ------------------------------------------------------------------

    def read_thread_events(
        self,
        thread_id: str,
        limit: int = 300,
    ) -> List[Dict[str, Any]]:
        """Read normalized chronological events for a Codex thread."""
        # Fast path: check history DB with O(1) ordinal probe before querying state_5.sqlite metadata
        events = self._read_from_history_db(thread_id, "", "", limit)
        if events:
            return events
        meta = self.get_thread_meta(thread_id)
        origin_client = (meta or {}).get("originator") or "Codex"
        model = (meta or {}).get("model") or ""
        rollout_path = (meta or {}).get("rollout_path") or ""
        if rollout_path and os.path.isfile(rollout_path):
            return self._read_from_rollout_file(thread_id, Path(rollout_path), origin_client, model, limit)
        # Try scanning sessions dir by thread_id suffix
        sessions_dir = self.config.codex_home / "sessions"
        if sessions_dir.is_dir():
            for match in sessions_dir.rglob(f"*{thread_id}.jsonl"):
                return self._read_from_rollout_file(thread_id, match, origin_client, model, limit)
        return []

    def hydrate_pointer_events(
        self,
        thread_id: str,
        target_events: List[Dict[str, Any]],
    ) -> None:
        """Populate `content_md` & `changed_files` on pointer-only events directly from Codex's local DB/rollout."""
        if not target_events:
            return

        # 1. Fast warm-cache hit for recent turns
        recent = self.read_thread_events(thread_id, limit=300)
        by_key = {str(e["dedup_key"]): e for e in recent}
        by_ref = {str(e["raw_ref"]): e for e in recent if e.get("raw_ref")}
        missing: List[Dict[str, Any]] = []
        for ev in target_events:
            src = by_key.get(str(ev.get("dedup_key") or "")) or by_ref.get(str(ev.get("raw_ref") or ""))
            if src is not None:
                ev["content_md"] = strip_nul_and_surrogates(redact_secrets(str(src.get("content_md") or "")))
                ev["changed_files"] = list(src.get("changed_files") or [])
            else:
                missing.append(ev)

        if not missing:
            return

        # 2. Rollout-backed older events
        rollout_missing = [e for e in missing if str(e.get("raw_ref") or "").startswith("rollout:")]
        if rollout_missing:
            found_rf = self.resolve_rollout_file(thread_id)
            if found_rf is not None and not found_rf[1]:
                full_ro = self._read_from_rollout_file(thread_id, found_rf[0], "Codex", "", 100_000)
                ro_by_key = {str(e["dedup_key"]): e for e in full_ro}
                ro_by_ref = {str(e["raw_ref"]): e for e in full_ro if e.get("raw_ref")}
                for ev in rollout_missing:
                    src = ro_by_key.get(str(ev.get("dedup_key") or "")) or ro_by_ref.get(str(ev.get("raw_ref") or ""))
                    if src is not None:
                        ev["content_md"] = strip_nul_and_surrogates(redact_secrets(str(src.get("content_md") or "")))
                        ev["changed_files"] = list(src.get("changed_files") or [])

        # 3. Direct indexed B-tree lookup in thread_history_1.sqlite for older thread_items turns
        db_missing = [e for e in missing if not e.get("content_md") and str(e.get("raw_ref") or "").startswith("thread_items:")]
        if not db_missing:
            return
        conn = _open_ro_sqlite(self.config.codex_history_db)
        if conn is None:
            return
        try:
            msg_ords: Dict[int, List[Dict[str, Any]]] = {}
            tool_turns: Dict[str, List[Dict[str, Any]]] = {}
            for ev in db_missing:
                rref = str(ev.get("raw_ref") or "")
                role = str(ev.get("role") or "")
                if role == "tool_summary" and ev.get("turn_id"):
                    tool_turns.setdefault(str(ev["turn_id"]), []).append(ev)
                elif "ord=" in rref:
                    try:
                        ord_num = int(rref.rsplit("ord=", 1)[-1])
                        msg_ords.setdefault(ord_num, []).append(ev)
                    except ValueError:
                        pass

            if msg_ords:
                ords = sorted(msg_ords.keys())
                ph = ",".join("?" for _ in ords)
                for r in conn.execute(
                    f"SELECT rollout_ordinal, item_type, item_json FROM thread_items WHERE thread_id = ? AND rollout_ordinal IN ({ph})",
                    (thread_id, *ords),
                ):
                    ord_v = int(r["rollout_ordinal"] or 0)
                    itype = str(r["item_type"] or "")
                    try:
                        pl = json.loads(r["item_json"])
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(pl, dict):
                        continue
                    txt = (
                        self._extract_codex_user_text(pl)
                        if itype == "userMessage"
                        else str(pl.get("text") or "").strip()
                    )
                    clean = strip_nul_and_surrogates(redact_secrets(txt))
                    for ev in msg_ords.get(ord_v, []):
                        ev["content_md"] = clean

            if tool_turns:
                tids = sorted(tool_turns.keys())
                ph_t = ",".join("?" for _ in tids)
                if _has_sqlite_json(conn):
                    j_expr = """
                        CASE
                          WHEN LENGTH(item_json) <= 2048 OR item_type = 'fileChange' THEN item_json
                          WHEN item_type = 'commandExecution' THEN json_object(
                            'command', SUBSTR(COALESCE(json_extract(item_json, '$.command'), ''), 1, 320),
                            'exitCode', json_extract(item_json, '$.exitCode'),
                            'durationMs', json_extract(item_json, '$.durationMs'),
                            'status', json_extract(item_json, '$.status'),
                            'commandActions', json_extract(item_json, '$.commandActions')
                          )
                          WHEN item_type = 'mcpToolCall' THEN json_object(
                            'server', json_extract(item_json, '$.server'),
                            'tool', json_extract(item_json, '$.tool'),
                            'durationMs', json_extract(item_json, '$.durationMs')
                          )
                          ELSE item_json
                        END AS item_json
                    """
                else:
                    j_expr = "item_json"
                per_turn_lines: Dict[str, List[str]] = {}
                per_turn_files: Dict[str, List[str]] = {}
                for r in conn.execute(
                    f"""
                    SELECT turn_id, item_type, {j_expr}
                      FROM thread_items
                     WHERE thread_id = ? AND turn_id IN ({ph_t})
                     ORDER BY rollout_ordinal ASC
                    """,
                    (thread_id, *tids),
                ):
                    t_id = str(r["turn_id"] or "")
                    itype = str(r["item_type"] or "")
                    try:
                        pl = json.loads(r["item_json"])
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(pl, dict):
                        continue
                    lines_b = per_turn_lines.setdefault(t_id, [])
                    files_b = per_turn_files.setdefault(t_id, [])
                    if itype == "commandExecution":
                        cmd = _clean_shell_command(str(pl.get("command") or ""))
                        lines_b.append(f"run_command: {cmd}")
                    elif itype == "fileChange":
                        for ch in pl.get("changes") or []:
                            if isinstance(ch, dict):
                                p = ch.get("path") or ch.get("filePath") or ch.get("newPath")
                                if p:
                                    files_b.append(str(p))
                                    lines_b.append(f"edit_file: {p}")
                    elif itype == "mcpToolCall":
                        srv = str(pl.get("server") or "")
                        tl = str(pl.get("tool") or "")
                        if srv != "codex_agy_bridge":
                            lines_b.append(f"call_mcp_tool: {srv}/{tl}")
                    elif itype == "webSearch":
                        lines_b.append(f"search_web: {str(pl.get('query') or 'web query')[:140]}")
                for t_id, ev_list in tool_turns.items():
                    lns = per_turn_lines.get(t_id) or []
                    fls = sorted(set(per_turn_files.get(t_id) or []))
                    summary = lns[:30] + ([f"... (+{len(lns) - 30} more steps)"] if len(lns) > 30 else [])
                    clean_s = strip_nul_and_surrogates(redact_secrets("\n".join(summary)))
                    for ev in ev_list:
                        ev["content_md"] = clean_s
                        ev["changed_files"] = list(fls)
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    def get_in_progress_turn_ids(self, thread_id: str) -> set[str]:
        """Return turn_ids currently marked `inProgress` in Codex thread_history_1.sqlite (RO)."""
        conn = _open_ro_sqlite(self.config.codex_history_db)
        if conn is None:
            return set()
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "thread_turns" not in tables:
                return set()
            rows = conn.execute(
                "SELECT turn_id FROM thread_turns WHERE thread_id = ? AND status = 'inProgress'",
                (thread_id,),
            ).fetchall()
            return {str(r["turn_id"]) for r in rows if r["turn_id"]}
        except sqlite3.Error:
            return set()
        finally:
            conn.close()

    def get_all_in_progress_thread_ids(self) -> set[str]:
        """Return all Codex thread_ids with an actively executing `inProgress` turn in one O(1) query."""
        conn = _open_ro_sqlite(self.config.codex_history_db)
        if conn is None:
            return set()
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "thread_turns" not in tables:
                return set()
            rows = conn.execute(
                "SELECT DISTINCT thread_id FROM thread_turns WHERE status = 'inProgress'"
            ).fetchall()
            return {str(r[0]) for r in rows if r[0]}
        except sqlite3.Error:
            return set()
        finally:
            conn.close()

    def _read_from_history_db(
        self,
        thread_id: str,
        origin_client: str,
        model: str,
        limit: int,
        include_in_progress: bool = False,
    ) -> List[Dict[str, Any]]:
        conn = _open_ro_sqlite(self.config.codex_history_db)
        if conn is None:
            return []
        try:
            # Check thread_turns for turn-atomic boundaries:
            # 1) Skip `inProgress` turns by default so Auto-Sync never slices a running Codex turn
            #    into repeated mid-turn fragments.
            # 2) Track `final_agent_item_id` so intermediate mid-turn commentary folds cleanly into
            #    the turn's collapsed tool/progress summary rather than cluttering the chat stream.
            in_progress_turns: set[str] = set()
            interrupted_turns: set[str] = set()
            final_agent_ids: Dict[str, str] = {}
            turn_sig_list: List[Tuple[str, str, str]] = []
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "thread_turns" in tables:
                trows = conn.execute(
                    "SELECT turn_id, status, final_agent_item_id FROM thread_turns WHERE thread_id = ?",
                    (thread_id,),
                ).fetchall()
                for tr in trows:
                    tid_k = str(tr["turn_id"] or "")
                    if not tid_k:
                        continue
                    st_v = str(tr["status"] or "")
                    fa_v = str(tr["final_agent_item_id"] or "")
                    turn_sig_list.append((tid_k, st_v, fa_v))
                    if not include_in_progress and st_v == "inProgress":
                        in_progress_turns.add(tid_k)
                    elif st_v.lower() in ("interrupted", "failed", "aborted", "cancelled"):
                        interrupted_turns.add(tid_k)
                    if fa_v:
                        final_agent_ids[tid_k] = fa_v

            # Fast O(1) rightmost B-tree leaf probe on idx_thread_items_page (thread_id, rollout_ordinal)
            max_row = conn.execute(
                "SELECT rollout_ordinal FROM thread_items WHERE thread_id = ? ORDER BY rollout_ordinal DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
            if max_row is None or max_row[0] is None:
                return []
            max_ord = int(max_row[0])

            turn_sig_list.sort()
            cache_key = (thread_id, int(limit), bool(include_in_progress))
            cache_sig = (max_ord, len(turn_sig_list), tuple(turn_sig_list))
            cached = self._events_cache.get(cache_key)
            if cached is not None and cached[0] == cache_sig:
                return [dict(ev) for ev in cached[1]]

            if not origin_client and not model:
                meta = self.get_thread_meta(thread_id)
                origin_client = (meta or {}).get("originator") or "Codex"
                model = (meta or {}).get("model") or ""
            elif not origin_client:
                origin_client = "Codex"

            # Bound huge threads (e.g. 200k+ tool items) cleanly at a recent userMessage turn boundary,
            # and restrict heavy tool-item scanning to the recent tail while keeping ALL user/agent messages!
            min_ord = 0
            tool_min_ord = 0
            if max_ord > max(int(limit) * 10, 2000):
                turn_window = max(60, min(int(limit), 120))
                bnd = conn.execute(
                    """
                    SELECT rollout_ordinal
                      FROM thread_items
                     WHERE thread_id = ? AND item_type = 'userMessage'
                     ORDER BY rollout_ordinal DESC
                     LIMIT 1 OFFSET ?
                    """,
                    (thread_id, turn_window),
                ).fetchone()
                if bnd is not None and bnd[0] is not None:
                    min_ord = int(bnd[0])
                tool_min_ord = max(min_ord, max_ord - max(int(limit) * 12, 3000))

            # Project slim JSON for oversized commandExecution / mcpToolCall items so multi-hundred-MB
            # terminal outputs & MCP results are never copied from SQLite into Python memory!
            if _has_sqlite_json(conn):
                json_expr = """
                    CASE
                      WHEN LENGTH(item_json) <= 2048 OR item_type IN ('userMessage', 'agentMessage', 'fileChange')
                        THEN item_json
                      WHEN item_type = 'commandExecution'
                        THEN json_object(
                          'command', SUBSTR(COALESCE(json_extract(item_json, '$.command'), ''), 1, 320),
                          'exitCode', json_extract(item_json, '$.exitCode'),
                          'durationMs', json_extract(item_json, '$.durationMs'),
                          'status', json_extract(item_json, '$.status'),
                          'commandActions', json_extract(item_json, '$.commandActions')
                        )
                      WHEN item_type = 'mcpToolCall'
                        THEN json_object(
                          'server', json_extract(item_json, '$.server'),
                          'tool', json_extract(item_json, '$.tool'),
                          'durationMs', json_extract(item_json, '$.durationMs')
                        )
                      ELSE item_json
                    END AS item_json
                """
            else:
                json_expr = "item_json"

            type_placeholders = ",".join("?" for _ in _HARVESTABLE_CODEX_ITEM_TYPES)
            cur = conn.execute(
                f"""
                SELECT turn_id, item_id, rollout_ordinal, created_at_ms, item_type, {json_expr}
                  FROM thread_items
                 WHERE thread_id = ?
                   AND rollout_ordinal >= ?
                   AND item_type IN ({type_placeholders})
                   AND (rollout_ordinal >= ? OR item_type IN ('userMessage', 'agentMessage'))
                 ORDER BY rollout_ordinal ASC
                """,
                (thread_id, min_ord, *_HARVESTABLE_CODEX_ITEM_TYPES, tool_min_ord),
            )

            events: List[Dict[str, Any]] = []
            tool_buf: List[str] = []
            files_buf: List[str] = []
            last_tool_turn = ""
            last_tool_ts = 0
            last_tool_ord = 0

            def flush_tools() -> None:
                nonlocal tool_buf, files_buf
                if not tool_buf and not files_buf and last_tool_turn not in interrupted_turns:
                    return
                summary_lines = list(tool_buf[:30])
                if len(tool_buf) > 30:
                    summary_lines.append(f"... (+{len(tool_buf) - 30} more steps)")
                if last_tool_turn in interrupted_turns:
                    summary_lines.append("[Turn interrupted in Codex before final completion]")
                if not summary_lines and not files_buf:
                    return
                events.append(
                    {
                        "dedup_key": f"codex:{thread_id}:tools:{last_tool_turn}:{last_tool_ord}",
                        "origin_app": APP_CODEX,
                        "origin_native_id": thread_id,
                        "origin_client": origin_client,
                        "model": model,
                        "turn_id": last_tool_turn,
                        "role": "tool_summary",
                        "content_md": "\n".join(summary_lines),
                        "changed_files": sorted(set(files_buf)),
                        "raw_ref": f"thread_items:{thread_id}:ord={last_tool_ord}",
                        "created_at_ms": last_tool_ts,
                    }
                )
                tool_buf = []
                files_buf = []

            for r in cur:
                itype = str(r["item_type"] or "")
                turn_id = str(r["turn_id"] or "")
                item_id = str(r["item_id"] or "")
                if turn_id and turn_id in in_progress_turns:
                    continue
                if is_bridge_mirror_id(turn_id) or is_bridge_mirror_id(item_id):
                    continue
                ordinal = int(r["rollout_ordinal"] or 0)
                ts_ms = int(r["created_at_ms"] or 0)
                try:
                    payload = json.loads(r["item_json"])
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue

                if itype == "userMessage":
                    flush_tools()
                    text = self._extract_codex_user_text(payload)
                    if not text or has_bridge_marker(text) or _is_codex_system_wrapper_text(text):
                        continue
                    events.append(
                        {
                            "dedup_key": f"codex:{thread_id}:{item_id or ordinal}",
                            "origin_app": APP_CODEX,
                            "origin_native_id": thread_id,
                            "origin_client": origin_client,
                            "model": model,
                            "turn_id": turn_id,
                            "role": "user",
                            "content_md": text,
                            "changed_files": [],
                            "raw_ref": f"thread_items:{thread_id}:ord={ordinal}",
                            "created_at_ms": ts_ms,
                        }
                    )
                elif itype == "agentMessage":
                    text = str(payload.get("text") or "").strip()
                    if not text or has_bridge_marker(text):
                        continue
                    final_id = final_agent_ids.get(turn_id, "")
                    # Intermediate commentary emitted mid-turn before the final answer folds
                    # cleanly into the turn's collapsed execution log!
                    if final_id and item_id and item_id != final_id:
                        compact = " ".join(text.split())[:220]
                        if compact:
                            tool_buf.append(f"progress: {compact}")
                            last_tool_turn = turn_id
                            last_tool_ts = ts_ms
                            last_tool_ord = ordinal
                        continue
                    flush_tools()
                    events.append(
                        {
                            "dedup_key": f"codex:{thread_id}:{item_id or ordinal}",
                            "origin_app": APP_CODEX,
                            "origin_native_id": thread_id,
                            "origin_client": origin_client,
                            "model": model,
                            "turn_id": turn_id,
                            "role": "assistant",
                            "content_md": text,
                            "changed_files": [],
                            "raw_ref": f"thread_items:{thread_id}:ord={ordinal}",
                            "created_at_ms": ts_ms,
                        }
                    )
                elif itype == "commandExecution":
                    cmd = _clean_shell_command(str(payload.get("command") or ""))
                    ec = payload.get("exitCode")
                    dur_ms = payload.get("durationMs")
                    status = str(payload.get("status") or "")
                    actions = payload.get("commandActions") or []
                    # Map read-only Codex commandActions cleanly to Antigravity's read_file / search vocabulary
                    mapped = ""
                    if isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict):
                        atype = str(actions[0].get("type") or "")
                        apath = str(actions[0].get("path") or actions[0].get("file") or "")
                        if atype == "read" and apath:
                            mapped = f"read_file: {apath}"
                        elif atype in ("listFiles", "search"):
                            q = str(actions[0].get("query") or apath or cmd)
                            mapped = f"search: {q[:140]}"
                    if not mapped:
                        meta_bits = []
                        if ec is not None:
                            meta_bits.append(f"exit={ec}")
                        elif status:
                            meta_bits.append(status)
                        if isinstance(dur_ms, int) and dur_ms > 0:
                            meta_bits.append(f"{dur_ms}ms")
                        suffix = f" ({', '.join(meta_bits)})" if meta_bits else ""
                        mapped = f"run_command: {cmd}{suffix}"
                    tool_buf.append(mapped)
                    last_tool_turn = turn_id
                    last_tool_ts = ts_ms
                    last_tool_ord = ordinal
                elif itype == "fileChange":
                    changes = payload.get("changes") or []
                    for ch in changes:
                        if isinstance(ch, dict):
                            p = ch.get("path") or ch.get("filePath") or ch.get("newPath")
                            if p:
                                files_buf.append(str(p))
                                tool_buf.append(f"edit_file: {p}")
                    last_tool_turn = turn_id
                    last_tool_ts = ts_ms
                    last_tool_ord = ordinal
                elif itype == "mcpToolCall":
                    srv = str(payload.get("server") or "")
                    tool = str(payload.get("tool") or "")
                    dur_ms = payload.get("durationMs")
                    if srv != "codex_agy_bridge":
                        dur_s = f" ({dur_ms}ms)" if isinstance(dur_ms, int) and dur_ms > 0 else ""
                        tool_buf.append(f"call_mcp_tool: {srv}/{tool}{dur_s}")
                        last_tool_turn = turn_id
                        last_tool_ts = ts_ms
                        last_tool_ord = ordinal
                elif itype == "webSearch":
                    q = str(payload.get("query") or "").strip()
                    if not q and isinstance(payload.get("action"), dict):
                        q = str(payload["action"].get("query") or payload["action"].get("url") or "").strip()
                    tool_buf.append(f"search_web: {q[:140] or 'web query'}")
                    last_tool_turn = turn_id
                    last_tool_ts = ts_ms
                    last_tool_ord = ordinal
                elif itype == "imageView":
                    p = str(payload.get("path") or payload.get("filePath") or "").strip()
                    tool_buf.append(f"read_file: {p or '[image]'}")
                    last_tool_turn = turn_id
                    last_tool_ts = ts_ms
                    last_tool_ord = ordinal
                elif itype in ("subAgentActivity", "collabAgentToolCall"):
                    lbl = str(payload.get("title") or payload.get("role") or payload.get("tool") or "subagent").strip()
                    tool_buf.append(f"invoke_subagent: {lbl[:120]}")
                    last_tool_turn = turn_id
                    last_tool_ts = ts_ms
                    last_tool_ord = ordinal

            flush_tools()
            trimmed = events[-limit:]
            if len(self._events_cache) > 256:
                self._events_cache.clear()
            self._events_cache[cache_key] = (cache_sig, [dict(ev) for ev in trimmed])
            return trimmed
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def _read_from_rollout_file(
        self,
        thread_id: str,
        rollout_path: Path,
        origin_client: str,
        model: str,
        limit: int,
    ) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        current_model = model
        try:
            with open(rollout_path, "r", encoding="utf-8", errors="replace") as fh:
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
                    etype = obj.get("type")
                    payload = obj.get("payload") or {}
                    if etype == "turn_context" and isinstance(payload, dict):
                        if payload.get("model"):
                            current_model = str(payload["model"])
                    elif etype == "response_item" and isinstance(payload, dict):
                        ptype = payload.get("type")
                        if ptype == "message":
                            if is_bridge_mirror_id(payload.get("id")):
                                continue
                            role = payload.get("role")
                            if role not in ("user", "assistant"):
                                continue
                            text = self._extract_responses_api_text(payload.get("content"))
                            if not text or has_bridge_marker(text):
                                continue
                            # Skip Codex injected environment_context / AGENTS.md / system wrapper blocks
                            if _is_codex_system_wrapper_text(text):
                                continue
                            ts_ms = _iso_to_ms(obj.get("timestamp"))
                            ordinal = obj.get("ordinal", line_no)
                            events.append(
                                {
                                    "dedup_key": f"codex-rollout:{thread_id}:{ordinal}:{role}",
                                    "origin_app": APP_CODEX,
                                    "origin_native_id": thread_id,
                                    "origin_client": origin_client,
                                    "model": current_model,
                                    "turn_id": str(ordinal),
                                    "role": role,
                                    "content_md": text,
                                    "changed_files": [],
                                    "raw_ref": f"rollout:{rollout_path.name}:L{line_no}",
                                    "created_at_ms": ts_ms,
                                }
                            )
        except OSError:
            return []
        return events[-limit:]

    @staticmethod
    def _extract_codex_user_text(payload: Dict[str, Any]) -> str:
        content = payload.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts: List[str] = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") in ("text", "input_text") and item.get("text"):
                        parts.append(str(item["text"]))
                    elif item.get("type") == "localImage" and item.get("path"):
                        parts.append(f"[Image: {item['path']}]")
                elif isinstance(item, str):
                    parts.append(item)
            return "\n".join(parts).strip()
        return ""

    @staticmethod
    def _extract_responses_api_text(content: Any) -> str:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("text"):
                    parts.append(str(block["text"]))
                elif isinstance(block, str):
                    parts.append(block)
            return "\n".join(parts).strip()
        return ""

    # ------------------------------------------------------------------
    # Live Codex app-server JSON-RPC 2.0 Actions
    # ------------------------------------------------------------------

    def _run_rpc_session(
        self,
        calls: List[Tuple[str, Dict[str, Any]]],
        timeout_sec: float = 18.0,
        _retry: int = 1,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Execute a short sequence of JSON-RPC requests against codex app-server --stdio."""
        if not self.config.codex_bin:
            return [], "codex binary not found in PATH or ~/.local/bin"

        self.config.codex_home.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.config.codex_home)
        try:
            proc = subprocess.Popen(
                [self.config.codex_bin, "app-server", "--stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
        except OSError as exc:
            return [], str(exc)

        def send(obj: Dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def recv_id(req_id: int, deadline: float) -> Optional[Dict[str, Any]]:
            assert proc.stdout is not None
            while time.time() < deadline:
                remaining = max(0.05, min(0.5, deadline - time.time()))
                ready, _, _ = select.select([proc.stdout], [], [], remaining)
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == req_id:
                    return msg
            return None

        results: List[Dict[str, Any]] = []
        init_deadline = time.time() + max(18.0, timeout_sec)
        timed_out_method: Optional[str] = None
        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {
                            "name": "codex-agy-bridge",
                            "title": "Codex Antigravity Bridge",
                            "version": __version__,
                        },
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            init_resp = recv_id(1, init_deadline)
            if not init_resp or "error" in init_resp:
                stderr_tail = ""
                try:
                    proc.terminate()
                    _, err_out = proc.communicate(timeout=1.5)
                    stderr_tail = (err_out or "").strip()[-300:]
                except Exception:
                    pass
                return [], f"initialize failed: {init_resp} {stderr_tail}".strip()
            send({"method": "initialized", "params": {}})

            req_id = 2
            for method, params in calls:
                call_deadline = time.time() + timeout_sec
                send({"id": req_id, "method": method, "params": params})
                resp = recv_id(req_id, call_deadline)
                if resp is None:
                    timed_out_method = method
                    break
                results.append(resp)
                if "error" in resp:
                    return results, f"{method} error: {resp['error']}"
                req_id += 1
            if timed_out_method is None:
                if calls:
                    time.sleep(0.2)
                return results, None
        except Exception as exc:
            return results, str(exc)
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except Exception:
                    pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

        # Safe automatic retry for idempotent read/projection RPCs if codex app-server hit transient cold-start I/O contention
        idempotent_methods = {"thread/read", "thread/list", "thread/resume", "project/list"}
        if timed_out_method and _retry > 0 and all(m in idempotent_methods for m, _ in calls):
            time.sleep(0.25)
            return self._run_rpc_session(calls, timeout_sec=timeout_sec, _retry=_retry - 1)
        return results, f"timeout waiting for {timed_out_method}"

    def resolve_rollout_file(self, thread_id: str) -> Optional[Tuple[Path, bool]]:
        """Locate a Codex thread's rollout file on disk, supporting both `.jsonl` and Codex-compressed `.jsonl.zst`."""
        meta = self.get_thread_meta(thread_id)
        if meta and meta.get("rollout_path"):
            rp = Path(meta["rollout_path"])
            if rp.is_file():
                return (rp, rp.name.endswith(".zst"))
            zst = Path(str(rp) + ".zst") if not rp.name.endswith(".zst") else rp
            if zst.is_file():
                return (zst, True)
        sessions_dir = self.config.codex_home / "sessions"
        if sessions_dir.is_dir():
            for suffix, is_zst in ((f"*{thread_id}.jsonl", False), (f"*{thread_id}.jsonl.zst", True)):
                for match in sessions_dir.rglob(suffix):
                    if match.is_file():
                        return (match, is_zst)
        return None

    def resolve_rollout_path(self, thread_id: str) -> Optional[Path]:
        """Locate the uncompressed `.jsonl` rollout file for a Codex thread."""
        found = self.resolve_rollout_file(thread_id)
        if found is None:
            return None
        path, is_zst = found
        return None if is_zst else path

    @staticmethod
    def _decompress_zst_rollout(zst_path: Path) -> Optional[Path]:
        """Decompress a Codex `.jsonl.zst` rollout back to `.jsonl` using system `zstd` when available."""
        if not zst_path.is_file() or not zst_path.name.endswith(".zst"):
            return zst_path if zst_path.is_file() else None
        zstd_bin = shutil.which("zstd")
        if not zstd_bin:
            return None
        out_path = Path(str(zst_path)[: -len(".zst")])
        tmp_path = out_path.with_suffix(out_path.suffix + ".unzst.tmp")
        try:
            proc = subprocess.run(
                [zstd_bin, "-d", "-f", "-q", str(zst_path), "-o", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                os.replace(tmp_path, out_path)
                try:
                    zst_path.unlink()
                except OSError:
                    pass
                return out_path
        except Exception:
            pass
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return None

    def _rollout_has_native_turns(self, rpath: Path, thread_id: str = "") -> bool:
        """Return True if the rollout contains any user/assistant message NOT created by bridge mirroring."""
        if rpath.name.endswith(".zst"):
            # Avoid decompressing just to inspect; check thread_history_1.sqlite first!
            if thread_id:
                conn = _open_ro_sqlite(self.config.codex_history_db)
                if conn is not None:
                    try:
                        tables = {
                            r[0]
                            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                        }
                        if "thread_turns" in tables:
                            total = conn.execute(
                                "SELECT COUNT(*) FROM thread_turns WHERE thread_id = ?",
                                (thread_id,),
                            ).fetchone()[0]
                            native = conn.execute(
                                "SELECT COUNT(*) FROM thread_turns WHERE thread_id = ? AND turn_id NOT LIKE 'bridge-sync-%'",
                                (thread_id,),
                            ).fetchone()[0]
                            if int(total or 0) > 0:
                                return int(native or 0) > 0
                    except sqlite3.Error:
                        pass
                    finally:
                        conn.close()
            # Fallback to streaming zstd -dc when available
            zstd_bin = shutil.which("zstd")
            if not zstd_bin:
                return True  # Fail-safe: never relocate unknown compressed thread
            try:
                proc = subprocess.run(
                    [zstd_bin, "-dc", str(rpath)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.returncode != 0:
                    return True
                lines = proc.stdout.splitlines()
            except Exception:
                return True
        else:
            try:
                lines = rpath.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return False

        for raw_line in lines:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or obj.get("type") != "response_item":
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "message":
                continue
            role = payload.get("role")
            if role not in ("user", "assistant"):
                continue
            if is_bridge_mirror_id(payload.get("id")):
                continue
            text = CodexAdapter._extract_responses_api_text(payload.get("content"))
            if text and not _is_codex_system_wrapper_text(text):
                return True
        return False

    def _expected_rollout_path(self, thread_id: str, created_at_ms: int, is_zst: bool = False) -> Optional[Path]:
        """Compute Codex's canonical `sessions/YYYY/MM/DD/rollout-YYYY-MM-DDTHH-MM-SS-<id>.jsonl[.zst]` path."""
        if not thread_id or created_at_ms <= 0:
            return None
        try:
            dt_loc = datetime.datetime.fromtimestamp(created_at_ms / 1000.0).astimezone()
            if dt_loc.year <= 1970:
                return None
        except (OSError, ValueError, OverflowError):
            return None
        ext = ".jsonl.zst" if is_zst else ".jsonl"
        return (
            self.config.codex_home
            / "sessions"
            / dt_loc.strftime("%Y")
            / dt_loc.strftime("%m")
            / dt_loc.strftime("%d")
            / f"rollout-{dt_loc.strftime('%Y-%m-%dT%H-%M-%S')}-{thread_id}{ext}"
        )

    def _relocate_bridge_rollout(
        self,
        rpath: Path,
        thread_id: str,
        created_at_ms: int,
        is_zst: bool = False,
    ) -> Tuple[Path, Optional[str]]:
        """Relocate a bridge-only rollout to match authentic `created_at_ms` so `sortKey=created_at` sorts accurately.

        Returns `(actual_disk_path, canonical_db_rollout_path_if_moved)`.
        Codex's `state_5.sqlite.threads.rollout_path` always stores the uncompressed `.jsonl` path even when
        the on-disk file is `.jsonl.zst`.
        """
        target = self._expected_rollout_path(thread_id, created_at_ms, is_zst=is_zst)
        if target is None or not rpath.is_file():
            return rpath, None
        try:
            if rpath.resolve() == target.resolve():
                return rpath, None
        except OSError:
            if str(rpath) == str(target):
                return rpath, None
        if target.exists():
            return rpath, None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(rpath), str(target))
            db_path_str = str(target)[: -len(".zst")] if is_zst else str(target)
            return target, db_path_str
        except OSError:
            return rpath, None

    def _sync_rollout_timestamps(
        self,
        rpath: Path,
        created_at_ms: int = 0,
        updated_at_ms: int = 0,
        has_native_turns: bool = False,
    ) -> None:
        """Align rollout session_meta timestamp (for uncompressed bridge-only threads) and file mtime."""
        if not rpath.is_file():
            return
        if not has_native_turns and not rpath.name.endswith(".zst") and created_at_ms > 0:
            try:
                raw_text = rpath.read_text(encoding="utf-8", errors="replace")
                lines = raw_text.splitlines()
                if lines:
                    first = json.loads(lines[0])
                    if isinstance(first, dict) and first.get("type") == "session_meta":
                        iso_created = _ms_to_iso_z(created_at_ms)
                        changed = False
                        if first.get("timestamp") != iso_created:
                            first["timestamp"] = iso_created
                            changed = True
                        payload = first.get("payload")
                        if isinstance(payload, dict) and payload.get("timestamp") != iso_created:
                            payload["timestamp"] = iso_created
                            changed = True
                        if changed:
                            lines[0] = json.dumps(first, ensure_ascii=False)
                            tmp = rpath.with_suffix(rpath.suffix + ".ts.tmp")
                            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                            os.replace(tmp, rpath)
            except Exception:
                pass
        if updated_at_ms > 0:
            try:
                sec = updated_at_ms / 1000.0
                os.utime(rpath, (sec, sec))
            except OSError:
                pass

    def sync_thread_timestamps(
        self,
        thread_id: str,
        created_at_ms: int = 0,
        updated_at_ms: int = 0,
    ) -> Dict[str, Any]:
        """Synchronize an idle Codex thread's rollout path/mtime + state_5.sqlite sort timestamps.

        Aligns `created_at`/`updated_at`/`recency_at` (and `*_ms` columns) AND relocates
        bridge-only rollout files (`sessions/YYYY/MM/DD/rollout-YYYY-MM-DDTHH-MM-SS-<id>.jsonl[.zst]`)
        to match authentic conversation creation time so Codex Desktop displays authentic ages and
        interleaves synced `[AGY]` threads in exact chronological order across ALL sort keys
        (`updated_at`, `created_at`, `recency_at`). Strictly refuses while writer-locked.
        """
        if not thread_id or (created_at_ms <= 0 and updated_at_ms <= 0):
            return {"ok": True, "updated": False, "reason": "no_timestamps"}
        if self.is_thread_writer_locked(thread_id) is True:
            return {
                "ok": False,
                "locked": True,
                "updated": False,
                "reason": "Codex thread writer lock is active",
            }

        eff_c = int(created_at_ms or updated_at_ms)
        eff_u = max(eff_c, int(updated_at_ms or created_at_ms))

        new_db_rollout_path: Optional[str] = None
        found = self.resolve_rollout_file(thread_id)
        if found is not None:
            rpath, is_zst = found
            self.config.ensure_dirs()
            side_lock_path = self.config.locks_dir / f"codex-rollout-{thread_id}.lock"
            lock_fd = os.open(str(side_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                if self.is_thread_writer_locked(thread_id) is True:
                    return {"ok": False, "locked": True, "updated": False, "reason": "writer lock became active"}
                has_native = self._rollout_has_native_turns(rpath, thread_id=thread_id)
                self._sync_rollout_timestamps(
                    rpath,
                    created_at_ms=eff_c,
                    updated_at_ms=eff_u,
                    has_native_turns=has_native,
                )
                if not has_native and eff_c > 0:
                    moved_path, moved_db_rp = self._relocate_bridge_rollout(
                        rpath,
                        thread_id=thread_id,
                        created_at_ms=eff_c,
                        is_zst=is_zst,
                    )
                    if moved_db_rp:
                        new_db_rollout_path = moved_db_rp
                        rpath = moved_path
                        if eff_u > 0:
                            try:
                                os.utime(rpath, (eff_u / 1000.0, eff_u / 1000.0))
                            except OSError:
                                pass
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass

        db_path = self.config.codex_state_db
        if not db_path.exists():
            return {"ok": True, "updated": bool(new_db_rollout_path), "created_at_ms": eff_c, "updated_at_ms": eff_u}

        db_updated = False
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000;")
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
            if "id" not in cols:
                return {"ok": True, "updated": bool(new_db_rollout_path)}
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return {"ok": True, "updated": bool(new_db_rollout_path), "reason": "thread_not_found"}

            cur_c = int(row["created_at_ms"] or (int(row["created_at"] or 0) * 1000)) if "created_at_ms" in cols else int(row["created_at"] or 0) * 1000
            cur_u = int(row["updated_at_ms"] or (int(row["updated_at"] or 0) * 1000)) if "updated_at_ms" in cols else int(row["updated_at"] or 0) * 1000
            cur_r = int(row["recency_at_ms"] or (int(row["recency_at"] or 0) * 1000)) if "recency_at_ms" in cols else cur_u
            cur_rp = str(row["rollout_path"] or "") if "rollout_path" in cols else ""

            # Write if any sort column drifts by > 2s OR rollout_path was relocated
            drift = (
                abs(cur_c - eff_c) > 2000
                or abs(cur_u - eff_u) > 2000
                or abs(cur_r - eff_u) > 2000
                or (new_db_rollout_path is not None and new_db_rollout_path != cur_rp)
            )
            if drift:
                set_clauses: List[str] = []
                params: List[Any] = []
                c_sec = eff_c // 1000
                u_sec = eff_u // 1000
                for col_name, val in (
                    ("created_at", c_sec),
                    ("created_at_ms", eff_c),
                    ("updated_at", u_sec),
                    ("updated_at_ms", eff_u),
                    ("recency_at", u_sec),
                    ("recency_at_ms", eff_u),
                ):
                    if col_name in cols:
                        set_clauses.append(f"{col_name} = ?")
                        params.append(val)
                if new_db_rollout_path and "rollout_path" in cols:
                    set_clauses.append("rollout_path = ?")
                    params.append(new_db_rollout_path)
                if set_clauses:
                    params.append(thread_id)
                    conn.execute(
                        f"UPDATE threads SET {', '.join(set_clauses)} WHERE id = ?",
                        params,
                    )
                    db_updated = True
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            return {"ok": False, "updated": False, "error": str(exc)}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

        return {
            "ok": True,
            "updated": db_updated or bool(new_db_rollout_path),
            "relocated": bool(new_db_rollout_path),
            "rollout_path": new_db_rollout_path,
            "created_at_ms": eff_c,
            "updated_at_ms": eff_u,
        }

    @staticmethod
    def _turn_start_ms_from_record(obj: Dict[str, Any], pl: Dict[str, Any]) -> int:
        """Extract authentic turn start timestamp in milliseconds from a task_started record."""
        iso_ms = _iso_to_ms(obj.get("timestamp"))
        st_raw = int(pl.get("started_at") or 0)
        st_ms = st_raw if st_raw >= 10**11 else (st_raw * 1000 if st_raw > 0 else 0)
        if iso_ms > 0 and (st_ms <= 0 or abs(iso_ms - st_ms) <= 2000):
            return iso_ms
        return st_ms or iso_ms

    @classmethod
    def _partition_rollout_turn_blocks(
        cls,
        raw_objs: List[Any],
    ) -> Tuple[List[Any], List[Dict[str, Any]], List[Any]]:
        """Partition rollout JSONL records into `(preamble, turn_blocks, trailing_epilogue)`.

        Preserves every native turn block atomically (never splitting internal lines, tool calls,
        async post-turn `item_completed` records for the same `turn_id`, or `thread_settings_applied`
        lead-in lines right ahead of the next `task_started`). Supports both full Codex rollouts
        (delimited by `task_started` / `task_complete`) and minimal `response_item`-only rollouts.
        """
        has_task_started = any(
            isinstance(o, dict)
            and o.get("type") == "event_msg"
            and isinstance(o.get("payload"), dict)
            and o["payload"].get("type") == "task_started"
            for o in raw_objs
        )

        preamble: List[Any] = []
        blocks: List[Dict[str, Any]] = []
        epilogue: List[Any] = []

        if has_task_started:
            pending_leadin: List[Any] = []
            current: Optional[Dict[str, Any]] = None
            current_completed = False

            for obj in raw_objs:
                if not isinstance(obj, dict):
                    if current is None:
                        preamble.append(obj)
                    elif current_completed and pending_leadin:
                        pending_leadin.append(obj)
                    else:
                        current["lines"].append(obj)
                    continue

                tp = obj.get("type")
                pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                pt = pl.get("type")
                rec_tid = str(pl.get("turn_id") or "")

                if tp == "event_msg" and pt == "task_started":
                    if current is not None:
                        blocks.append(current)
                    st_ms = cls._turn_start_ms_from_record(obj, pl)
                    current = {
                        "turn_id": rec_tid,
                        "start_ts_ms": st_ms,
                        "is_bridge": is_bridge_mirror_id(rec_tid),
                        "lines": pending_leadin + [obj],
                        "orig_idx": len(blocks),
                    }
                    pending_leadin = []
                    current_completed = False
                elif current is None:
                    preamble.append(obj)
                elif not current_completed:
                    current["lines"].append(obj)
                    if tp == "event_msg" and pt == "task_complete" and (not rec_tid or rec_tid == current["turn_id"]):
                        current_completed = True
                else:
                    # Between `task_complete` and next `task_started`:
                    # - Records carrying the just-completed turn_id (e.g. async item_completed) stay glued to it.
                    # - `thread_settings_applied` belongs as the lead-in of the upcoming turn.
                    if rec_tid and rec_tid == current["turn_id"]:
                        current["lines"].append(obj)
                    elif tp == "event_msg" and pt == "thread_settings_applied":
                        pending_leadin.append(obj)
                    elif pending_leadin:
                        pending_leadin.append(obj)
                    else:
                        current["lines"].append(obj)

            if current is not None:
                blocks.append(current)
            epilogue = pending_leadin
            return preamble, blocks, epilogue

        # Minimal rollout without `task_started`: group each user `response_item:message` + following items
        current = None
        for obj in raw_objs:
            if not isinstance(obj, dict):
                if current is None:
                    preamble.append(obj)
                else:
                    current["lines"].append(obj)
                continue
            tp = obj.get("type")
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if tp == "response_item" and pl.get("type") == "message" and pl.get("role") == "user":
                text = cls._extract_responses_api_text(pl.get("content"))
                if not _is_codex_system_wrapper_text(text):
                    if current is not None:
                        blocks.append(current)
                    st_ms = _iso_to_ms(obj.get("timestamp"))
                    current = {
                        "turn_id": str(pl.get("id") or f"msg-{len(blocks)}"),
                        "start_ts_ms": st_ms,
                        "is_bridge": is_bridge_mirror_id(pl.get("id")),
                        "lines": [obj],
                        "orig_idx": len(blocks),
                    }
                    continue
            if current is None:
                preamble.append(obj)
            else:
                current["lines"].append(obj)
        if current is not None:
            blocks.append(current)
        return preamble, blocks, epilogue

    @staticmethod
    def _blocks_need_chronological_splice(
        existing_blocks: List[Dict[str, Any]],
        new_blocks: List[Dict[str, Any]],
    ) -> bool:
        """Return True if existing turns are out of order OR any new turn predates an existing turn."""
        prev_ts = 0
        for blk in existing_blocks:
            ts = int(blk.get("start_ts_ms") or 0)
            if ts > 0:
                if prev_ts > 0 and ts < prev_ts:
                    return True
                prev_ts = ts
        max_existing = prev_ts
        if not new_blocks or max_existing <= 0:
            return False
        for blk in new_blocks:
            ts = int(blk.get("start_ts_ms") or 0)
            if ts > 0 and ts < max_existing:
                return True
        return False

    @staticmethod
    def _merge_rollout_blocks_chronologically(
        preamble: List[Any],
        existing_blocks: List[Dict[str, Any]],
        new_blocks: List[Dict[str, Any]],
        epilogue: List[Any],
    ) -> List[Any]:
        """Stably interleave existing and new turn blocks by authentic start timestamp and renumber ordinals."""
        tagged: List[Tuple[int, int, int, Dict[str, Any]]] = []
        last_seen_ts = 0
        for idx, blk in enumerate(existing_blocks):
            ts = int(blk.get("start_ts_ms") or 0)
            eff_ts = ts if ts > 0 else last_seen_ts
            if ts > 0:
                last_seen_ts = ts
            tagged.append((eff_ts, 0, idx, blk))
        for idx, blk in enumerate(new_blocks):
            ts = int(blk.get("start_ts_ms") or 0)
            eff_ts = ts if ts > 0 else (last_seen_ts + 1)
            tagged.append((eff_ts, 1, idx, blk))
        tagged.sort(key=lambda item: (item[0], item[1], item[2]))

        merged: List[Any] = list(preamble)
        for _, _, _, blk in tagged:
            merged.extend(blk["lines"])
        merged.extend(epilogue)

        ordinal = 0
        for item in merged:
            if isinstance(item, dict):
                item["ordinal"] = ordinal
            ordinal += 1
        return merged

    def _reset_thread_projection(self, thread_id: str) -> Optional[str]:
        """Clear an idle thread's cached projection in thread_history_1.sqlite so thread/resume rebuilds cleanly."""
        hdb = self.config.codex_history_db
        if not hdb.exists() or self.is_thread_writer_locked(thread_id) is True:
            return None
        hconn: Optional[sqlite3.Connection] = None
        try:
            hconn = sqlite3.connect(str(hdb), timeout=5.0, isolation_level=None)
            hconn.execute("PRAGMA busy_timeout = 5000;")
            tables = {
                r[0]
                for r in hconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            hconn.execute("BEGIN IMMEDIATE")
            for tbl in ("thread_history_projection_state", "thread_turns", "thread_items"):
                if tbl in tables:
                    hconn.execute(f"DELETE FROM {tbl} WHERE thread_id = ?", (thread_id,))
            hconn.execute("COMMIT")
            return None
        except sqlite3.Error as exc:
            if hconn is not None:
                try:
                    hconn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            return str(exc)
        finally:
            if hconn is not None:
                try:
                    hconn.close()
                except sqlite3.Error:
                    pass

    def mirror_events_to_rollout(
        self,
        thread_id: str,
        shared_id: str,
        events: List[Dict[str, Any]],
        refresh_projection: bool = True,
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
        sync_timestamps: bool = True,
    ) -> Dict[str, Any]:
        """Mirror peer conversation turns into Codex's rollout JSONL in exact chronological order.

        - Fast path: when all new peer turns occur after the last existing turn (and existing turns
          are already chronological), appends cleanly to EOF and increments projection via `thread/resume`.
        - Chronological splice path: when importing historical/earlier peer turns into a conversation
          that already contains newer native turns (or if existing turns are out of order), inserts
          each peer turn atomically at its exact chronological turn boundary, renumbers ordinals,
          and re-projects `thread_history_1.sqlite` via `thread/resume` so Codex Desktop renders
          the full interleaved conversation in strict time order.
        """
        if not events:
            return {"ok": True, "thread_id": thread_id, "mirrored_turns": 0, "mirrored_seq": 0}

        if self.is_thread_writer_locked(thread_id) is True:
            return {
                "ok": False,
                "locked": True,
                "thread_id": thread_id,
                "mirrored_turns": 0,
                "error": f"Codex thread #{thread_id[:8]} currently has an active writer; deferred native rollout mirror.",
            }

        found_rf = self.resolve_rollout_file(thread_id)
        if found_rf is None:
            return {
                "ok": False,
                "missing_rollout": True,
                "thread_id": thread_id,
                "mirrored_turns": 0,
                "error": f"Rollout JSONL not found for Codex thread #{thread_id[:8]}.",
            }
        rpath, is_zst = found_rf
        if is_zst:
            decompressed = self._decompress_zst_rollout(rpath)
            if decompressed is None:
                return {
                    "ok": False,
                    "missing_rollout": True,
                    "thread_id": thread_id,
                    "mirrored_turns": 0,
                    "error": f"Rollout for Codex thread #{thread_id[:8]} is zstd-compressed and zstd is unavailable.",
                }
            rpath = decompressed

        self.config.ensure_dirs()
        side_lock_path = self.config.locks_dir / f"codex-rollout-{thread_id}.lock"
        lock_fd = os.open(str(side_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        appended_turns = 0
        max_mirrored_seq = 0
        spliced = False
        rollout_min_ts_ms = 0
        rollout_max_ts_ms = 0
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # Re-verify writer lock once inside our mutex
            if self.is_thread_writer_locked(thread_id) is True:
                return {
                    "ok": False,
                    "locked": True,
                    "thread_id": thread_id,
                    "mirrored_turns": 0,
                    "error": f"Codex thread #{thread_id[:8]} became active; deferred native rollout mirror.",
                }

            last_ordinal = -1
            existing_turn_ids: set[str] = set()
            existing_objs: List[Any] = []
            with open(rpath, "r", encoding="utf-8", errors="replace") as rf:
                for raw_line in rf:
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except json.JSONDecodeError:
                        existing_objs.append(raw_line)
                        continue
                    existing_objs.append(obj)
                    if not isinstance(obj, dict):
                        continue
                    ord_val = obj.get("ordinal")
                    if isinstance(ord_val, int):
                        last_ordinal = max(last_ordinal, ord_val)
                    if obj.get("type") != "session_meta":
                        rec_ts = _iso_to_ms(obj.get("timestamp"))
                        if rec_ts > 0:
                            rollout_min_ts_ms = rec_ts if rollout_min_ts_ms <= 0 else min(rollout_min_ts_ms, rec_ts)
                            rollout_max_ts_ms = max(rollout_max_ts_ms, rec_ts)
                    payload = obj.get("payload")
                    if isinstance(payload, dict):
                        pt = payload.get("turn_id")
                        if isinstance(pt, str) and pt.startswith(BRIDGE_MIRROR_TURN_PREFIX):
                            existing_turn_ids.add(pt)

            grouped_turns = group_events_into_mirror_turns(shared_id, events)
            new_blocks: List[Dict[str, Any]] = []

            for turn in grouped_turns:
                turn_id = str(turn["turn_id"])
                max_mirrored_seq = max(max_mirrored_seq, int(turn.get("seq_end") or 0))
                if turn_id in existing_turn_ids:
                    continue
                user_text, asst_text = format_codex_mirror_turn(turn)
                if not user_text and not asst_text:
                    continue

                started_ms = int(turn.get("started_at_ms") or int(time.time() * 1000))
                completed_ms = max(started_ms + 50, int(turn.get("completed_at_ms") or started_ms + 50))
                asst_start_ms = int(turn.get("assistant_started_at_ms") or started_ms)
                asst_start_ms = max(started_ms, min(asst_start_ms, completed_ms))
                dur_ms = max(1, completed_ms - started_ms)
                # Codex `task_started.started_at` and `task_complete.started_at/completed_at`
                # are stored in Unix SECONDS (10 digits), while `item_completed` uses `*_at_ms` (13 digits).
                started_sec = started_ms // 1000
                completed_sec = max(started_sec, completed_ms // 1000)
                ts_start_iso = _ms_to_iso_z(started_ms)
                ts_end_iso = _ms_to_iso_z(completed_ms)

                turn_recs: List[Dict[str, Any]] = [
                    {
                        "timestamp": ts_start_iso,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_started",
                            "turn_id": turn_id,
                            "root_turn_id": turn_id,
                            "started_at": started_sec,
                            "turn_attribution": {
                                "turn_id": turn_id,
                                "turn_trigger": "composer",
                                "root_turn_id": turn_id,
                            },
                        },
                    }
                ]
                if user_text:
                    turn_recs.append(
                        {
                            "timestamp": ts_start_iso,
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "id": f"{BRIDGE_MIRROR_MSG_PREFIX}u-{turn_id}",
                                "role": "user",
                                "content": [{"type": "input_text", "text": user_text}],
                            },
                        }
                    )
                    turn_recs.append(
                        {
                            "timestamp": ts_start_iso,
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "thread_id": thread_id,
                                "turn_id": turn_id,
                                "started_at_ms": started_ms,
                                "completed_at_ms": started_ms,
                                "item": {
                                    "type": "UserMessage",
                                    "id": f"{BRIDGE_MIRROR_TURN_PREFIX}u-{turn_id}",
                                    "content": [{"type": "text", "text": user_text, "text_elements": []}],
                                },
                            },
                        }
                    )
                if asst_text:
                    turn_recs.append(
                        {
                            "timestamp": ts_end_iso,
                            "type": "event_msg",
                            "payload": {
                                "type": "item_completed",
                                "thread_id": thread_id,
                                "turn_id": turn_id,
                                "started_at_ms": asst_start_ms,
                                "completed_at_ms": completed_ms,
                                "item": {
                                    "type": "AgentMessage",
                                    "id": f"{BRIDGE_MIRROR_TURN_PREFIX}a-{turn_id}",
                                    "content": [{"type": "Text", "text": asst_text}],
                                    "phase": "final_answer",
                                },
                            },
                        }
                    )
                    turn_recs.append(
                        {
                            "timestamp": ts_end_iso,
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "status": "completed",
                                "id": f"{BRIDGE_MIRROR_MSG_PREFIX}a-{turn_id}",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": asst_text}],
                                "phase": "final_answer",
                            },
                        }
                    )
                turn_recs.append(
                    {
                        "timestamp": ts_end_iso,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "turn_id": turn_id,
                            "root_turn_id": turn_id,
                            "last_agent_message": asst_text,
                            "started_at": started_sec,
                            "completed_at": completed_sec,
                            "duration_ms": dur_ms,
                        },
                    }
                )

                new_blocks.append(
                    {
                        "turn_id": turn_id,
                        "start_ts_ms": started_ms,
                        "is_bridge": True,
                        "lines": turn_recs,
                        "orig_idx": len(new_blocks),
                    }
                )
                appended_turns += 1

            if new_blocks:
                preamble, existing_blocks, epilogue = self._partition_rollout_turn_blocks(existing_objs)
                if self._blocks_need_chronological_splice(existing_blocks, new_blocks):
                    merged_objs = self._merge_rollout_blocks_chronologically(
                        preamble, existing_blocks, new_blocks, epilogue
                    )
                    tmp_path = rpath.with_suffix(rpath.suffix + ".splice.tmp")
                    with open(tmp_path, "w", encoding="utf-8") as wf:
                        for item in merged_objs:
                            wf.write((item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)) + "\n")
                        wf.flush()
                        try:
                            os.fsync(wf.fileno())
                        except OSError:
                            pass
                    os.replace(tmp_path, rpath)
                    spliced = True
                else:
                    records_to_write: List[Dict[str, Any]] = []
                    for blk in new_blocks:
                        for rec in blk["lines"]:
                            last_ordinal += 1
                            rec["ordinal"] = last_ordinal
                            records_to_write.append(rec)
                    chunk = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records_to_write)
                    with open(rpath, "a", encoding="utf-8") as wf:
                        wf.write(chunk)
                        wf.flush()
                        try:
                            os.fsync(wf.fileno())
                        except OSError:
                            pass
            if sync_timestamps:
                ev_ts = [int(e.get("created_at_ms") or 0) for e in events if int(e.get("created_at_ms") or 0) > 0]
                c_cands = [v for v in (session_created_ms, min(ev_ts) if ev_ts else 0, rollout_min_ts_ms) if v > 0]
                u_cands = [v for v in (session_updated_ms, max(ev_ts) if ev_ts else 0, rollout_max_ts_ms) if v > 0]
                eff_c = min(c_cands) if c_cands else 0
                eff_u = max(u_cands) if u_cands else eff_c
                if eff_c > 0 or eff_u > 0:
                    has_native = self._rollout_has_native_turns(rpath)
                    self._sync_rollout_timestamps(
                        rpath,
                        created_at_ms=eff_c,
                        updated_at_ms=eff_u,
                        has_native_turns=has_native,
                    )
        except OSError as exc:
            return {"ok": False, "thread_id": thread_id, "mirrored_turns": 0, "error": str(exc)}
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass

        projected = False
        projection_warning = ""
        if appended_turns > 0 and refresh_projection and self.config.codex_bin:
            if spliced:
                reset_err = self._reset_thread_projection(thread_id)
                if reset_err:
                    projection_warning = reset_err
            if not projection_warning:
                _, err = self._run_rpc_session(
                    [("thread/resume", {"threadId": thread_id, "persistExtendedHistory": True})],
                    timeout_sec=15.0,
                )
                if err:
                    projection_warning = err
                else:
                    projected = True

        ts_sync: Optional[Dict[str, Any]] = None
        if sync_timestamps:
            ev_ts = [int(e.get("created_at_ms") or 0) for e in events if int(e.get("created_at_ms") or 0) > 0]
            c_cands = [v for v in (session_created_ms, min(ev_ts) if ev_ts else 0, rollout_min_ts_ms) if v > 0]
            u_cands = [v for v in (session_updated_ms, max(ev_ts) if ev_ts else 0, rollout_max_ts_ms) if v > 0]
            eff_c = min(c_cands) if c_cands else 0
            eff_u = max(u_cands) if u_cands else eff_c
            if eff_c > 0 or eff_u > 0:
                ts_sync = self.sync_thread_timestamps(
                    thread_id,
                    created_at_ms=eff_c,
                    updated_at_ms=eff_u,
                )

        self._invalidate_thread_cache(thread_id)
        out: Dict[str, Any] = {
            "ok": True,
            "thread_id": thread_id,
            "mirrored_turns": appended_turns,
            "mirrored_seq": max_mirrored_seq,
            "spliced": spliced,
            "projected": projected,
        }
        if ts_sync is not None:
            out["timestamps"] = ts_sync
        if projection_warning:
            out["projection_warning"] = projection_warning
        return out

    def has_legacy_ms_turns(self, thread_id: str) -> bool:
        """Return True if thread_history_1.sqlite still holds legacy ms-scale started_at/completed_at (>= 1e11)."""
        if not thread_id:
            return False
        conn = _open_ro_sqlite(self.config.codex_history_db)
        if conn is None:
            return False
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "thread_turns" not in tables:
                return False
            cnt = conn.execute(
                "SELECT COUNT(*) FROM thread_turns WHERE thread_id = ? AND (started_at >= 100000000000 OR completed_at >= 100000000000)",
                (thread_id,),
            ).fetchone()[0]
            return int(cnt or 0) > 0
        except sqlite3.Error:
            return False
        finally:
            conn.close()

    def has_out_of_order_turns(self, thread_id: str) -> bool:
        """Return True if projected turns in thread_history_1.sqlite are not monotonically ordered by start time."""
        if not thread_id:
            return False
        conn = _open_ro_sqlite(self.config.codex_history_db)
        if conn is None:
            return False
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "thread_turns" not in tables:
                return False
            rows = conn.execute(
                "SELECT started_at FROM thread_turns WHERE thread_id = ? ORDER BY rollout_ordinal ASC",
                (thread_id,),
            ).fetchall()
            prev_s = 0
            for r in rows:
                st_raw = int(r["started_at"] or 0)
                st_s = st_raw // 1000 if st_raw >= 10**11 else st_raw
                if st_s > 0:
                    if prev_s > 0 and st_s < prev_s:
                        return True
                    prev_s = st_s
            return False
        except sqlite3.Error:
            return False
        finally:
            conn.close()

    def repair_mirrored_thread(
        self,
        thread_id: str,
        created_at_ms: int = 0,
        updated_at_ms: int = 0,
        strip_bridge_turns: bool = False,
        refresh_projection: bool = True,
    ) -> Dict[str, Any]:
        """Repair legacy mirrored turns (ms->s unit bug, missing item ms, out-of-order turn splicing, or echoed turns) and re-project.

        Strictly refuses while the Codex thread writer lock is active.
        """
        if not thread_id:
            return {"ok": False, "error": "Empty thread_id"}
        if self.is_thread_writer_locked(thread_id) is True:
            return {"ok": False, "locked": True, "thread_id": thread_id, "error": "Codex thread writer lock is active"}

        found = self.resolve_rollout_file(thread_id)
        if found is None:
            return {"ok": False, "missing_rollout": True, "thread_id": thread_id, "error": "Rollout file not found"}
        rpath, is_zst = found
        if is_zst:
            unpacked = self._decompress_zst_rollout(rpath)
            if unpacked is None:
                return {"ok": False, "thread_id": thread_id, "error": "Unable to decompress .jsonl.zst rollout"}
            rpath = unpacked

        self.config.ensure_dirs()
        side_lock_path = self.config.locks_dir / f"codex-rollout-{thread_id}.lock"
        lock_fd = os.open(str(side_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fixed_turns = 0
        stripped_lines = 0
        reordered = False
        changed = False
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            if self.is_thread_writer_locked(thread_id) is True:
                return {"ok": False, "locked": True, "thread_id": thread_id, "error": "writer lock became active"}

            raw_lines = rpath.read_text(encoding="utf-8", errors="replace").splitlines()
            repaired_objs: List[Any] = []
            turn_start_ms: Dict[str, int] = {}
            turn_end_ms: Dict[str, int] = {}

            # Pass 1: Normalize bridge turn units (ms -> s) & item_completed *_at_ms using EACH turn's OWN authentic timestamps!
            for raw in raw_lines:
                s = raw.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    repaired_objs.append(s)
                    continue
                if not isinstance(obj, dict):
                    repaired_objs.append(obj)
                    continue

                tp = obj.get("type")
                pl = obj.get("payload")
                is_bridge_rec = False
                tid_val = ""
                if isinstance(pl, dict):
                    tid_val = str(pl.get("turn_id") or "")
                    if is_bridge_mirror_id(tid_val) or is_bridge_mirror_id(pl.get("id")):
                        is_bridge_rec = True
                    elif isinstance(pl.get("item"), dict) and is_bridge_mirror_id(pl["item"].get("id")):
                        is_bridge_rec = True

                if strip_bridge_turns and is_bridge_rec:
                    stripped_lines += 1
                    changed = True
                    continue

                if is_bridge_rec and isinstance(pl, dict):
                    pt = pl.get("type")
                    rec_ts_ms = _iso_to_ms(obj.get("timestamp"))
                    if tp == "event_msg" and pt == "task_started":
                        st_raw = int(pl.get("started_at") or 0)
                        st_ms = st_raw if st_raw >= 10**11 else (rec_ts_ms or (st_raw * 1000))
                        turn_start_ms[tid_val] = st_ms
                        new_sec = st_ms // 1000
                        new_iso = _ms_to_iso_z(st_ms)
                        if st_raw != new_sec:
                            pl["started_at"] = new_sec
                            fixed_turns += 1
                            changed = True
                        if obj.get("timestamp") != new_iso:
                            obj["timestamp"] = new_iso
                            changed = True
                    elif tp == "response_item" and pt == "message":
                        role = pl.get("role")
                        t_start = turn_start_ms.get(tid_val, rec_ts_ms)
                        target_ms = t_start if role == "user" else max(rec_ts_ms, t_start)
                        if target_ms > 0:
                            if role != "user":
                                turn_end_ms[tid_val] = max(turn_end_ms.get(tid_val, 0), target_ms)
                            new_iso = _ms_to_iso_z(target_ms)
                            if obj.get("timestamp") != new_iso:
                                obj["timestamp"] = new_iso
                                changed = True
                    elif tp == "event_msg" and pt == "item_completed":
                        item = pl.get("item") if isinstance(pl.get("item"), dict) else {}
                        itype = item.get("type")
                        t_start = turn_start_ms.get(tid_val, rec_ts_ms)
                        if itype == "UserMessage":
                            target_ms = t_start or rec_ts_ms
                            s_ms = target_ms
                            e_ms = target_ms
                        else:
                            target_ms = max(rec_ts_ms, t_start)
                            s_ms = max(t_start, min(rec_ts_ms or target_ms, target_ms))
                            e_ms = target_ms
                            turn_end_ms[tid_val] = max(turn_end_ms.get(tid_val, 0), e_ms)
                        if target_ms > 0:
                            new_iso = _ms_to_iso_z(e_ms)
                            if obj.get("timestamp") != new_iso:
                                obj["timestamp"] = new_iso
                                changed = True
                            if pl.get("started_at_ms") != s_ms or pl.get("completed_at_ms") != e_ms:
                                pl["started_at_ms"] = s_ms
                                pl["completed_at_ms"] = e_ms
                                changed = True
                    elif tp == "event_msg" and pt == "task_complete":
                        st_raw = int(pl.get("started_at") or 0)
                        co_raw = int(pl.get("completed_at") or 0)
                        st_ms = turn_start_ms.get(tid_val) or (st_raw if st_raw >= 10**11 else (st_raw * 1000))
                        co_ms_raw = co_raw if co_raw >= 10**11 else (rec_ts_ms or (co_raw * 1000))
                        co_ms = max(st_ms + 50, turn_end_ms.get(tid_val, 0), co_ms_raw)
                        st_sec = st_ms // 1000
                        co_sec = max(st_sec, co_ms // 1000)
                        dur_ms = max(1, co_ms - st_ms)
                        new_iso = _ms_to_iso_z(co_ms)
                        if st_raw != st_sec or co_raw != co_sec or int(pl.get("duration_ms") or 0) != dur_ms:
                            pl["started_at"] = st_sec
                            pl["completed_at"] = co_sec
                            pl["duration_ms"] = dur_ms
                            changed = True
                        if obj.get("timestamp") != new_iso:
                            obj["timestamp"] = new_iso
                            changed = True

                repaired_objs.append(obj)

            # Pass 2: Reorder any out-of-order turn blocks into strict chronological order!
            preamble, blocks, epilogue = self._partition_rollout_turn_blocks(repaired_objs)
            if self._blocks_need_chronological_splice(blocks, []):
                repaired_objs = self._merge_rollout_blocks_chronologically(preamble, blocks, [], epilogue)
                reordered = True
                changed = True
            elif stripped_lines > 0:
                for idx, item in enumerate(repaired_objs):
                    if isinstance(item, dict) and "ordinal" in item:
                        item["ordinal"] = idx

            if changed:
                tmp_path = rpath.with_suffix(rpath.suffix + ".repair.tmp")
                with open(tmp_path, "w", encoding="utf-8") as wf:
                    for item in repaired_objs:
                        wf.write((item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)) + "\n")
                    wf.flush()
                    try:
                        os.fsync(wf.fileno())
                    except OSError:
                        pass
                os.replace(tmp_path, rpath)
        except OSError as exc:
            return {"ok": False, "thread_id": thread_id, "error": str(exc)}
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass

        reprojected = False
        reproj_err = ""
        needs_reproj = changed or self.has_legacy_ms_turns(thread_id) or self.has_out_of_order_turns(thread_id)

        if needs_reproj and refresh_projection and self.config.codex_bin:
            reset_err = self._reset_thread_projection(thread_id)
            if reset_err:
                reproj_err = reset_err
            else:
                _, err = self._run_rpc_session(
                    [("thread/resume", {"threadId": thread_id, "persistExtendedHistory": True})],
                    timeout_sec=15.0,
                )
                if err:
                    reproj_err = err
                else:
                    reprojected = True

        # Align timestamps + relocate bridge-only rollout path to match authentic created_at_ms
        eff_c, eff_u = int(created_at_ms or 0), int(updated_at_ms or 0)
        if eff_c <= 0 or eff_u <= 0:
            auth_c, auth_u = self.get_authentic_thread_timestamps(thread_id)
            eff_c = eff_c or auth_c
            eff_u = eff_u or auth_u
        ts_res = self.sync_thread_timestamps(thread_id, created_at_ms=eff_c, updated_at_ms=eff_u) if (eff_c > 0 or eff_u > 0) else {"ok": True}

        self._invalidate_thread_cache(thread_id)
        out: Dict[str, Any] = {
            "ok": not reproj_err and bool(ts_res.get("ok", True)),
            "thread_id": thread_id,
            "changed": changed,
            "reordered": reordered,
            "fixed_turns": fixed_turns,
            "stripped_lines": stripped_lines,
            "reprojected": reprojected,
            "timestamps": ts_res,
        }
        if reproj_err:
            out["error"] = reproj_err
        return out

    def create_thread_with_context(
        self,
        cwd: str,
        title: str = "",
        initial_context_text: str = "",
        first_prompt: str = "",
        mirror_events: Optional[List[Dict[str, Any]]] = None,
        shared_id: str = "",
        project_id: Optional[str] = None,
        session_created_ms: int = 0,
        session_updated_ms: int = 0,
    ) -> Dict[str, Any]:
        """Create a persistent Codex thread with native mirrored turns (preferred) or injected context."""
        if not self.config.codex_bin:
            return {"ok": False, "error": "codex binary not found in PATH or ~/.local/bin"}

        self.config.codex_home.mkdir(parents=True, exist_ok=True)
        norm_cwd = normalize_workspace_path(cwd) or os.getcwd()
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.config.codex_home)
        try:
            proc = subprocess.Popen(
                [self.config.codex_bin, "app-server", "--stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

        def send(obj: Dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        def recv_id(req_id: int, deadline: float) -> Optional[Dict[str, Any]]:
            assert proc.stdout is not None
            while time.time() < deadline:
                remaining = max(0.05, min(0.5, deadline - time.time()))
                ready, _, _ = select.select([proc.stdout], [], [], remaining)
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == req_id:
                    return msg
            return None

        use_native_mirror = bool(mirror_events and self.config.mirror_codex_native)
        deadline = time.time() + 20.0
        thread_id = ""
        thread_source = "vscode"
        warnings: List[str] = []
        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {
                            "name": "codex-agy-bridge",
                            "title": "Codex Antigravity Bridge",
                            "version": __version__,
                        },
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            r1 = recv_id(1, deadline)
            if not r1 or "error" in r1:
                return {"ok": False, "error": f"initialize failed: {r1}"}
            send({"method": "initialized", "params": {}})

            start_params: Dict[str, Any] = {
                "ephemeral": False,
                "cwd": norm_cwd,
                "persistExtendedHistory": True,
            }
            if project_id:
                start_params["projectId"] = project_id
            send(
                {
                    "id": 2,
                    "method": "thread/start",
                    "params": start_params,
                }
            )
            r2 = recv_id(2, deadline)
            if not r2 or "error" in r2:
                return {"ok": False, "error": f"thread/start failed: {r2}"}

            thread = (r2.get("result") or {}).get("thread") or {}
            thread_id = str(thread.get("id") or "")
            thread_source = str(thread.get("source") or "vscode")
            if not thread_id:
                return {"ok": False, "error": "Codex app-server returned empty thread id"}

            req_id = 3
            effective_title = title or f"⇄ Shared {shared_id[:8]}" if shared_id else title
            if effective_title or use_native_mirror:
                # thread/name/set also materializes rollout-*.jsonl cleanly without injecting dummy messages
                send(
                    {
                        "id": req_id,
                        "method": "thread/name/set",
                        "params": {"threadId": thread_id, "name": (effective_title or "⇄ Shared Session")[:140]},
                    }
                )
                rn = recv_id(req_id, deadline)
                if not rn or "error" in rn:
                    warnings.append(f"thread/name/set: {rn}")
                req_id += 1

            if not use_native_mirror and initial_context_text:
                send(
                    {
                        "id": req_id,
                        "method": "thread/inject_items",
                        "params": {
                            "threadId": thread_id,
                            "items": [
                                {
                                    "type": "message",
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": strip_nul_and_surrogates(initial_context_text)}],
                                }
                            ],
                        },
                    }
                )
                ri = recv_id(req_id, deadline)
                if not ri or "error" in ri:
                    warnings.append(f"thread/inject_items: {ri}")
                req_id += 1

            if not use_native_mirror and first_prompt:
                send(
                    {
                        "id": req_id,
                        "method": "turn/start",
                        "params": {
                            "threadId": thread_id,
                            "input": [{"type": "text", "text": strip_nul_and_surrogates(first_prompt)}],
                        },
                    }
                )
                rt = recv_id(req_id, deadline)
                if not rt or "error" in rt:
                    warnings.append(f"turn/start: {rt}")

            time.sleep(0.25)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except Exception:
                    pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

        mirror_res: Optional[Dict[str, Any]] = None
        if use_native_mirror and mirror_events and thread_id:
            mirror_res = self.mirror_events_to_rollout(
                thread_id=thread_id,
                shared_id=shared_id or thread_id,
                events=mirror_events,
                refresh_projection=True,
                session_created_ms=session_created_ms,
                session_updated_ms=session_updated_ms,
                sync_timestamps=True,
            )
            if not mirror_res.get("ok") and initial_context_text:
                # Graceful fallback to inject_items if rollout wasn't available
                inj = self.inject_context_into_thread(thread_id, initial_context_text)
                if not inj.get("ok"):
                    warnings.append(f"mirror fallback: {inj.get('error')}")
            if first_prompt:
                q_res = self.queue_message(thread_id, first_prompt)
                if not q_res.get("ok"):
                    warnings.append(f"queue first_prompt: {q_res.get('error')}")
        elif thread_id and (session_created_ms > 0 or session_updated_ms > 0):
            self.sync_thread_timestamps(
                thread_id,
                created_at_ms=session_created_ms,
                updated_at_ms=session_updated_ms,
            )

        out: Dict[str, Any] = {
            "ok": True,
            "thread_id": thread_id,
            "source": thread_source,
            "cwd": norm_cwd,
        }
        if mirror_res is not None:
            out["mirror"] = mirror_res
        if warnings:
            out["warnings"] = warnings
        return out

    def get_authentic_thread_timestamps(self, thread_id: str) -> Tuple[int, int]:
        """Return authentic (created_at_ms, updated_at_ms) from real non-bridge conversation items.

        Never trusts `state_5.sqlite.updated_at`, which Codex bumps on metadata RPCs such as
        `thread/name/set` or `thread/metadata/update`.
        """
        conn = _open_ro_sqlite(self.config.codex_history_db)
        if conn is not None:
            try:
                tables = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "thread_items" in tables:
                    row = conn.execute(
                        """
                        SELECT MIN(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS mn,
                               MAX(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS mx
                          FROM thread_items
                         WHERE thread_id = ?
                           AND item_id NOT LIKE 'bridge-sync-%'
                           AND turn_id NOT LIKE 'bridge-sync-%'
                        """,
                        (thread_id,),
                    ).fetchone()
                    if row and (row["mn"] or row["mx"]):
                        mn = int(row["mn"] or row["mx"] or 0)
                        mx = int(row["mx"] or mn)
                        return mn, max(mn, mx)
                    # Bridge-only AGY->Codex threads have only `bridge-sync-*` items; use their
                    # authentic item timestamps rather than trusting a bumped `state_5.updated_at`.
                    row_all = conn.execute(
                        """
                        SELECT MIN(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS mn,
                               MAX(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS mx
                          FROM thread_items
                         WHERE thread_id = ?
                        """,
                        (thread_id,),
                    ).fetchone()
                    if row_all and (row_all["mn"] or row_all["mx"]):
                        mn = int(row_all["mn"] or row_all["mx"] or 0)
                        mx = int(row_all["mx"] or mn)
                        return mn, max(mn, mx)
            except sqlite3.Error:
                pass
            finally:
                conn.close()

        meta = self.get_thread_meta(thread_id)
        if meta:
            rp = meta.get("rollout_path")
            if rp and os.path.isfile(rp):
                evs = self._read_from_rollout_file(thread_id, Path(rp), "Codex", "", 500)
                ts_vals = [int(e.get("created_at_ms") or 0) for e in evs if int(e.get("created_at_ms") or 0) > 0]
                if ts_vals:
                    return min(ts_vals), max(ts_vals)
            c_ms = int(meta.get("created_at_ms") or 0)
            u_ms = int(meta.get("updated_at_ms") or c_ms)
            return c_ms, max(c_ms, u_ms)
        return 0, 0

    def set_thread_name(
        self,
        thread_id: str,
        name: str,
        preserve_timestamps: bool = True,
    ) -> Dict[str, Any]:
        """Update a Codex thread's display name via official app-server RPC without bumping its real time."""
        if self.is_thread_writer_locked(thread_id) is True:
            return {
                "ok": False,
                "locked": True,
                "error": f"Codex thread #{thread_id[:8]} currently has an active writer; deferred rename.",
            }
        clean = strip_nul_and_surrogates(name).strip()[:140]
        if not clean:
            return {"ok": False, "error": "Empty thread name"}
        orig_c, orig_u = self.get_authentic_thread_timestamps(thread_id) if preserve_timestamps else (0, 0)
        _, err = self._run_rpc_session(
            [("thread/name/set", {"threadId": thread_id, "name": clean})],
            timeout_sec=10.0,
        )
        if err:
            return {"ok": False, "error": err}
        if preserve_timestamps and orig_u > 0:
            self.sync_thread_timestamps(thread_id, created_at_ms=orig_c, updated_at_ms=orig_u)
        return {"ok": True, "thread_id": thread_id, "name": clean}

    def assign_thread_project(
        self,
        thread_id: str,
        project_id: str,
        preserve_timestamps: bool = True,
    ) -> Dict[str, Any]:
        """Assign an idle Codex thread to its native Codex Project without bumping its real time."""
        if not project_id:
            return {"ok": False, "error": "Empty project_id"}
        if self.is_thread_writer_locked(thread_id) is True:
            return {"ok": False, "locked": True, "error": f"Codex thread #{thread_id[:8]} is currently active"}
        orig_c, orig_u = self.get_authentic_thread_timestamps(thread_id) if preserve_timestamps else (0, 0)
        res, err = self._run_rpc_session(
            [("thread/metadata/update", {"threadId": thread_id, "projectId": project_id})],
            timeout_sec=10.0,
        )
        if err or (res and res[0].get("error")):
            return {"ok": False, "error": err or str(res[0].get("error"))}
        if preserve_timestamps and orig_u > 0:
            self.sync_thread_timestamps(thread_id, created_at_ms=orig_c, updated_at_ms=orig_u)
        return {"ok": True, "thread_id": thread_id, "project_id": project_id}

    def assign_threads_project_batch(
        self,
        assignments: List[Tuple[str, str]],
        chunk_size: int = 25,
        preserve_timestamps: bool = True,
    ) -> Dict[str, Any]:
        """Batch-assign idle Codex threads to their native Codex Projects while preserving original timestamps."""
        assigned: List[str] = []
        skipped_locked: List[str] = []
        errors: List[Dict[str, str]] = []
        eligible: List[Tuple[str, str]] = []
        orig_ts: Dict[str, Tuple[int, int]] = {}
        for tid, pid in assignments:
            if not tid or not pid:
                continue
            if self.is_thread_writer_locked(tid) is True:
                skipped_locked.append(tid)
            else:
                if preserve_timestamps:
                    orig_ts[tid] = self.get_authentic_thread_timestamps(tid)
                eligible.append((tid, pid))
        for i in range(0, len(eligible), max(1, chunk_size)):
            chunk = eligible[i : i + max(1, chunk_size)]
            calls = [("thread/metadata/update", {"threadId": tid, "projectId": pid}) for tid, pid in chunk]
            res, err = self._run_rpc_session(calls, timeout_sec=max(15.0, len(chunk) * 0.6))
            if err:
                for tid, _ in chunk:
                    errors.append({"thread_id": tid, "error": err})
                continue
            for (tid, _), item in zip(chunk, res):
                if item.get("error"):
                    errors.append({"thread_id": tid, "error": str(item["error"])})
                else:
                    assigned.append(tid)
                    if preserve_timestamps:
                        oc, ou = orig_ts.get(tid, (0, 0))
                        if ou > 0:
                            self.sync_thread_timestamps(tid, created_at_ms=oc, updated_at_ms=ou)
        return {
            "ok": len(errors) == 0,
            "assigned_ids": assigned,
            "assigned_count": len(assigned),
            "skipped_locked": skipped_locked,
            "errors": errors,
        }

    def archive_thread(self, thread_id: str) -> Dict[str, Any]:
        """Archive an idle Codex thread via official `thread/archive` RPC (reversible in Codex)."""
        if self.is_thread_writer_locked(thread_id) is True:
            return {"ok": False, "locked": True, "error": f"Codex thread #{thread_id[:8]} is currently active"}
        res, err = self._run_rpc_session([("thread/archive", {"threadId": thread_id})], timeout_sec=10.0)
        if err or (res and res[0].get("error")):
            return {"ok": False, "error": err or str(res[0].get("error"))}
        return {"ok": True, "thread_id": thread_id, "archived": True}

    def archive_threads_batch(self, thread_ids: List[str], chunk_size: int = 25) -> Dict[str, Any]:
        """Batch-archive idle Codex threads cleanly in minimal app-server sessions."""
        archived: List[str] = []
        skipped_locked: List[str] = []
        errors: List[Dict[str, str]] = []
        eligible: List[str] = []
        for tid in thread_ids:
            if self.is_thread_writer_locked(tid) is True:
                skipped_locked.append(tid)
            else:
                eligible.append(tid)
        for i in range(0, len(eligible), max(1, chunk_size)):
            chunk = eligible[i : i + max(1, chunk_size)]
            calls = [("thread/archive", {"threadId": tid}) for tid in chunk]
            res, err = self._run_rpc_session(calls, timeout_sec=max(15.0, len(chunk) * 0.8))
            if err:
                for tid in chunk:
                    errors.append({"thread_id": tid, "error": err})
                continue
            for tid, item in zip(chunk, res):
                if item.get("error"):
                    errors.append({"thread_id": tid, "error": str(item["error"])})
                else:
                    archived.append(tid)
        return {
            "ok": len(errors) == 0,
            "archived_ids": archived,
            "archived_count": len(archived),
            "skipped_locked": skipped_locked,
            "errors": errors,
        }

    def delete_thread(self, thread_id: str) -> Dict[str, Any]:
        """Permanently delete an idle Codex thread via official `thread/delete` RPC."""
        if self.is_thread_writer_locked(thread_id) is True:
            return {"ok": False, "locked": True, "error": f"Codex thread #{thread_id[:8]} is currently active"}
        res, err = self._run_rpc_session([("thread/delete", {"threadId": thread_id})], timeout_sec=12.0)
        if err or (res and res[0].get("error")):
            return {"ok": False, "error": err or str(res[0].get("error"))}
        return {"ok": True, "thread_id": thread_id, "deleted": True}

    # ------------------------------------------------------------------
    # Codex Desktop Native Foldable Sections (threadSection/* RPCs)
    # ------------------------------------------------------------------

    BRIDGE_SECTION_SPECS: Dict[str, Dict[str, str]] = {
        "codex": {"name": "❖ Codex", "icon": "terminal", "color": "green"},
        "antigravity": {"name": "✦ Antigravity", "icon": "sparkles", "color": "purple"},
        "both": {"name": "⇄ Codex + Antigravity", "icon": "arrow-left-right", "color": "blue"},
    }

    def list_sections(self) -> List[Dict[str, Any]]:
        """Read existing Codex thread sections from state_5.sqlite (strictly read-only)."""
        conn = _open_ro_sqlite(self.config.codex_state_db)
        if conn is None:
            return []
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "thread_sections" not in tables:
                return []
            rows = conn.execute("SELECT id, name, appearance FROM thread_sections").fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                app_obj = None
                if r["appearance"]:
                    try:
                        app_obj = json.loads(r["appearance"])
                    except json.JSONDecodeError:
                        app_obj = None
                out.append({"id": str(r["id"]), "name": str(r["name"] or ""), "appearance": app_obj})
            return out
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def get_thread_section_id(self, thread_id: str) -> Optional[str]:
        """Return the current section ID (or '__pinned__' if pinned) for a Codex thread."""
        conn = _open_ro_sqlite(self.config.codex_state_db)
        if conn is None:
            return None
        try:
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
            sec_col = "thread_section_id" if "thread_section_id" in cols else ("section_id" if "section_id" in cols else "")
            if not sec_col:
                return None
            sel = f"{sec_col}, is_pinned" if "is_pinned" in cols else sec_col
            row = conn.execute(f"SELECT {sel} FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if not row:
                return None
            if "is_pinned" in cols and int(row["is_pinned"] or 0) == 1:
                return "__pinned__"
            val = row[sec_col]
            return str(val) if val else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def ensure_section(self, bucket: str) -> Optional[str]:
        """Ensure a named bridge foldable section exists in Codex Desktop via official `threadSection/create`."""
        spec = self.BRIDGE_SECTION_SPECS.get(bucket)
        if not spec:
            return None
        target_name = spec["name"]
        for sec in self.list_sections():
            if sec["name"].strip().lower() == target_name.lower():
                return sec["id"]
        if not self.config.codex_bin:
            return None
        res, err = self._run_rpc_session(
            [
                (
                    "threadSection/create",
                    {
                        "name": target_name,
                        "appearance": {"icon": spec["icon"], "color": spec["color"]},
                    },
                )
            ],
            timeout_sec=10.0,
        )
        if err or not res:
            return None
        sec = (res[0].get("result") or {}).get("section") or {}
        return str(sec.get("id") or "") or None

    def assign_thread_section(
        self,
        thread_id: str,
        bucket: str,
        preserve_user_sections: bool = True,
    ) -> Dict[str, Any]:
        """Move an idle Codex thread into its foldable bridge section without touching user-pinned threads."""
        if bucket not in self.BRIDGE_SECTION_SPECS:
            return {"ok": False, "error": f"Unknown section bucket: {bucket}"}
        if self.is_thread_writer_locked(thread_id) is True:
            return {"ok": False, "locked": True, "error": "Codex thread writer lock is active"}

        all_sections = self.list_sections()
        bridge_names = {s["name"].lower() for s in self.BRIDGE_SECTION_SPECS.values()}
        bridge_sec_ids = {s["id"] for s in all_sections if s["name"].strip().lower() in bridge_names}
        cur_sec_id = self.get_thread_section_id(thread_id)

        # Never hijack Pinned or custom user sections!
        if preserve_user_sections and cur_sec_id and cur_sec_id not in bridge_sec_ids:
            return {"ok": True, "skipped": True, "reason": "preserved_user_section", "section_id": cur_sec_id}

        target_sec_id = self.ensure_section(bucket)
        if not target_sec_id:
            return {"ok": False, "error": f"Unable to ensure Codex section for {bucket}"}
        if cur_sec_id == target_sec_id:
            return {"ok": True, "unchanged": True, "section_id": target_sec_id, "bucket": bucket}

        _, err = self._run_rpc_session(
            [("thread/section/move", {"threadId": thread_id, "sectionId": target_sec_id})],
            timeout_sec=10.0,
        )
        if err:
            return {"ok": False, "error": err, "section_id": target_sec_id}
        return {"ok": True, "moved": True, "section_id": target_sec_id, "bucket": bucket}

    def clear_bridge_sections(self) -> Dict[str, Any]:
        """Return threads inside bridge-created global sections back to their Projects & remove empty bridge sections."""
        if not self.config.codex_bin:
            return {"ok": False, "error": "codex binary not found"}
        bridge_names = {s["name"].lower() for s in self.BRIDGE_SECTION_SPECS.values()}
        bridge_secs = [s for s in self.list_sections() if s["name"].strip().lower() in bridge_names]
        if not bridge_secs:
            return {"ok": True, "unassigned": 0, "deleted_sections": 0}
        sec_ids = [s["id"] for s in bridge_secs]

        # Find all threads currently in bridge sections
        conn = _open_ro_sqlite(self.config.codex_state_db)
        tids: List[str] = []
        if conn is not None:
            try:
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
                sec_col = "thread_section_id" if "thread_section_id" in cols else ("section_id" if "section_id" in cols else "")
                if sec_col:
                    ph = ",".join("?" for _ in sec_ids)
                    rows = conn.execute(f"SELECT id FROM threads WHERE {sec_col} IN ({ph})", sec_ids).fetchall()
                    tids = [str(r["id"]) for r in rows]
            except sqlite3.Error:
                pass
            finally:
                conn.close()

        move_calls: List[Tuple[str, Dict[str, Any]]] = []
        for tid in tids:
            if self.is_thread_writer_locked(tid) is True:
                continue
            move_calls.append(("thread/section/move", {"threadId": tid, "sectionId": None}))

        unassigned = 0
        if move_calls:
            res_moves, err = self._run_rpc_session(move_calls, timeout_sec=max(15.0, len(move_calls) * 0.5))
            if not err:
                unassigned = sum(1 for r in res_moves if not r.get("error"))

        del_calls: List[Tuple[str, Dict[str, Any]]] = [
            ("threadSection/delete", {"sectionId": sid}) for sid in sec_ids
        ]
        deleted = 0
        if del_calls:
            res_del, err = self._run_rpc_session(del_calls, timeout_sec=15.0)
            if not err:
                deleted = sum(1 for r in res_del if not r.get("error"))
        return {"ok": True, "unassigned": unassigned, "deleted_sections": deleted}

    def inject_context_into_thread(self, thread_id: str, context_text: str) -> Dict[str, Any]:
        """Inject peer history into an existing idle Codex thread without calling the model."""
        if self.is_thread_writer_locked(thread_id):
            return {
                "ok": False,
                "locked": True,
                "error": f"Codex thread #{thread_id[:8]} currently has an active writer; skipped direct inject.",
            }
        calls: List[Tuple[str, Dict[str, Any]]] = [
            ("thread/resume", {"threadId": thread_id, "excludeTurns": True}),
            (
                "thread/inject_items",
                {
                    "threadId": thread_id,
                    "items": [
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": strip_nul_and_surrogates(context_text)}],
                        }
                    ],
                },
            ),
        ]
        _, err = self._run_rpc_session(calls, timeout_sec=12.0)
        if err:
            return {"ok": False, "error": err}
        return {"ok": True, "thread_id": thread_id}

    def queue_message(self, thread_id: str, text: str) -> Dict[str, Any]:
        """Queue a message onto a Codex thread (safe even while Desktop holds writer lock)."""
        if not self.config.codex_bin:
            return {"ok": False, "error": "codex binary not found"}
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.config.codex_home)
        clean = strip_nul_and_surrogates(redact_secrets(text))
        try:
            proc = subprocess.run(
                [self.config.codex_bin, "queue", "--thread", thread_id, "--message", clean],
                capture_output=True,
                text=True,
                timeout=12,
                env=env,
            )
            if proc.returncode == 0:
                return {"ok": True, "thread_id": thread_id, "stdout": proc.stdout.strip()}
            return {"ok": False, "error": proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
