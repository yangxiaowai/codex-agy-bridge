"""SQLite WAL state store (Schema v2) for multi-device federated sessions, events, leases, and queue."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from . import APP_ANTIGRAVITY, APP_CODEX, VALID_APPS
from .config import BridgeConfig, detect_git_context, normalize_workspace_path
from .security import (
    format_badged_session_title,
    hash_user_text,
    origin_icon_for_apps,
    redact_secrets,
    strip_nul_and_surrogates,
    strip_origin_title_prefix,
)


def now_ms() -> int:
    return int(time.time() * 1000)


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS peer_devices (
    device_id TEXT PRIMARY KEY,
    device_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'standalone',
    endpoint_url TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    last_seen_ms INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS shared_sessions (
    shared_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    repo_fingerprint TEXT NOT NULL DEFAULT '',
    git_branch TEXT NOT NULL DEFAULT '',
    latest_seq INTEGER NOT NULL DEFAULT 0,
    lamport_clock INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_shared_sessions_updated
    ON shared_sessions(archived, updated_at_ms DESC);
CREATE INDEX IF NOT EXISTS idx_shared_sessions_workspace
    ON shared_sessions(workspace_path, updated_at_ms DESC);
CREATE INDEX IF NOT EXISTS idx_shared_sessions_repo
    ON shared_sessions(repo_fingerprint, updated_at_ms DESC);

CREATE TABLE IF NOT EXISTS session_bindings (
    shared_id TEXT NOT NULL REFERENCES shared_sessions(shared_id) ON DELETE CASCADE,
    app_kind TEXT NOT NULL,
    native_id TEXT NOT NULL,
    device_id TEXT NOT NULL DEFAULT '',
    device_name TEXT NOT NULL DEFAULT '',
    originator TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    synced_seq INTEGER NOT NULL DEFAULT 0,
    harvested_cursor TEXT NOT NULL DEFAULT '',
    sync_mode TEXT NOT NULL DEFAULT 'auto_delta',
    bound_at_ms INTEGER NOT NULL,
    last_active_at_ms INTEGER NOT NULL,
    PRIMARY KEY (app_kind, native_id)
);

CREATE INDEX IF NOT EXISTS idx_bindings_shared
    ON session_bindings(shared_id, app_kind);

CREATE TABLE IF NOT EXISTS shared_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL DEFAULT '',
    shared_id TEXT NOT NULL REFERENCES shared_sessions(shared_id) ON DELETE CASCADE,
    dedup_key TEXT NOT NULL,
    origin_app TEXT NOT NULL,
    origin_native_id TEXT NOT NULL,
    origin_client TEXT NOT NULL DEFAULT '',
    origin_device_id TEXT NOT NULL DEFAULT '',
    origin_device_name TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    content_md TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    changed_files_json TEXT NOT NULL DEFAULT '[]',
    raw_ref TEXT NOT NULL DEFAULT '',
    git_branch TEXT NOT NULL DEFAULT '',
    git_sha TEXT NOT NULL DEFAULT '',
    lamport_ts INTEGER NOT NULL DEFAULT 0,
    created_at_ms INTEGER NOT NULL,
    UNIQUE(shared_id, dedup_key)
);

CREATE INDEX IF NOT EXISTS idx_events_shared_seq
    ON shared_events(shared_id, seq ASC);
CREATE INDEX IF NOT EXISTS idx_events_lamport
    ON shared_events(lamport_ts ASC, seq ASC);

CREATE TABLE IF NOT EXISTS session_leases (
    shared_id TEXT PRIMARY KEY REFERENCES shared_sessions(shared_id) ON DELETE CASCADE,
    holder_app TEXT NOT NULL,
    holder_native_id TEXT NOT NULL,
    holder_client TEXT NOT NULL DEFAULT '',
    holder_device_id TEXT NOT NULL DEFAULT '',
    holder_device_name TEXT NOT NULL DEFAULT '',
    holder_pid INTEGER NOT NULL DEFAULT 0,
    lease_token TEXT NOT NULL,
    acquired_at_ms INTEGER NOT NULL,
    heartbeat_at_ms INTEGER NOT NULL,
    ttl_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS message_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shared_id TEXT NOT NULL REFERENCES shared_sessions(shared_id) ON DELETE CASCADE,
    target_app TEXT NOT NULL,
    target_device_id TEXT NOT NULL DEFAULT '',
    sender_app TEXT NOT NULL,
    sender_native_id TEXT NOT NULL DEFAULT '',
    sender_device_name TEXT NOT NULL DEFAULT '',
    message_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    error_text TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_queue_shared_status
    ON message_queue(shared_id, status, id ASC);

CREATE TABLE IF NOT EXISTS shared_projects (
    project_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    codex_name TEXT NOT NULL DEFAULT '',
    agy_name TEXT NOT NULL DEFAULT '',
    codex_project_id TEXT NOT NULL DEFAULT '',
    agy_project_id TEXT NOT NULL DEFAULT '',
    workspace_paths_json TEXT NOT NULL DEFAULT '[]',
    repo_fingerprint TEXT NOT NULL DEFAULT '',
    contributing_apps_json TEXT NOT NULL DEFAULT '[]',
    lamport_clock INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shared_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor_app TEXT NOT NULL DEFAULT '',
    actor_native_id TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_journal_shared
    ON sync_journal(shared_id, id DESC);
"""

# Backwards-compatible column migrations from Schema v1 -> v2
_MIGRATIONS = (
    ("shared_sessions", "repo_fingerprint", "TEXT NOT NULL DEFAULT ''"),
    ("shared_sessions", "git_branch", "TEXT NOT NULL DEFAULT ''"),
    ("shared_sessions", "lamport_clock", "INTEGER NOT NULL DEFAULT 0"),
    ("session_bindings", "device_id", "TEXT NOT NULL DEFAULT ''"),
    ("session_bindings", "device_name", "TEXT NOT NULL DEFAULT ''"),
    ("shared_events", "event_id", "TEXT NOT NULL DEFAULT ''"),
    ("shared_events", "origin_device_id", "TEXT NOT NULL DEFAULT ''"),
    ("shared_events", "origin_device_name", "TEXT NOT NULL DEFAULT ''"),
    ("shared_events", "git_branch", "TEXT NOT NULL DEFAULT ''"),
    ("shared_events", "git_sha", "TEXT NOT NULL DEFAULT ''"),
    ("shared_events", "lamport_ts", "INTEGER NOT NULL DEFAULT 0"),
    ("shared_events", "content_hash", "TEXT NOT NULL DEFAULT ''"),
    ("session_leases", "holder_device_id", "TEXT NOT NULL DEFAULT ''"),
    ("session_leases", "holder_device_name", "TEXT NOT NULL DEFAULT ''"),
    ("message_queue", "target_device_id", "TEXT NOT NULL DEFAULT ''"),
    ("message_queue", "sender_device_name", "TEXT NOT NULL DEFAULT ''"),
)


_VALID_HARNESS_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def is_valid_harness_kind(app_kind: str) -> bool:
    s = str(app_kind or "").strip()
    return s in VALID_APPS or bool(_VALID_HARNESS_SLUG_RE.match(s))


def order_contributing_apps(found: set[str]) -> List[str]:
    core = [a for a in (APP_CODEX, APP_ANTIGRAVITY) if a in found]
    extras = sorted(a for a in found if a and a not in (APP_CODEX, APP_ANTIGRAVITY))
    return core + extras


class BridgeStore:
    """Thread- and multi-process-safe SQLite WAL persistence layer with CRDT-style multi-device merge."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.db_path: Path = config.db_path
        self.device = self.config.get_device_identity()
        self._event_hydrator: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None
        self._native_source_checker: Optional[Callable[[str, str, str], bool]] = None
        self._fallback_codex: Any = None
        self._fallback_agy: Any = None
        self._init_schema()
        self.upsert_peer_device(
            device_id=self.device["device_id"],
            device_name=self.device["device_name"],
            role=self.config.load_remote_config().mode,
            platform_name=self.device.get("platform", ""),
        )

    def set_event_hydrator(
        self,
        hydrator: Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]],
        source_checker: Optional[Callable[[str, str, str], bool]] = None,
    ) -> None:
        """Register SyncEngine's shared adapter hydrator & native source checker for pointer events."""
        self._event_hydrator = hydrator
        if source_checker is not None:
            self._native_source_checker = source_checker

    def has_local_native_source(
        self,
        origin_app: str,
        origin_native_id: str,
        raw_ref: str,
    ) -> bool:
        """Return True iff `raw_ref` points to an existing local harness log/DB on this machine."""
        if not raw_ref or not origin_native_id:
            return False
        if origin_app == APP_CODEX:
            if raw_ref.startswith("thread_items:"):
                return self.config.codex_history_db.is_file()
            if raw_ref.startswith("rollout:"):
                return self.config.codex_state_db.is_file() or (self.config.codex_home / "sessions").is_dir()
            return False
        if origin_app == APP_ANTIGRAVITY and raw_ref.startswith("transcript:"):
            logs_dir = self.config.agy_brain_dir / origin_native_id / ".system_generated" / "logs"
            return (logs_dir / "transcript.jsonl").is_file() or (logs_dir / "transcript_full.jsonl").is_file()
        if self._native_source_checker is not None:
            return bool(self._native_source_checker(origin_app, origin_native_id, raw_ref))
        return False

    def hydrate_events(self, events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Lazily load `content_md` and `changed_files` directly from the origin app's native DB/transcript."""
        if not events:
            return events
        my_did = self.device["device_id"]
        needs = any(
            not ev.get("content_md")
            and bool(ev.get("raw_ref"))
            and (not ev.get("origin_device_id") or ev.get("origin_device_id") == my_did)
            for ev in events
        )
        if not needs:
            return events
        if self._event_hydrator is not None:
            return self._event_hydrator(events)

        # Standalone BridgeStore fallback (when used outside SyncEngine, e.g. FolderSyncTransport)
        if self._fallback_codex is None or self._fallback_agy is None:
            from .agy_adapter import AgyAdapter
            from .codex_adapter import CodexAdapter

            self._fallback_codex = CodexAdapter(self.config)
            self._fallback_agy = AgyAdapter(self.config)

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
                self._fallback_codex.hydrate_pointer_events(native_id, group)
            elif app_kind == APP_ANTIGRAVITY:
                self._fallback_agy.hydrate_pointer_events(native_id, group)
        return events

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def _tx(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            for table, col, ddl in _MIGRATIONS:
                existing_cols = {
                    r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', '3')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('lamport_clock', '0')"
            )
        finally:
            conn.close()

    def _next_lamport(self, conn: sqlite3.Connection, observed: int = 0) -> int:
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'lamport_clock'"
        ).fetchone()
        cur = int(row["value"]) if row else 0
        nxt = max(cur, int(observed)) + 1
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('lamport_clock', ?)",
            (str(nxt),),
        )
        return nxt

    def current_lamport(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'lamport_clock'"
            ).fetchone()
            return int(row["value"]) if row else 0
        finally:
            conn.close()

    def get_meta(self, key: str, default: str = "") -> str:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default
        finally:
            conn.close()

    def set_meta(self, key: str, value: str) -> None:
        with self._tx(immediate=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (key, str(value)),
            )

    def delete_meta(self, key: str) -> None:
        with self._tx(immediate=True) as conn:
            conn.execute("DELETE FROM schema_meta WHERE key = ?", (key,))

    # ------------------------------------------------------------------
    # Invisible Antigravity Mirror Push Coordination & Anti-Echo Hashes
    # ------------------------------------------------------------------

    def register_pending_agy_push(
        self,
        conversation_id: str,
        shared_id: str,
        skip_first_user: bool = True,
        first_user_text: str = "",
        ttl_ms: int = 30000,
    ) -> None:
        payload = {
            "shared_id": shared_id,
            "skip_first_user": bool(skip_first_user),
            "first_user_text": first_user_text[:200],
            "expires_at_ms": now_ms() + max(5000, int(ttl_ms)),
        }
        self.set_meta(f"pending_agy_push:{conversation_id}", json.dumps(payload, ensure_ascii=False))

    def peek_pending_agy_push(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        raw = self.get_meta(f"pending_agy_push:{conversation_id}", "")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or int(data.get("expires_at_ms") or 0) < now_ms():
            return None
        return data

    def consume_pending_agy_push(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        key = f"pending_agy_push:{conversation_id}"
        with self._tx(immediate=True) as conn:
            row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM schema_meta WHERE key = ?", (key,))
        try:
            data = json.loads(str(row["value"]))
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or int(data.get("expires_at_ms") or 0) < now_ms():
            return None
        return data

    def register_pending_agy_push_by_hash(
        self,
        text_hash: str,
        shared_id: str,
        skip_first_user: bool = True,
        ttl_ms: int = 30000,
    ) -> None:
        """Register a short-lived hash-keyed push for single-call CreateConversation(prompt=clean_turn1)."""
        if not text_hash:
            return
        payload = {
            "shared_id": shared_id,
            "skip_first_user": bool(skip_first_user),
            "expires_at_ms": now_ms() + max(5000, int(ttl_ms)),
        }
        self.set_meta(f"pending_agy_hash:{text_hash}", json.dumps(payload, ensure_ascii=False))

    def peek_pending_agy_push_by_hash(self, text_hash: str) -> Optional[Dict[str, Any]]:
        if not text_hash:
            return None
        raw = self.get_meta(f"pending_agy_hash:{text_hash}", "")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or int(data.get("expires_at_ms") or 0) < now_ms():
            return None
        return data

    def consume_pending_agy_push_by_hash(self, text_hash: str) -> Optional[Dict[str, Any]]:
        if not text_hash:
            return None
        key = f"pending_agy_hash:{text_hash}"
        with self._tx(immediate=True) as conn:
            row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM schema_meta WHERE key = ?", (key,))
        try:
            data = json.loads(str(row["value"]))
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or int(data.get("expires_at_ms") or 0) < now_ms():
            return None
        return data

    def record_agy_mirrored_user_hashes(self, conversation_id: str, hashes: List[str]) -> None:
        clean = [h for h in hashes if h]
        if not clean:
            return
        key = f"agy_mirrored_hashes:{conversation_id}"
        with self._tx(immediate=True) as conn:
            row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
            existing: List[str] = []
            if row:
                try:
                    loaded = json.loads(str(row["value"]))
                    if isinstance(loaded, list):
                        existing = [str(x) for x in loaded]
                except json.JSONDecodeError:
                    pass
            seen = set(existing)
            for h in clean:
                if h not in seen:
                    existing.append(h)
                    seen.add(h)
            # Keep last 400 hashes bounded
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (key, json.dumps(existing[-400:])),
            )

    def get_agy_mirrored_user_hashes(self, conversation_id: str) -> set[str]:
        raw = self.get_meta(f"agy_mirrored_hashes:{conversation_id}", "")
        if not raw:
            return set()
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, list):
                return {str(x) for x in loaded if x}
        except json.JSONDecodeError:
            pass
        return set()

    # ------------------------------------------------------------------
    # Peer Devices Registry
    # ------------------------------------------------------------------

    def upsert_peer_device(
        self,
        device_id: str,
        device_name: str,
        role: str = "standalone",
        endpoint_url: str = "",
        platform_name: str = "",
        last_seen_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        ts = int(last_seen_ms or now_ms())
        with self._tx(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO peer_devices(device_id, device_name, role, endpoint_url, platform, last_seen_ms)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    device_name = CASE WHEN excluded.device_name != '' THEN excluded.device_name ELSE peer_devices.device_name END,
                    role = CASE WHEN excluded.role != '' THEN excluded.role ELSE peer_devices.role END,
                    endpoint_url = CASE WHEN excluded.endpoint_url != '' THEN excluded.endpoint_url ELSE peer_devices.endpoint_url END,
                    platform = CASE WHEN excluded.platform != '' THEN excluded.platform ELSE peer_devices.platform END,
                    last_seen_ms = MAX(peer_devices.last_seen_ms, excluded.last_seen_ms)
                """,
                (device_id, device_name, role, endpoint_url, platform_name, ts),
            )
            row = conn.execute(
                "SELECT * FROM peer_devices WHERE device_id = ?", (device_id,)
            ).fetchone()
        return dict(row)

    def list_peer_devices(self) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM peer_devices ORDER BY last_seen_ms DESC"
            ).fetchall()
            ts = now_ms()
            out = []
            for r in rows:
                d = dict(r)
                d["is_local"] = d["device_id"] == self.device["device_id"]
                d["online"] = d["is_local"] or (ts - int(d["last_seen_ms"]) < 60_000)
                out.append(d)
            return out
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Shared Sessions & Bindings
    # ------------------------------------------------------------------

    def create_shared_session(
        self,
        title: str = "",
        workspace_path: str = "",
        shared_id: Optional[str] = None,
        repo_fingerprint: str = "",
        git_branch: str = "",
        created_at_ms: Optional[int] = None,
        updated_at_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        sid = shared_id or str(uuid.uuid4())
        ts = now_ms()
        c_ms = int(created_at_ms) if (created_at_ms and int(created_at_ms) > 0) else ts
        u_ms = int(updated_at_ms) if (updated_at_ms and int(updated_at_ms) > 0) else c_ms
        if u_ms < c_ms:
            u_ms = c_ms
        norm_ws = normalize_workspace_path(workspace_path)
        if norm_ws and not repo_fingerprint:
            git_info = detect_git_context(norm_ws)
            repo_fingerprint = git_info["repo_fingerprint"]
            git_branch = git_branch or git_info["git_branch"]
        clean_title = strip_origin_title_prefix(title) or f"Shared Session {sid[:8]}"
        with self._tx(immediate=True) as conn:
            lclk = self._next_lamport(conn)
            conn.execute(
                """
                INSERT INTO shared_sessions(
                    shared_id, title, workspace_path, repo_fingerprint, git_branch,
                    latest_seq, lamport_clock, archived, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, ?, ?)
                """,
                (sid, clean_title, norm_ws, repo_fingerprint, git_branch, lclk, c_ms, u_ms),
            )
            self._append_journal(
                conn,
                sid,
                "session_created",
                details={"title": clean_title, "workspace": norm_ws, "repo_fingerprint": repo_fingerprint},
            )
            row = conn.execute(
                "SELECT * FROM shared_sessions WHERE shared_id = ?", (sid,)
            ).fetchone()
        return self._row_to_session(row, [], None)

    def get_session_time_bounds(self, shared_id: str) -> Tuple[int, int]:
        """Return canonical (created_at_ms, updated_at_ms) based on real shared_events timestamps."""
        conn = self._connect()
        try:
            erow = conn.execute(
                """
                SELECT MIN(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS min_ts,
                       MAX(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS max_ts
                  FROM shared_events
                 WHERE shared_id = ?
                """,
                (shared_id,),
            ).fetchone()
            srow = conn.execute(
                "SELECT created_at_ms, updated_at_ms FROM shared_sessions WHERE shared_id = ?",
                (shared_id,),
            ).fetchone()
            min_ev = int(erow["min_ts"] or 0) if erow else 0
            max_ev = int(erow["max_ts"] or 0) if erow else 0
            if min_ev > 0 and max_ev > 0:
                return min_ev, max(min_ev, max_ev)
            if srow:
                c_ms = int(srow["created_at_ms"] or 0)
                u_ms = int(srow["updated_at_ms"] or c_ms)
                return c_ms, max(c_ms, u_ms)
            return 0, 0
        finally:
            conn.close()

    def sync_session_timestamps(
        self,
        shared_id: str,
        created_at_ms: int = 0,
        updated_at_ms: int = 0,
    ) -> Tuple[int, int]:
        """Align shared_sessions.created_at_ms / updated_at_ms with canonical activity timestamps."""
        with self._tx(immediate=True) as conn:
            srow = conn.execute(
                "SELECT created_at_ms, updated_at_ms FROM shared_sessions WHERE shared_id = ?",
                (shared_id,),
            ).fetchone()
            if not srow:
                return 0, 0
            erow = conn.execute(
                """
                SELECT MIN(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS min_ts,
                       MAX(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS max_ts
                  FROM shared_events
                 WHERE shared_id = ?
                """,
                (shared_id,),
            ).fetchone()
            ev_min = int(erow["min_ts"] or 0) if erow else 0
            ev_max = int(erow["max_ts"] or 0) if erow else 0
            cands_min = [v for v in (ev_min, int(created_at_ms or 0)) if v > 0]
            cands_max = [v for v in (ev_max, int(updated_at_ms or 0)) if v > 0]
            eff_c = min(cands_min) if cands_min else int(srow["created_at_ms"] or 0)
            eff_u = max(cands_max) if cands_max else int(srow["updated_at_ms"] or eff_c)
            if eff_u < eff_c:
                eff_u = eff_c
            if eff_c != int(srow["created_at_ms"] or 0) or eff_u != int(srow["updated_at_ms"] or 0):
                conn.execute(
                    "UPDATE shared_sessions SET created_at_ms = ?, updated_at_ms = ? WHERE shared_id = ?",
                    (eff_c, eff_u, shared_id),
                )
            return eff_c, eff_u

    def get_contributing_apps(self, shared_id: str) -> List[str]:
        """Return ordered distinct apps that have authored events in this shared session."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT origin_app FROM shared_events WHERE shared_id = ?",
                (shared_id,),
            ).fetchall()
            found = {str(r["origin_app"]) for r in rows if r["origin_app"]}
            if not found:
                brows = conn.execute(
                    "SELECT DISTINCT app_kind FROM session_bindings WHERE shared_id = ?",
                    (shared_id,),
                ).fetchall()
                found = {str(r["app_kind"]) for r in brows if r["app_kind"]}
            ordered = [a for a in (APP_CODEX, APP_ANTIGRAVITY) if a in found]
            return ordered
        finally:
            conn.close()

    def get_shared_session(self, shared_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM shared_sessions WHERE shared_id = ?", (shared_id,)
            ).fetchone()
            if not row:
                return None
            bindings = conn.execute(
                "SELECT * FROM session_bindings WHERE shared_id = ? ORDER BY bound_at_ms ASC",
                (shared_id,),
            ).fetchall()
            lease = conn.execute(
                "SELECT * FROM session_leases WHERE shared_id = ?", (shared_id,)
            ).fetchone()
            pending_q = conn.execute(
                "SELECT COUNT(*) FROM message_queue WHERE shared_id = ? AND status = 'pending'",
                (shared_id,),
            ).fetchone()[0]
            ev_apps = [
                str(r["origin_app"])
                for r in conn.execute(
                    "SELECT DISTINCT origin_app FROM shared_events WHERE shared_id = ?",
                    (shared_id,),
                ).fetchall()
                if r["origin_app"]
            ]
            result = self._row_to_session(row, bindings, lease, ev_apps)
            result["pending_queue_count"] = int(pending_q)
            return result
        finally:
            conn.close()

    def list_shared_sessions(
        self,
        workspace_path: Optional[str] = None,
        repo_fingerprint: Optional[str] = None,
        include_archived: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            clauses = []
            params: List[Any] = []
            if not include_archived:
                clauses.append("archived = 0")
            if workspace_path:
                norm = normalize_workspace_path(workspace_path)
                fp = repo_fingerprint or detect_git_context(norm).get("repo_fingerprint", "")
                if fp:
                    clauses.append("(workspace_path = ? OR repo_fingerprint = ?)")
                    params.extend([norm, fp])
                else:
                    clauses.append("workspace_path = ?")
                    params.append(norm)
            elif repo_fingerprint:
                clauses.append("repo_fingerprint = ?")
                params.append(repo_fingerprint)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(limit)
            rows = conn.execute(
                f"SELECT * FROM shared_sessions {where} ORDER BY updated_at_ms DESC LIMIT ?",
                params,
            ).fetchall()
            if not rows:
                return []

            sids = [str(r["shared_id"]) for r in rows]
            ph = ",".join("?" for _ in sids)

            # Batch-fetch bindings + unsynced_peer_events, leases, pending queue counts, and contributing apps
            # in 4 constant O(1) queries instead of 4*N + 2*M per-session queries!
            bindings_by_sid: Dict[str, List[Dict[str, Any]]] = {sid: [] for sid in sids}
            for br in conn.execute(
                f"""
                SELECT b.*,
                       (
                         SELECT COUNT(*)
                           FROM shared_events e
                          WHERE e.shared_id = b.shared_id
                            AND e.seq > b.synced_seq
                            AND NOT (e.origin_app = b.app_kind AND e.origin_native_id = b.native_id)
                       ) AS unsynced_peer_events
                  FROM session_bindings b
                 WHERE b.shared_id IN ({ph})
                 ORDER BY b.bound_at_ms ASC
                """,
                sids,
            ).fetchall():
                bd = dict(br)
                bd["unsynced_peer_events"] = int(bd.get("unsynced_peer_events") or 0)
                bindings_by_sid.setdefault(str(br["shared_id"]), []).append(bd)

            leases_by_sid: Dict[str, sqlite3.Row] = {
                str(lr["shared_id"]): lr
                for lr in conn.execute(
                    f"SELECT * FROM session_leases WHERE shared_id IN ({ph})",
                    sids,
                ).fetchall()
            }

            pending_q_by_sid: Dict[str, int] = {
                str(qr["shared_id"]): int(qr["cnt"] or 0)
                for qr in conn.execute(
                    f"""
                    SELECT shared_id, COUNT(*) AS cnt
                      FROM message_queue
                     WHERE shared_id IN ({ph}) AND status = 'pending'
                     GROUP BY shared_id
                    """,
                    sids,
                ).fetchall()
            }

            ev_apps_by_sid: Dict[str, List[str]] = {sid: [] for sid in sids}
            for er in conn.execute(
                f"""
                SELECT shared_id, origin_app
                  FROM shared_events
                 WHERE shared_id IN ({ph})
                 GROUP BY shared_id, origin_app
                """,
                sids,
            ).fetchall():
                if er["origin_app"]:
                    ev_apps_by_sid.setdefault(str(er["shared_id"]), []).append(str(er["origin_app"]))

            results: List[Dict[str, Any]] = []
            for row in rows:
                sid = str(row["shared_id"])
                item = self._row_to_session(
                    row,
                    bindings_by_sid.get(sid, []),  # type: ignore[arg-type]
                    leases_by_sid.get(sid),
                    ev_apps_by_sid.get(sid, []),
                )
                item["pending_queue_count"] = pending_q_by_sid.get(sid, 0)
                results.append(item)
            return results
        finally:
            conn.close()

    def bind_native_session(
        self,
        shared_id: str,
        app_kind: str,
        native_id: str,
        originator: str = "",
        model: str = "",
        synced_seq: int = 0,
        harvested_cursor: str = "",
        sync_mode: str = "auto_delta",
        device_id: Optional[str] = None,
        device_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not is_valid_harness_kind(app_kind):
            raise ValueError(f"Unsupported app_kind: {app_kind}")
        ts = now_ms()
        did = device_id or self.device["device_id"]
        dname = device_name or self.device["device_name"]
        with self._tx(immediate=True) as conn:
            exists = conn.execute(
                "SELECT shared_id FROM shared_sessions WHERE shared_id = ?", (shared_id,)
            ).fetchone()
            if not exists:
                raise KeyError(f"Shared session not found: {shared_id}")
            lclk = self._next_lamport(conn)
            conn.execute(
                """
                INSERT INTO session_bindings(
                    shared_id, app_kind, native_id, device_id, device_name, originator, model,
                    synced_seq, harvested_cursor, sync_mode, bound_at_ms, last_active_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(app_kind, native_id) DO UPDATE SET
                    shared_id = excluded.shared_id,
                    device_id = CASE WHEN excluded.device_id != '' THEN excluded.device_id ELSE session_bindings.device_id END,
                    device_name = CASE WHEN excluded.device_name != '' THEN excluded.device_name ELSE session_bindings.device_name END,
                    originator = CASE WHEN excluded.originator != '' THEN excluded.originator ELSE session_bindings.originator END,
                    model = CASE WHEN excluded.model != '' THEN excluded.model ELSE session_bindings.model END,
                    sync_mode = excluded.sync_mode,
                    last_active_at_ms = excluded.last_active_at_ms
                """,
                (
                    shared_id,
                    app_kind,
                    native_id,
                    did,
                    dname,
                    originator,
                    model,
                    synced_seq,
                    harvested_cursor,
                    sync_mode,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "UPDATE shared_sessions SET lamport_clock = ? WHERE shared_id = ?",
                (lclk, shared_id),
            )
            self._append_journal(
                conn,
                shared_id,
                "binding_added",
                actor_app=app_kind,
                actor_native_id=native_id,
                details={"device_name": dname, "originator": originator, "model": model},
            )
        return self.get_shared_session(shared_id)  # type: ignore[return-value]

    def unbind_native_session(self, app_kind: str, native_id: str) -> bool:
        with self._tx(immediate=True) as conn:
            row = conn.execute(
                "SELECT shared_id FROM session_bindings WHERE app_kind = ? AND native_id = ?",
                (app_kind, native_id),
            ).fetchone()
            if not row:
                return False
            sid = row["shared_id"]
            conn.execute(
                "DELETE FROM session_bindings WHERE app_kind = ? AND native_id = ?",
                (app_kind, native_id),
            )
            self._append_journal(
                conn, sid, "binding_removed", actor_app=app_kind, actor_native_id=native_id
            )
            return True

    def archive_shared_session(self, shared_id: str, archived: bool = True) -> bool:
        """Mark a shared session as archived (or unarchived) in bridge.sqlite."""
        with self._tx(immediate=True) as conn:
            row = conn.execute(
                "SELECT shared_id FROM shared_sessions WHERE shared_id = ?", (shared_id,)
            ).fetchone()
            if not row:
                return False
            lclk = self._next_lamport(conn)
            conn.execute(
                "UPDATE shared_sessions SET archived = ?, lamport_clock = ? WHERE shared_id = ?",
                (1 if archived else 0, lclk, shared_id),
            )
            self._append_journal(
                conn,
                shared_id,
                "session_archived" if archived else "session_unarchived",
                actor_app="user",
                actor_native_id="bridge",
            )
            return True

    def delete_shared_session(self, shared_id: str) -> bool:
        """Permanently remove a shared session and its bindings/events/leases from bridge.sqlite."""
        with self._tx(immediate=True) as conn:
            row = conn.execute(
                "SELECT shared_id FROM shared_sessions WHERE shared_id = ?", (shared_id,)
            ).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM session_leases WHERE shared_id = ?", (shared_id,))
            conn.execute("DELETE FROM message_queue WHERE shared_id = ?", (shared_id,))
            conn.execute("DELETE FROM shared_events WHERE shared_id = ?", (shared_id,))
            conn.execute("DELETE FROM session_bindings WHERE shared_id = ?", (shared_id,))
            conn.execute("DELETE FROM shared_sessions WHERE shared_id = ?", (shared_id,))
            return True

    def find_binding(self, app_kind: str, native_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM session_bindings WHERE app_kind = ? AND native_id = ?",
                (app_kind, native_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_bindings_for_shared(self, shared_id: str) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM session_bindings WHERE shared_id = ? ORDER BY bound_at_ms ASC",
                (shared_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def update_binding_cursors(
        self,
        app_kind: str,
        native_id: str,
        synced_seq: Optional[int] = None,
        harvested_cursor: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        ts = now_ms()
        sets = ["last_active_at_ms = ?"]
        params: List[Any] = [ts]
        if synced_seq is not None:
            sets.append("synced_seq = MAX(synced_seq, ?)")
            params.append(int(synced_seq))
        if harvested_cursor is not None:
            sets.append("harvested_cursor = ?")
            params.append(str(harvested_cursor))
        if model:
            sets.append("model = ?")
            params.append(model)
        params.extend([app_kind, native_id])
        with self._tx(immediate=True) as conn:
            conn.execute(
                f"UPDATE session_bindings SET {', '.join(sets)} WHERE app_kind = ? AND native_id = ?",
                params,
            )

    def update_session_metadata(
        self,
        shared_id: str,
        title: Optional[str] = None,
        archived: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        ts = now_ms()
        with self._tx(immediate=True) as conn:
            lclk = self._next_lamport(conn)
            sets = ["updated_at_ms = ?", "lamport_clock = ?"]
            params: List[Any] = [ts, lclk]
            if title is not None:
                sets.append("title = ?")
                params.append(strip_nul_and_surrogates(title).strip())
            if archived is not None:
                sets.append("archived = ?")
                params.append(1 if archived else 0)
            params.append(shared_id)
            conn.execute(
                f"UPDATE shared_sessions SET {', '.join(sets)} WHERE shared_id = ?",
                params,
            )
        return self.get_shared_session(shared_id)

    # ------------------------------------------------------------------
    # Shared Events (Canonical Ledger)
    # ------------------------------------------------------------------

    def append_events(
        self,
        shared_id: str,
        events: List[Dict[str, Any]],
        advance_origin_binding: bool = True,
    ) -> Tuple[int, int]:
        """Idempotently append normalized events using (shared_id, dedup_key).

        Pre-filters already-stored `dedup_key`s before opening a write transaction so
        periodic Auto-Sync sweeps incur zero Lamport increments, zero `sqlite_sequence`
        churn, and zero WAL page writes when no new events arrived.
        """
        if not events:
            session = self.get_shared_session(shared_id)
            return 0, int(session["latest_seq"]) if session else 0

        # Fast read-only pre-deduplication before acquiring an IMMEDIATE write lock
        ro_conn = self._connect()
        try:
            existing_keys = {
                str(r[0])
                for r in ro_conn.execute(
                    "SELECT dedup_key FROM shared_events WHERE shared_id = ?",
                    (shared_id,),
                ).fetchall()
            }
            seq_row = ro_conn.execute(
                "SELECT latest_seq FROM shared_sessions WHERE shared_id = ?",
                (shared_id,),
            ).fetchone()
            current_latest_seq = int(seq_row[0]) if seq_row else 0
        finally:
            ro_conn.close()

        seen_in_batch: set[str] = set()
        pending_events: List[Dict[str, Any]] = []
        for ev in events:
            dk = str(ev["dedup_key"])
            if dk in existing_keys or dk in seen_in_batch:
                continue
            seen_in_batch.add(dk)
            pending_events.append(ev)

        if not pending_events:
            return 0, current_latest_seq

        inserted = 0
        ts = now_ms()
        with self._tx(immediate=True) as conn:
            # Re-check any keys inserted concurrently since our read pre-filter
            live_existing = {
                str(r[0])
                for r in conn.execute(
                    "SELECT dedup_key FROM shared_events WHERE shared_id = ?",
                    (shared_id,),
                ).fetchall()
            }
            for ev in pending_events:
                dedup_key = str(ev["dedup_key"])
                if dedup_key in live_existing:
                    continue
                event_id = str(ev.get("event_id") or uuid.uuid4())
                role = str(ev.get("role") or "assistant")
                raw_ref = str(ev.get("raw_ref") or "")
                origin_app = str(ev["origin_app"])
                origin_nid = str(ev["origin_native_id"])
                orig_did = str(ev.get("origin_device_id") or self.device["device_id"])
                orig_dname = str(ev.get("origin_device_name") or self.device["device_name"])
                clean_content = strip_nul_and_surrogates(redact_secrets(str(ev.get("content_md") or "")))
                chash = str(
                    ev.get("content_hash")
                    or (hash_user_text(clean_content) if (role == "user" and clean_content) else "")
                )
                # Zero-duplicate storage: when the event already lives in this Mac's local Codex/AGY
                # database, store only the lightweight raw_ref pointer + anti-echo hash!
                if (
                    self.config.pointer_only_events
                    and orig_did == self.device["device_id"]
                    and self.has_local_native_source(origin_app, origin_nid, raw_ref)
                ):
                    stored_content = ""
                    changed_json = "[]"
                else:
                    stored_content = clean_content
                    changed_files = ev.get("changed_files") or []
                    changed_json = json.dumps(changed_files, ensure_ascii=False)

                incoming_lamport = int(ev.get("lamport_ts") or 0)
                lts = incoming_lamport if incoming_lamport > 0 else self._next_lamport(conn)
                if incoming_lamport > 0:
                    self._next_lamport(conn, observed=incoming_lamport)

                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO shared_events(
                        event_id, shared_id, dedup_key, origin_app, origin_native_id, origin_client,
                        origin_device_id, origin_device_name, model, turn_id, role, content_md,
                        content_hash, changed_files_json, raw_ref, git_branch, git_sha, lamport_ts, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        shared_id,
                        dedup_key,
                        origin_app,
                        origin_nid,
                        str(ev.get("origin_client") or ""),
                        orig_did,
                        orig_dname,
                        str(ev.get("model") or ""),
                        str(ev.get("turn_id") or ""),
                        role,
                        stored_content,
                        chash,
                        changed_json,
                        raw_ref,
                        str(ev.get("git_branch") or ""),
                        str(ev.get("git_sha") or ""),
                        lts,
                        int(ev.get("created_at_ms") or ts),
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
                    live_existing.add(dedup_key)

            row = conn.execute(
                """
                SELECT COALESCE(MAX(seq), 0) AS mseq,
                       COALESCE(MAX(lamport_ts), 0) AS ml,
                       MIN(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS min_ev_ts,
                       MAX(CASE WHEN created_at_ms > 0 THEN created_at_ms END) AS max_ev_ts
                  FROM shared_events
                 WHERE shared_id = ?
                """,
                (shared_id,),
            ).fetchone()
            latest_seq = int(row["mseq"]) if row else 0
            max_l = int(row["ml"]) if row else 0
            min_ev_ts = int(row["min_ev_ts"] or 0) if row else 0
            max_ev_ts = int(row["max_ev_ts"] or 0) if row else 0
            if inserted > 0:
                if max_ev_ts > 0:
                    eff_c = min_ev_ts if min_ev_ts > 0 else max_ev_ts
                    conn.execute(
                        """
                        UPDATE shared_sessions
                           SET latest_seq = ?,
                               lamport_clock = MAX(lamport_clock, ?),
                               created_at_ms = CASE WHEN created_at_ms > 0 THEN MIN(created_at_ms, ?) ELSE ? END,
                               updated_at_ms = ?
                         WHERE shared_id = ?
                        """,
                        (latest_seq, max_l, eff_c, eff_c, max_ev_ts, shared_id),
                    )
                else:
                    conn.execute(
                        "UPDATE shared_sessions SET latest_seq = ?, lamport_clock = MAX(lamport_clock, ?), updated_at_ms = ? WHERE shared_id = ?",
                        (latest_seq, max_l, ts, shared_id),
                    )
            if advance_origin_binding and inserted > 0:
                origins = {(str(ev["origin_app"]), str(ev["origin_native_id"])) for ev in pending_events}
                for o_app, o_nid in origins:
                    unsynced_peer = conn.execute(
                        """
                        SELECT COUNT(*) FROM shared_events e
                        JOIN session_bindings b
                          ON b.shared_id = e.shared_id
                         AND b.app_kind = ? AND b.native_id = ?
                        WHERE e.shared_id = ?
                          AND e.seq > b.synced_seq
                          AND NOT (e.origin_app = ? AND e.origin_native_id = ?)
                        """,
                        (o_app, o_nid, shared_id, o_app, o_nid),
                    ).fetchone()[0]
                    if unsynced_peer == 0:
                        conn.execute(
                            """
                            UPDATE session_bindings
                               SET synced_seq = MAX(synced_seq, ?),
                                   last_active_at_ms = ?
                             WHERE shared_id = ? AND app_kind = ? AND native_id = ?
                            """,
                            (latest_seq, ts, shared_id, o_app, o_nid),
                        )
            if inserted > 0:
                self._append_journal(
                    conn,
                    shared_id,
                    "events_appended",
                    details={"inserted": inserted, "latest_seq": latest_seq},
                )
        return inserted, latest_seq

    def get_peer_user_hashes(self, shared_id: str, exclude_app: str) -> set[str]:
        """Return SHA-256 hashes of peer-authored user prompts in O(1) without hydrating pointer rows."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT content_hash, content_md
                  FROM shared_events
                 WHERE shared_id = ? AND role = 'user' AND origin_app != ?
                """,
                (shared_id, exclude_app),
            ).fetchall()
            out: set[str] = set()
            for r in rows:
                ch = str(r["content_hash"] or "")
                if ch:
                    out.add(ch)
                elif r["content_md"]:
                    h = hash_user_text(str(r["content_md"]))
                    if h:
                        out.add(h)
            return out
        finally:
            conn.close()

    def list_events(
        self,
        shared_id: str,
        after_seq: int = 0,
        before_seq: Optional[int] = None,
        exclude_origin: Optional[Tuple[str, str]] = None,
        limit: int = 200,
        causal_order: bool = False,
        hydrate: bool = True,
    ) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            clauses = ["shared_id = ?", "seq > ?"]
            params: List[Any] = [shared_id, int(after_seq)]
            if before_seq is not None:
                clauses.append("seq < ?")
                params.append(int(before_seq))
            if exclude_origin is not None:
                clauses.append("NOT (origin_app = ? AND origin_native_id = ?)")
                params.extend([exclude_origin[0], exclude_origin[1]])
            params.append(int(limit))
            order = "created_at_ms ASC, lamport_ts ASC, seq ASC" if causal_order else "seq ASC"
            rows = conn.execute(
                f"SELECT * FROM shared_events WHERE {' AND '.join(clauses)} ORDER BY {order} LIMIT ?",
                params,
            ).fetchall()
            items = [self._row_to_event(r) for r in rows]
        finally:
            conn.close()
        if not hydrate:
            return items
        hydrated = self.hydrate_events(items)
        my_did = self.device["device_id"]
        # Filter out historical wrapper/superseded mid-turn pointer rows whose live local source
        # exists on disk and deliberately excluded them (e.g. AGENTS.md system wrappers or partial tool snapshots).
        return [
            ev
            for ev in hydrated
            if ev.get("content_md")
            or not ev.get("raw_ref")
            or (ev.get("origin_device_id") and ev.get("origin_device_id") != my_did)
            or not self.has_local_native_source(
                str(ev.get("origin_app") or ""),
                str(ev.get("origin_native_id") or ""),
                str(ev.get("raw_ref") or ""),
            )
        ]

    def count_unsynced_peer_events(self, shared_id: str, app_kind: str, native_id: str) -> int:
        conn = self._connect()
        try:
            binding = conn.execute(
                "SELECT synced_seq FROM session_bindings WHERE shared_id = ? AND app_kind = ? AND native_id = ?",
                (shared_id, app_kind, native_id),
            ).fetchone()
            synced_seq = int(binding["synced_seq"]) if binding else 0
            row = conn.execute(
                """
                SELECT COUNT(*) FROM shared_events
                 WHERE shared_id = ? AND seq > ?
                   AND NOT (origin_app = ? AND origin_native_id = ?)
                """,
                (shared_id, synced_seq, app_kind, native_id),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Federated Shared Projects (Cross-App & Cross-Device Project Registry)
    # ------------------------------------------------------------------

    def upsert_shared_project(self, project: Dict[str, Any]) -> Dict[str, Any]:
        pkey = str(project["project_key"])
        incoming_lclk = int(project.get("lamport_clock") or 0)
        ws_paths = sorted({str(p) for p in (project.get("workspace_paths") or []) if p})
        apps = [a for a in (APP_CODEX, APP_ANTIGRAVITY) if a in set(project.get("contributing_apps") or [])]

        # Fast read-only dirty check so Auto-Sync sweeps don't burn Lamport clocks on unchanged projects
        ro_conn = self._connect()
        try:
            ro_existing = ro_conn.execute(
                "SELECT * FROM shared_projects WHERE project_key = ?", (pkey,)
            ).fetchone()
        finally:
            ro_conn.close()

        if ro_existing is not None:
            try:
                old_ws = set(json.loads(ro_existing["workspace_paths_json"] or "[]"))
            except json.JSONDecodeError:
                old_ws = set()
            try:
                old_apps = set(json.loads(ro_existing["contributing_apps_json"] or "[]"))
            except json.JSONDecodeError:
                old_apps = set()
            merged_ws = sorted(old_ws | set(ws_paths))
            merged_apps = [a for a in (APP_CODEX, APP_ANTIGRAVITY) if a in (old_apps | set(apps))]
            eff_display = str(project.get("display_name") or "") or str(ro_existing["display_name"] or "")
            eff_cx_name = str(project.get("codex_name") or "") or str(ro_existing["codex_name"] or "")
            eff_ag_name = str(project.get("agy_name") or "") or str(ro_existing["agy_name"] or "")
            eff_cx_pid = str(project.get("codex_project_id") or "") or str(ro_existing["codex_project_id"] or "")
            eff_ag_pid = str(project.get("agy_project_id") or "") or str(ro_existing["agy_project_id"] or "")
            eff_fp = str(project.get("repo_fingerprint") or "") or str(ro_existing["repo_fingerprint"] or "")
            if (
                eff_display == str(ro_existing["display_name"] or "")
                and eff_cx_name == str(ro_existing["codex_name"] or "")
                and eff_ag_name == str(ro_existing["agy_name"] or "")
                and eff_cx_pid == str(ro_existing["codex_project_id"] or "")
                and eff_ag_pid == str(ro_existing["agy_project_id"] or "")
                and eff_fp == str(ro_existing["repo_fingerprint"] or "")
                and merged_ws == sorted(old_ws)
                and merged_apps == [a for a in (APP_CODEX, APP_ANTIGRAVITY) if a in old_apps]
                and incoming_lclk <= int(ro_existing["lamport_clock"] or 0)
            ):
                return self._row_to_project(ro_existing)

        ts = int(project.get("updated_at_ms") or now_ms())
        with self._tx(immediate=True) as conn:
            lclk = self._next_lamport(conn, observed=incoming_lclk)
            existing = conn.execute(
                "SELECT * FROM shared_projects WHERE project_key = ?", (pkey,)
            ).fetchone()
            if existing:
                try:
                    old_ws = set(json.loads(existing["workspace_paths_json"] or "[]"))
                except json.JSONDecodeError:
                    old_ws = set()
                try:
                    old_apps = set(json.loads(existing["contributing_apps_json"] or "[]"))
                except json.JSONDecodeError:
                    old_apps = set()
                ws_paths = sorted(old_ws | set(ws_paths))
                apps = [a for a in (APP_CODEX, APP_ANTIGRAVITY) if a in (old_apps | set(apps))]
            conn.execute(
                """
                INSERT INTO shared_projects(
                    project_key, display_name, codex_name, agy_name,
                    codex_project_id, agy_project_id, workspace_paths_json,
                    repo_fingerprint, contributing_apps_json, lamport_clock, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_key) DO UPDATE SET
                    display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE shared_projects.display_name END,
                    codex_name = CASE WHEN excluded.codex_name != '' THEN excluded.codex_name ELSE shared_projects.codex_name END,
                    agy_name = CASE WHEN excluded.agy_name != '' THEN excluded.agy_name ELSE shared_projects.agy_name END,
                    codex_project_id = CASE WHEN excluded.codex_project_id != '' THEN excluded.codex_project_id ELSE shared_projects.codex_project_id END,
                    agy_project_id = CASE WHEN excluded.agy_project_id != '' THEN excluded.agy_project_id ELSE shared_projects.agy_project_id END,
                    workspace_paths_json = excluded.workspace_paths_json,
                    repo_fingerprint = CASE WHEN excluded.repo_fingerprint != '' THEN excluded.repo_fingerprint ELSE shared_projects.repo_fingerprint END,
                    contributing_apps_json = excluded.contributing_apps_json,
                    lamport_clock = MAX(shared_projects.lamport_clock, excluded.lamport_clock),
                    updated_at_ms = MAX(shared_projects.updated_at_ms, excluded.updated_at_ms)
                """,
                (
                    pkey,
                    str(project.get("display_name") or ""),
                    str(project.get("codex_name") or ""),
                    str(project.get("agy_name") or ""),
                    str(project.get("codex_project_id") or ""),
                    str(project.get("agy_project_id") or ""),
                    json.dumps(ws_paths, ensure_ascii=False),
                    str(project.get("repo_fingerprint") or ""),
                    json.dumps(apps, ensure_ascii=False),
                    lclk,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM shared_projects WHERE project_key = ?", (pkey,)
            ).fetchone()
        return self._row_to_project(row)

    def list_saved_shared_projects(self, limit: int = 200) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM shared_projects ORDER BY updated_at_ms DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._row_to_project(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["workspace_paths"] = json.loads(d.pop("workspace_paths_json", "[]"))
        except json.JSONDecodeError:
            d["workspace_paths"] = []
        try:
            d["contributing_apps"] = json.loads(d.pop("contributing_apps_json", "[]"))
        except json.JSONDecodeError:
            d["contributing_apps"] = []
        return d

    # ------------------------------------------------------------------
    # Multi-Device Snapshot Export & CRDT-Style Idempotent Merge
    # ------------------------------------------------------------------

    def export_sync_snapshot(
        self,
        since_lamport: int = 0,
        only_device_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Export sessions, bindings, events, leases, and peer devices above since_lamport."""
        conn = self._connect()
        try:
            sessions = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM shared_sessions WHERE lamport_clock > ? ORDER BY updated_at_ms ASC",
                    (int(since_lamport),),
                ).fetchall()
            ]
            # Always include sessions referenced by exported events
            if only_device_id:
                ev_rows = conn.execute(
                    "SELECT * FROM shared_events WHERE lamport_ts > ? AND origin_device_id = ? ORDER BY lamport_ts ASC, seq ASC",
                    (int(since_lamport), only_device_id),
                ).fetchall()
            else:
                ev_rows = conn.execute(
                    "SELECT * FROM shared_events WHERE lamport_ts > ? ORDER BY lamport_ts ASC, seq ASC",
                    (int(since_lamport),),
                ).fetchall()
            events = self.hydrate_events([self._row_to_event(r) for r in ev_rows])

            sids = {s["shared_id"] for s in sessions} | {e["shared_id"] for e in events}
            if sids:
                placeholders = ",".join("?" for _ in sids)
                sessions = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM shared_sessions WHERE shared_id IN ({placeholders})",
                        list(sids),
                    ).fetchall()
                ]
                bindings = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM session_bindings WHERE shared_id IN ({placeholders})",
                        list(sids),
                    ).fetchall()
                ]
            else:
                bindings = []

            leases = [dict(r) for r in conn.execute("SELECT * FROM session_leases").fetchall()]
            devices = [dict(r) for r in conn.execute("SELECT * FROM peer_devices").fetchall()]
            projects = [
                self._row_to_project(r)
                for r in conn.execute(
                    "SELECT * FROM shared_projects WHERE lamport_clock > ? ORDER BY updated_at_ms ASC",
                    (int(since_lamport),),
                ).fetchall()
            ]

            return {
                "schema_version": 3,
                "source_device": self.device,
                "lamport_clock": self.current_lamport(),
                "exported_at_ms": now_ms(),
                "sessions": sessions,
                "bindings": bindings,
                "events": events,
                "leases": leases,
                "devices": devices,
                "projects": projects,
            }
        finally:
            conn.close()

    def merge_sync_snapshot(
        self,
        snapshot: Dict[str, Any],
        sync_leases: bool = False,
    ) -> Dict[str, int]:
        """Idempotently merge a remote device/hub snapshot into local SQLite.

        Crucially: remote events receive a fresh local monotonic `seq`, while local
        bindings' `synced_seq` is NEVER overwritten by remote cursors — guaranteeing
        every newly replicated peer event is delivered on the local device's next turn.
        """
        sessions_merged = 0
        bindings_merged = 0
        events_inserted = 0
        devices_merged = 0

        with self._tx(immediate=True) as conn:
            remote_lclk = int(snapshot.get("lamport_clock") or 0)
            if remote_lclk > 0:
                self._next_lamport(conn, observed=remote_lclk)

            for dev in snapshot.get("devices") or []:
                did = str(dev.get("device_id") or "")
                if not did:
                    continue
                conn.execute(
                    """
                    INSERT INTO peer_devices(device_id, device_name, role, endpoint_url, platform, last_seen_ms)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device_id) DO UPDATE SET
                        device_name = CASE WHEN excluded.device_name != '' THEN excluded.device_name ELSE peer_devices.device_name END,
                        role = CASE WHEN excluded.role != '' THEN excluded.role ELSE peer_devices.role END,
                        endpoint_url = CASE WHEN excluded.endpoint_url != '' THEN excluded.endpoint_url ELSE peer_devices.endpoint_url END,
                        platform = CASE WHEN excluded.platform != '' THEN excluded.platform ELSE peer_devices.platform END,
                        last_seen_ms = MAX(peer_devices.last_seen_ms, excluded.last_seen_ms)
                    """,
                    (
                        did,
                        str(dev.get("device_name") or ""),
                        str(dev.get("role") or ""),
                        str(dev.get("endpoint_url") or ""),
                        str(dev.get("platform") or ""),
                        int(dev.get("last_seen_ms") or now_ms()),
                    ),
                )
                devices_merged += 1

            for proj in snapshot.get("projects") or []:
                pkey = str(proj.get("project_key") or "")
                if not pkey:
                    continue
                ws_list = proj.get("workspace_paths") or []
                apps_list = proj.get("contributing_apps") or []
                existing_p = conn.execute(
                    "SELECT workspace_paths_json, contributing_apps_json FROM shared_projects WHERE project_key = ?",
                    (pkey,),
                ).fetchone()
                if existing_p:
                    try:
                        ws_list = sorted(set(json.loads(existing_p["workspace_paths_json"] or "[]")) | set(ws_list))
                    except json.JSONDecodeError:
                        pass
                    try:
                        apps_list = [
                            a for a in (APP_CODEX, APP_ANTIGRAVITY)
                            if a in (set(json.loads(existing_p["contributing_apps_json"] or "[]")) | set(apps_list))
                        ]
                    except json.JSONDecodeError:
                        pass
                conn.execute(
                    """
                    INSERT INTO shared_projects(
                        project_key, display_name, codex_name, agy_name,
                        codex_project_id, agy_project_id, workspace_paths_json,
                        repo_fingerprint, contributing_apps_json, lamport_clock, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(project_key) DO UPDATE SET
                        display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE shared_projects.display_name END,
                        codex_name = CASE WHEN excluded.codex_name != '' THEN excluded.codex_name ELSE shared_projects.codex_name END,
                        agy_name = CASE WHEN excluded.agy_name != '' THEN excluded.agy_name ELSE shared_projects.agy_name END,
                        codex_project_id = CASE WHEN excluded.codex_project_id != '' THEN excluded.codex_project_id ELSE shared_projects.codex_project_id END,
                        agy_project_id = CASE WHEN excluded.agy_project_id != '' THEN excluded.agy_project_id ELSE shared_projects.agy_project_id END,
                        workspace_paths_json = excluded.workspace_paths_json,
                        repo_fingerprint = CASE WHEN excluded.repo_fingerprint != '' THEN excluded.repo_fingerprint ELSE shared_projects.repo_fingerprint END,
                        contributing_apps_json = excluded.contributing_apps_json,
                        lamport_clock = MAX(shared_projects.lamport_clock, excluded.lamport_clock),
                        updated_at_ms = MAX(shared_projects.updated_at_ms, excluded.updated_at_ms)
                    """,
                    (
                        pkey,
                        str(proj.get("display_name") or ""),
                        str(proj.get("codex_name") or ""),
                        str(proj.get("agy_name") or ""),
                        str(proj.get("codex_project_id") or ""),
                        str(proj.get("agy_project_id") or ""),
                        json.dumps(ws_list, ensure_ascii=False),
                        str(proj.get("repo_fingerprint") or ""),
                        json.dumps(apps_list, ensure_ascii=False),
                        int(proj.get("lamport_clock") or 0),
                        int(proj.get("updated_at_ms") or now_ms()),
                    ),
                )

            for s in snapshot.get("sessions") or []:
                sid = str(s.get("shared_id") or "")
                if not sid:
                    continue
                conn.execute(
                    """
                    INSERT INTO shared_sessions(
                        shared_id, title, workspace_path, repo_fingerprint, git_branch,
                        latest_seq, lamport_clock, archived, created_at_ms, updated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    ON CONFLICT(shared_id) DO UPDATE SET
                        title = CASE WHEN excluded.updated_at_ms > shared_sessions.updated_at_ms AND excluded.title != '' THEN excluded.title ELSE shared_sessions.title END,
                        repo_fingerprint = CASE WHEN shared_sessions.repo_fingerprint = '' THEN excluded.repo_fingerprint ELSE shared_sessions.repo_fingerprint END,
                        git_branch = CASE WHEN excluded.updated_at_ms > shared_sessions.updated_at_ms AND excluded.git_branch != '' THEN excluded.git_branch ELSE shared_sessions.git_branch END,
                        lamport_clock = MAX(shared_sessions.lamport_clock, excluded.lamport_clock),
                        updated_at_ms = MAX(shared_sessions.updated_at_ms, excluded.updated_at_ms)
                    """,
                    (
                        sid,
                        str(s.get("title") or ""),
                        str(s.get("workspace_path") or ""),
                        str(s.get("repo_fingerprint") or ""),
                        str(s.get("git_branch") or ""),
                        int(s.get("lamport_clock") or 0),
                        1 if s.get("archived") else 0,
                        int(s.get("created_at_ms") or now_ms()),
                        int(s.get("updated_at_ms") or now_ms()),
                    ),
                )
                sessions_merged += 1

            for b in snapshot.get("bindings") or []:
                sid = str(b.get("shared_id") or "")
                app_kind = str(b.get("app_kind") or "")
                native_id = str(b.get("native_id") or "")
                if not (sid and app_kind in VALID_APPS and native_id):
                    continue
                # Preserve existing local synced_seq so we never skip delivering new events locally!
                conn.execute(
                    """
                    INSERT INTO session_bindings(
                        shared_id, app_kind, native_id, device_id, device_name, originator, model,
                        synced_seq, harvested_cursor, sync_mode, bound_at_ms, last_active_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    ON CONFLICT(app_kind, native_id) DO UPDATE SET
                        device_id = CASE WHEN excluded.device_id != '' THEN excluded.device_id ELSE session_bindings.device_id END,
                        device_name = CASE WHEN excluded.device_name != '' THEN excluded.device_name ELSE session_bindings.device_name END,
                        originator = CASE WHEN excluded.originator != '' THEN excluded.originator ELSE session_bindings.originator END,
                        model = CASE WHEN excluded.model != '' THEN excluded.model ELSE session_bindings.model END,
                        last_active_at_ms = MAX(session_bindings.last_active_at_ms, excluded.last_active_at_ms)
                    """,
                    (
                        sid,
                        app_kind,
                        native_id,
                        str(b.get("device_id") or ""),
                        str(b.get("device_name") or ""),
                        str(b.get("originator") or ""),
                        str(b.get("model") or ""),
                        str(b.get("harvested_cursor") or ""),
                        str(b.get("sync_mode") or "auto_delta"),
                        int(b.get("bound_at_ms") or now_ms()),
                        int(b.get("last_active_at_ms") or now_ms()),
                    ),
                )
                bindings_merged += 1

            touched_sids = set()
            incoming_events = snapshot.get("events") or []
            existing_event_keys: Dict[str, set[str]] = {}
            for ev in incoming_events:
                sid = str(ev.get("shared_id") or "")
                dedup_key = str(ev.get("dedup_key") or "")
                if not (sid and dedup_key):
                    continue
                known = existing_event_keys.get(sid)
                if known is None:
                    known = {
                        str(r[0])
                        for r in conn.execute(
                            "SELECT dedup_key FROM shared_events WHERE shared_id = ?",
                            (sid,),
                        ).fetchall()
                    }
                    existing_event_keys[sid] = known
                if dedup_key in known:
                    continue
                changed = ev.get("changed_files")
                if isinstance(changed, list):
                    changed_json = json.dumps(changed, ensure_ascii=False)
                else:
                    changed_json = str(ev.get("changed_files_json") or "[]")
                ev_l = int(ev.get("lamport_ts") or 0)
                if ev_l <= 0:
                    ev_l = self._next_lamport(conn)
                else:
                    self._next_lamport(conn, observed=ev_l)
                clean_ev_md = strip_nul_and_surrogates(redact_secrets(str(ev.get("content_md") or "")))
                ev_role = str(ev.get("role") or "assistant")
                ev_chash = str(
                    ev.get("content_hash")
                    or (hash_user_text(clean_ev_md) if (ev_role == "user" and clean_ev_md) else "")
                )
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO shared_events(
                        event_id, shared_id, dedup_key, origin_app, origin_native_id, origin_client,
                        origin_device_id, origin_device_name, model, turn_id, role, content_md,
                        content_hash, changed_files_json, raw_ref, git_branch, git_sha, lamport_ts, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(ev.get("event_id") or uuid.uuid4()),
                        sid,
                        dedup_key,
                        str(ev.get("origin_app") or ""),
                        str(ev.get("origin_native_id") or ""),
                        str(ev.get("origin_client") or ""),
                        str(ev.get("origin_device_id") or ""),
                        str(ev.get("origin_device_name") or ""),
                        str(ev.get("model") or ""),
                        str(ev.get("turn_id") or ""),
                        ev_role,
                        clean_ev_md,
                        ev_chash,
                        changed_json,
                        str(ev.get("raw_ref") or ""),
                        str(ev.get("git_branch") or ""),
                        str(ev.get("git_sha") or ""),
                        ev_l,
                        int(ev.get("created_at_ms") or now_ms()),
                    ),
                )
                if cur.rowcount > 0:
                    events_inserted += 1
                    touched_sids.add(sid)
                    known.add(dedup_key)

            for sid in touched_sids:
                row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS mseq, COALESCE(MAX(lamport_ts), 0) AS ml FROM shared_events WHERE shared_id = ?",
                    (sid,),
                ).fetchone()
                conn.execute(
                    "UPDATE shared_sessions SET latest_seq = ?, lamport_clock = MAX(lamport_clock, ?), updated_at_ms = ? WHERE shared_id = ?",
                    (int(row["mseq"]), int(row["ml"]), now_ms(), sid),
                )

            if sync_leases:
                # Mirror authoritative Hub lease state into local cache for fast UI display
                remote_leases = {
                    str(l["shared_id"]): l
                    for l in (snapshot.get("leases") or [])
                    if l.get("shared_id")
                }
                existing_sids = {
                    r["shared_id"]
                    for r in conn.execute("SELECT shared_id FROM shared_sessions").fetchall()
                }
                conn.execute("DELETE FROM session_leases")
                for sid, l in remote_leases.items():
                    if sid not in existing_sids:
                        continue
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO session_leases(
                            shared_id, holder_app, holder_native_id, holder_client,
                            holder_device_id, holder_device_name, holder_pid,
                            lease_token, acquired_at_ms, heartbeat_at_ms, ttl_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid,
                            str(l["holder_app"]),
                            str(l["holder_native_id"]),
                            str(l.get("holder_client") or ""),
                            str(l.get("holder_device_id") or ""),
                            str(l.get("holder_device_name") or ""),
                            int(l.get("holder_pid") or 0),
                            str(l.get("lease_token") or ""),
                            int(l.get("acquired_at_ms") or now_ms()),
                            int(l.get("heartbeat_at_ms") or now_ms()),
                            int(l.get("ttl_ms") or self.config.lease_ttl_ms),
                        ),
                    )

        return {
            "sessions_merged": sessions_merged,
            "bindings_merged": bindings_merged,
            "events_inserted": events_inserted,
            "devices_merged": devices_merged,
        }

    # ------------------------------------------------------------------
    # Message Queue
    # ------------------------------------------------------------------

    def enqueue_message(
        self,
        shared_id: str,
        target_app: str,
        message_text: str,
        sender_app: str = "user",
        sender_native_id: str = "",
        target_device_id: str = "",
    ) -> Dict[str, Any]:
        ts = now_ms()
        clean = strip_nul_and_surrogates(message_text)
        with self._tx(immediate=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO message_queue(
                    shared_id, target_app, target_device_id, sender_app, sender_native_id,
                    sender_device_name, message_text, status, error_text, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?)
                """,
                (
                    shared_id,
                    target_app,
                    target_device_id,
                    sender_app,
                    sender_native_id,
                    self.device["device_name"],
                    clean,
                    ts,
                    ts,
                ),
            )
            qid = int(cur.lastrowid)
            self._append_journal(
                conn,
                shared_id,
                "message_queued",
                actor_app=sender_app,
                actor_native_id=sender_native_id,
                details={"queue_id": qid, "target_app": target_app, "target_device_id": target_device_id},
            )
            row = conn.execute("SELECT * FROM message_queue WHERE id = ?", (qid,)).fetchone()
        return dict(row)

    def list_queue(self, shared_id: str, status: Optional[str] = "pending") -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM message_queue WHERE shared_id = ? AND status = ? ORDER BY id ASC",
                    (shared_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM message_queue WHERE shared_id = ? ORDER BY id ASC",
                    (shared_id,),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def update_queue_status(self, queue_id: int, status: str, error_text: str = "") -> None:
        ts = now_ms()
        with self._tx(immediate=True) as conn:
            conn.execute(
                "UPDATE message_queue SET status = ?, error_text = ?, updated_at_ms = ? WHERE id = ?",
                (status, error_text, ts, int(queue_id)),
            )

    def get_queued_message(self, queue_id: int) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM message_queue WHERE id = ?", (int(queue_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def cancel_queued_message(self, queue_id: int) -> Optional[Dict[str, Any]]:
        ts = now_ms()
        with self._tx(immediate=True) as conn:
            row = conn.execute("SELECT * FROM message_queue WHERE id = ?", (int(queue_id),)).fetchone()
            if not row:
                return None
            if str(row["status"]) == "pending":
                conn.execute(
                    "UPDATE message_queue SET status = 'cancelled', updated_at_ms = ? WHERE id = ?",
                    (ts, int(queue_id)),
                )
                self._append_journal(
                    conn,
                    str(row["shared_id"]),
                    "message_queue_cancelled",
                    details={"queue_id": int(queue_id)},
                )
            updated = conn.execute("SELECT * FROM message_queue WHERE id = ?", (int(queue_id),)).fetchone()
            return dict(updated) if updated else None

    def list_pending_queue_session_ids(self, limit: int = 50) -> List[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT shared_id FROM message_queue WHERE status = 'pending' ORDER BY id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [str(r[0]) for r in rows if r[0]]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Journal / Audit
    # ------------------------------------------------------------------

    def list_journal(self, shared_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM sync_journal WHERE shared_id = ? ORDER BY id DESC LIMIT ?",
                (shared_id, int(limit)),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                try:
                    item["details"] = json.loads(item.pop("details_json", "{}"))
                except json.JSONDecodeError:
                    item["details"] = {}
                out.append(item)
            return out
        finally:
            conn.close()

    def _append_journal(
        self,
        conn: sqlite3.Connection,
        shared_id: str,
        action: str,
        actor_app: str = "",
        actor_native_id: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        cur = conn.execute(
            """
            INSERT INTO sync_journal(shared_id, action, actor_app, actor_native_id, details_json, created_at_ms)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                shared_id,
                action,
                actor_app,
                actor_native_id,
                json.dumps(details or {}, ensure_ascii=False),
                now_ms(),
            ),
        )
        # Amortized auto-pruning keeps sync_journal bounded (~2,000 rows) with near-zero overhead
        jid = int(cur.lastrowid or 0)
        if jid > 2200 and (jid % 100) == 0:
            conn.execute("DELETE FROM sync_journal WHERE id <= ?", (jid - 2000,))

    def compact_database(self, max_journal_rows: int = 1500) -> Dict[str, Any]:
        """Trim stale journal/ephemeral keys, realign inflated sqlite_sequence, checkpoint WAL, and VACUUM."""
        bytes_before = self.db_path.stat().st_size if self.db_path.exists() else 0
        cutoff_ms = now_ms() - 3600_000
        my_did = self.device["device_id"]
        evicted_bodies = 0
        with self._tx(immediate=True) as conn:
            # Evict duplicate local conversation text that already exists in local Codex/AGY native DBs!
            if self.config.pointer_only_events:
                dup_rows = conn.execute(
                    """
                    SELECT seq, origin_app, origin_native_id, origin_device_id,
                           role, raw_ref, content_md, content_hash
                      FROM shared_events
                     WHERE (content_md != '' OR changed_files_json != '[]')
                       AND raw_ref != ''
                    """
                ).fetchall()
                source_ok_cache: Dict[Tuple[str, str, str], bool] = {}
                updates: List[Tuple[str, int]] = []
                for dr in dup_rows:
                    odid = str(dr["origin_device_id"] or "")
                    if odid and odid != my_did:
                        continue
                    oapp = str(dr["origin_app"] or "")
                    onid = str(dr["origin_native_id"] or "")
                    rref = str(dr["raw_ref"] or "")
                    prefix = rref.split(":", 1)[0]
                    ckey = (oapp, onid, prefix)
                    if ckey not in source_ok_cache:
                        source_ok_cache[ckey] = self.has_local_native_source(oapp, onid, rref)
                    if not source_ok_cache[ckey]:
                        continue
                    ch = str(dr["content_hash"] or "")
                    if not ch and str(dr["role"] or "") == "user" and dr["content_md"]:
                        ch = hash_user_text(str(dr["content_md"]))
                    updates.append((ch, int(dr["seq"])))
                if updates:
                    conn.executemany(
                        "UPDATE shared_events SET content_md = '', changed_files_json = '[]', content_hash = ? WHERE seq = ?",
                        updates,
                    )
                    evicted_bodies = len(updates)

            row_max_j = conn.execute("SELECT COALESCE(MAX(id), 0) FROM sync_journal").fetchone()
            max_j = int(row_max_j[0]) if row_max_j else 0
            trimmed_journal = 0
            if max_j > max_journal_rows > 0:
                cur_j = conn.execute("DELETE FROM sync_journal WHERE id <= ?", (max_j - int(max_journal_rows),))
                trimmed_journal = max(0, int(cur_j.rowcount or 0))

            # Clean expired ephemeral pending_agy_push* and orphan unbound session metadata from schema_meta
            bound_nids = {
                str(r[0])
                for r in conn.execute("SELECT native_id FROM session_bindings").fetchall()
                if r[0]
            }
            expired_keys: List[str] = []
            for r in conn.execute(
                """
                SELECT key, value FROM schema_meta
                 WHERE key LIKE 'pending_agy_push%'
                    OR key LIKE 'title_badge:%'
                    OR key LIKE 'codex_section:%'
                    OR key LIKE 'agy_group:%'
                    OR key LIKE 'agy_mirrored_hashes:%'
                """
            ).fetchall():
                k = str(r["key"])
                if k.startswith("pending_agy_push"):
                    try:
                        payload = json.loads(str(r["value"] or "{}"))
                        if int(payload.get("created_at_ms") or 0) < cutoff_ms:
                            expired_keys.append(k)
                    except json.JSONDecodeError:
                        expired_keys.append(k)
                else:
                    nid_tail = k.rsplit(":", 1)[-1]
                    if nid_tail and nid_tail not in bound_nids:
                        expired_keys.append(k)
            for k in expired_keys:
                conn.execute("DELETE FROM schema_meta WHERE key = ?", (k,))

            # Realign sqlite_sequence for shared_events if earlier INSERT OR IGNORE churn inflated it
            max_seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM shared_events").fetchone()
            max_seq = int(max_seq_row[0]) if max_seq_row else 0
            seq_before = max_seq
            has_seq_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
            ).fetchone()
            if has_seq_tbl:
                cur_seq_row = conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = 'shared_events'"
                ).fetchone()
                if cur_seq_row is not None:
                    seq_before = int(cur_seq_row[0] or 0)
                    if seq_before > max_seq:
                        conn.execute(
                            "UPDATE sqlite_sequence SET seq = ? WHERE name = 'shared_events'",
                            (max_seq,),
                        )
            j_cnt = int(conn.execute("SELECT COUNT(*) FROM sync_journal").fetchone()[0])

        conn = self._connect()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("VACUUM;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            conn.close()
        bytes_after = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "ok": True,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "saved_bytes": max(0, bytes_before - bytes_after),
            "evicted_duplicate_event_bodies": evicted_bodies,
            "sqlite_seq_before": seq_before,
            "sqlite_seq_after": max_seq,
            "trimmed_journal": trimmed_journal,
            "journal_rows": j_cnt,
            "expired_push_tokens_removed": len(expired_keys),
        }

    def passive_maintenance(self) -> Dict[str, Any]:
        """Lightweight, non-blocking 24/7 background maintenance (no VACUUM table lock)."""
        cutoff_ms = now_ms() - 3600_000
        removed_tokens = 0
        with self._tx(immediate=True) as conn:
            expired: List[str] = []
            for r in conn.execute(
                "SELECT key, value FROM schema_meta WHERE key LIKE 'pending_agy_push%'"
            ).fetchall():
                try:
                    pl = json.loads(str(r["value"] or "{}"))
                    if int(pl.get("created_at_ms") or 0) < cutoff_ms:
                        expired.append(str(r["key"]))
                except json.JSONDecodeError:
                    expired.append(str(r["key"]))
            for k in expired:
                conn.execute("DELETE FROM schema_meta WHERE key = ?", (k,))
            removed_tokens = len(expired)

        conn = self._connect()
        try:
            ck = conn.execute("PRAGMA wal_checkpoint(PASSIVE);").fetchone()
            wal_frames = int(ck[1]) if ck and len(ck) > 1 and ck[1] is not None else 0
        except sqlite3.Error:
            wal_frames = 0
        finally:
            conn.close()
        return {"ok": True, "expired_push_tokens_removed": removed_tokens, "wal_frames": wal_frames}

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["changed_files"] = json.loads(d.pop("changed_files_json", "[]"))
        except json.JSONDecodeError:
            d["changed_files"] = []
        return d

    @staticmethod
    def _row_to_session(
        row: sqlite3.Row,
        bindings: List[sqlite3.Row],
        lease: Optional[sqlite3.Row],
        event_apps: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        d = dict(row)
        d["archived"] = bool(d.get("archived"))
        d["bindings"] = [dict(b) for b in bindings]
        d["lease"] = dict(lease) if lease else None
        found = {a for a in (event_apps or []) if a}
        if not found:
            found = {str(b["app_kind"]) for b in d["bindings"] if b.get("app_kind")}
        contributing = order_contributing_apps(found)
        d["contributing_apps"] = contributing
        d["origin_badge"] = origin_icon_for_apps(contributing)
        d["badged_title"] = format_badged_session_title(str(d.get("title") or ""), contributing)
        return d
