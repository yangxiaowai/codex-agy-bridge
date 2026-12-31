"""Multi-device SSH-style single-writer lease lock manager with Hub delegation & anti-orphan TTL recovery."""

from __future__ import annotations

import errno
import fcntl
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, Optional, Tuple

from . import APP_ANTIGRAVITY, APP_CODEX
from .config import BridgeConfig
from .security import short_id
from .store import BridgeStore, now_ms

if TYPE_CHECKING:
    from .remote_sync import RemoteSyncCoordinator


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


@dataclass
class LockResult:
    acquired: bool
    shared_id: str
    lease: Optional[Dict[str, Any]] = None
    conflict_holder: Optional[Dict[str, Any]] = None
    reason: str = ""
    reclaimed_stale: bool = False
    via_hub: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "acquired": self.acquired,
            "shared_id": self.shared_id,
            "lease": self.lease,
            "conflict_holder": self.conflict_holder,
            "reason": self.reason,
            "reclaimed_stale": self.reclaimed_stale,
            "via_hub": self.via_hub,
        }


class LeaseLockManager:
    """Manages exclusive single-writer session leases locally and across Hub-Spoke machines."""

    def __init__(
        self,
        config: BridgeConfig,
        store: BridgeStore,
        native_active_probe: Optional[Callable[[str, str], Optional[bool]]] = None,
        probe_grace_ms: int = 15000,
        remote: Optional["RemoteSyncCoordinator"] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.native_active_probe = native_active_probe
        self.probe_grace_ms = int(probe_grace_ms)
        self.remote = remote
        self.device = store.device
        self.config.ensure_dirs()

    @contextmanager
    def _file_mutex(self, shared_id: str) -> Iterator[None]:
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in shared_id)
        lock_file = self.config.locks_dir / f"{safe_name}.lock"
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _is_lease_stale(self, lease: Dict[str, Any], current_ms: int) -> Tuple[bool, str]:
        hb = int(lease.get("heartbeat_at_ms") or lease.get("acquired_at_ms") or 0)
        ttl = int(lease.get("ttl_ms") or self.config.lease_ttl_ms)
        if current_ms - hb > ttl:
            return True, f"TTL expired ({(current_ms - hb) // 1000}s > {ttl // 1000}s)"

        holder_did = str(lease.get("holder_device_id") or "")
        is_local_holder = (not holder_did) or (holder_did == self.device["device_id"])

        # Only run local OS/native probes if the lease belongs to THIS machine!
        if is_local_holder:
            holder_app = str(lease.get("holder_app") or "")
            holder_nid = str(lease.get("holder_native_id") or "")
            if self.native_active_probe is not None and (current_ms - hb) >= self.probe_grace_ms:
                try:
                    still_active = self.native_active_probe(holder_app, holder_nid)
                    if still_active is False:
                        return True, f"native {holder_app} session #{short_id(holder_nid)} is idle"
                except Exception:
                    pass

            pid = int(lease.get("holder_pid") or 0)
            if pid > 0 and not is_pid_alive(pid):
                return True, f"holder process PID {pid} exited"

        return False, ""

    def _format_conflict_reason(self, shared_id: str, existing: Dict[str, Any], ts: int) -> str:
        age_sec = max(0, (ts - int(existing.get("acquired_at_ms") or ts)) // 1000)
        holder_app = str(existing.get("holder_app") or "")
        holder_label = (
            "Codex"
            if holder_app == APP_CODEX
            else ("Antigravity" if holder_app == APP_ANTIGRAVITY else holder_app)
        )
        dev_name = str(existing.get("holder_device_name") or "").strip()
        dev_part = f" on {dev_name}" if dev_name else ""
        return (
            f"Shared session #{short_id(shared_id)} is currently locked by "
            f"{holder_label}{dev_part} (#{short_id(str(existing.get('holder_native_id') or ''))}, active {age_sec}s). "
            "Wait for the peer turn to finish, queue a message, or force-steal the lock."
        )

    def _mirror_lease_locally(self, shared_id: str, lease: Optional[Dict[str, Any]]) -> None:
        with self._file_mutex(shared_id):
            with self.store._tx(immediate=True) as conn:
                conn.execute("DELETE FROM session_leases WHERE shared_id = ?", (shared_id,))
                if lease:
                    exists = conn.execute(
                        "SELECT shared_id FROM shared_sessions WHERE shared_id = ?", (shared_id,)
                    ).fetchone()
                    if exists:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO session_leases(
                                shared_id, holder_app, holder_native_id, holder_client,
                                holder_device_id, holder_device_name, holder_pid,
                                lease_token, acquired_at_ms, heartbeat_at_ms, ttl_ms
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                shared_id,
                                str(lease["holder_app"]),
                                str(lease["holder_native_id"]),
                                str(lease.get("holder_client") or ""),
                                str(lease.get("holder_device_id") or ""),
                                str(lease.get("holder_device_name") or ""),
                                int(lease.get("holder_pid") or 0),
                                str(lease.get("lease_token") or ""),
                                int(lease.get("acquired_at_ms") or now_ms()),
                                int(lease.get("heartbeat_at_ms") or now_ms()),
                                int(lease.get("ttl_ms") or self.config.lease_ttl_ms),
                            ),
                        )

    def inspect_lock(self, shared_id: str, local_only: bool = False) -> Dict[str, Any]:
        if not local_only and self.remote is not None:
            hub = self.remote.hub_client()
            if hub is not None:
                rem = hub.inspect_lock(shared_id)
                if rem and rem.get("ok"):
                    self._mirror_lease_locally(shared_id, rem.get("lease") if rem.get("locked") else None)
                    return {**rem, "via_hub": True}

        with self._file_mutex(shared_id):
            conn = self.store._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM session_leases WHERE shared_id = ?", (shared_id,)
                ).fetchone()
                if not row:
                    return {"locked": False, "shared_id": shared_id, "lease": None}
                lease = dict(row)
                ts = now_ms()
                stale, stale_reason = self._is_lease_stale(lease, ts)
                return {
                    "locked": not stale,
                    "stale": stale,
                    "stale_reason": stale_reason,
                    "shared_id": shared_id,
                    "lease": lease,
                    "age_ms": max(0, ts - int(lease["acquired_at_ms"])),
                }
            finally:
                conn.close()

    def acquire(
        self,
        shared_id: str,
        holder_app: str,
        holder_native_id: str,
        holder_client: str = "",
        holder_pid: int = 0,
        holder_device_id: Optional[str] = None,
        holder_device_name: Optional[str] = None,
        ttl_ms: Optional[int] = None,
        force_steal: bool = False,
        local_only: bool = False,
    ) -> LockResult:
        eff_did = holder_device_id or self.device["device_id"]
        eff_dname = holder_device_name or self.device["device_name"]
        effective_ttl = int(ttl_ms or self.config.lease_ttl_ms)

        # In Spoke mode, delegate lock acquisition to authoritative Hub first!
        if not local_only and self.remote is not None:
            hub = self.remote.hub_client()
            if hub is not None:
                rem = hub.acquire_lock(
                    {
                        "shared_id": shared_id,
                        "holder_app": holder_app,
                        "holder_native_id": holder_native_id,
                        "holder_client": holder_client,
                        "holder_pid": 0,  # remote PID is not meaningful on Hub host
                        "holder_device_id": eff_did,
                        "holder_device_name": eff_dname,
                        "ttl_ms": effective_ttl,
                        "force_steal": force_steal,
                    }
                )
                if rem is not None:
                    acquired = bool(rem.get("acquired"))
                    lease = rem.get("lease") if acquired else rem.get("conflict_holder")
                    self._mirror_lease_locally(shared_id, lease)
                    return LockResult(
                        acquired=acquired,
                        shared_id=shared_id,
                        lease=rem.get("lease"),
                        conflict_holder=rem.get("conflict_holder"),
                        reason=str(rem.get("reason") or ""),
                        reclaimed_stale=bool(rem.get("reclaimed_stale")),
                        via_hub=True,
                    )
                # Hub unreachable: respect offline_lock_policy
                if self.config.load_remote_config().offline_lock_policy == "fail_closed":
                    return LockResult(
                        acquired=False,
                        shared_id=shared_id,
                        reason=f"Bridge Hub ({self.config.load_remote_config().hub_url}) is unreachable and offline_lock_policy=fail_closed.",
                    )

        ts = now_ms()
        reclaimed = False

        with self._file_mutex(shared_id):
            with self.store._tx(immediate=True) as conn:
                existing_row = conn.execute(
                    "SELECT * FROM session_leases WHERE shared_id = ?", (shared_id,)
                ).fetchone()

                if existing_row is not None:
                    existing = dict(existing_row)
                    same_holder = (
                        existing["holder_app"] == holder_app
                        and existing["holder_native_id"] == holder_native_id
                        and (not existing.get("holder_device_id") or existing.get("holder_device_id") == eff_did)
                    )
                    if same_holder:
                        conn.execute(
                            """
                            UPDATE session_leases
                               SET heartbeat_at_ms = ?, ttl_ms = ?,
                                   holder_pid = CASE WHEN ? > 0 THEN ? ELSE holder_pid END,
                                   holder_client = CASE WHEN ? != '' THEN ? ELSE holder_client END,
                                   holder_device_id = ?, holder_device_name = ?
                             WHERE shared_id = ?
                            """,
                            (
                                ts,
                                effective_ttl,
                                holder_pid,
                                holder_pid,
                                holder_client,
                                holder_client,
                                eff_did,
                                eff_dname,
                                shared_id,
                            ),
                        )
                        updated = dict(
                            conn.execute(
                                "SELECT * FROM session_leases WHERE shared_id = ?", (shared_id,)
                            ).fetchone()
                        )
                        return LockResult(
                            acquired=True,
                            shared_id=shared_id,
                            lease=updated,
                            reason="refreshed existing lease",
                        )

                    stale, stale_reason = self._is_lease_stale(existing, ts)
                    if not stale and not force_steal:
                        return LockResult(
                            acquired=False,
                            shared_id=shared_id,
                            conflict_holder=existing,
                            reason=self._format_conflict_reason(shared_id, existing, ts),
                        )

                    reclaimed = stale
                    action = "lease_stolen" if force_steal and not stale else "lease_reclaimed_stale"
                    self.store._append_journal(
                        conn,
                        shared_id,
                        action,
                        actor_app=holder_app,
                        actor_native_id=holder_native_id,
                        details={
                            "previous_holder": existing["holder_app"],
                            "previous_device": existing.get("holder_device_name", ""),
                            "previous_native_id": existing["holder_native_id"],
                            "reason": "force_steal" if force_steal else stale_reason,
                        },
                    )
                    conn.execute("DELETE FROM session_leases WHERE shared_id = ?", (shared_id,))

                token = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO session_leases(
                        shared_id, holder_app, holder_native_id, holder_client,
                        holder_device_id, holder_device_name, holder_pid,
                        lease_token, acquired_at_ms, heartbeat_at_ms, ttl_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        shared_id,
                        holder_app,
                        holder_native_id,
                        holder_client,
                        eff_did,
                        eff_dname,
                        int(holder_pid),
                        token,
                        ts,
                        ts,
                        effective_ttl,
                    ),
                )
                self.store._append_journal(
                    conn,
                    shared_id,
                    "lease_acquired",
                    actor_app=holder_app,
                    actor_native_id=holder_native_id,
                    details={"device": eff_dname, "ttl_ms": effective_ttl, "reclaimed_stale": reclaimed},
                )
                lease = dict(
                    conn.execute(
                        "SELECT * FROM session_leases WHERE shared_id = ?", (shared_id,)
                    ).fetchone()
                )
                return LockResult(
                    acquired=True,
                    shared_id=shared_id,
                    lease=lease,
                    reason="acquired",
                    reclaimed_stale=reclaimed,
                )

    def heartbeat(
        self,
        shared_id: str,
        holder_app: str,
        holder_native_id: str,
        holder_device_id: Optional[str] = None,
        local_only: bool = False,
    ) -> bool:
        eff_did = holder_device_id or self.device["device_id"]
        if not local_only and self.remote is not None:
            hub = self.remote.hub_client()
            if hub is not None:
                hub.heartbeat_lock(
                    {
                        "shared_id": shared_id,
                        "holder_app": holder_app,
                        "holder_native_id": holder_native_id,
                        "holder_device_id": eff_did,
                    }
                )
        ts = now_ms()
        with self._file_mutex(shared_id):
            with self.store._tx(immediate=True) as conn:
                cur = conn.execute(
                    """
                    UPDATE session_leases
                       SET heartbeat_at_ms = ?
                     WHERE shared_id = ? AND holder_app = ? AND holder_native_id = ?
                    """,
                    (ts, shared_id, holder_app, holder_native_id),
                )
                return cur.rowcount > 0

    def release(
        self,
        shared_id: str,
        holder_app: Optional[str] = None,
        holder_native_id: Optional[str] = None,
        holder_device_id: Optional[str] = None,
        force: bool = False,
        local_only: bool = False,
    ) -> bool:
        hub_released = False
        if not local_only and self.remote is not None:
            hub = self.remote.hub_client()
            if hub is not None:
                rem = hub.release_lock(
                    {
                        "shared_id": shared_id,
                        "holder_app": holder_app,
                        "holder_native_id": holder_native_id,
                        "holder_device_id": holder_device_id or self.device["device_id"],
                        "force": force,
                    }
                )
                if rem and rem.get("ok"):
                    hub_released = bool(rem.get("released"))

        with self._file_mutex(shared_id):
            with self.store._tx(immediate=True) as conn:
                row = conn.execute(
                    "SELECT * FROM session_leases WHERE shared_id = ?", (shared_id,)
                ).fetchone()
                if not row:
                    return hub_released
                if not force:
                    if holder_app and row["holder_app"] != holder_app:
                        return hub_released
                    if holder_native_id and row["holder_native_id"] != holder_native_id:
                        return hub_released
                conn.execute("DELETE FROM session_leases WHERE shared_id = ?", (shared_id,))
                self.store._append_journal(
                    conn,
                    shared_id,
                    "lease_released_forced" if force else "lease_released",
                    actor_app=holder_app or row["holder_app"],
                    actor_native_id=holder_native_id or row["holder_native_id"],
                )
                return True

    def cleanup_stale_lock_files(self) -> int:
        """Remove unused 0-byte .lock files for deleted/non-existent sessions (never unlinks active locks)."""
        if not self.config.locks_dir.is_dir():
            return 0
        conn = self.store._connect()
        try:
            active_names = {
                "".join(c if c.isalnum() or c in "-_" else "_" for c in str(r[0]))
                for r in conn.execute("SELECT shared_id FROM shared_sessions WHERE archived = 0").fetchall()
            }
        finally:
            conn.close()

        removed = 0
        for lock_file in self.config.locks_dir.glob("*.lock"):
            stem = lock_file.stem
            if stem in active_names:
                continue
            fd = -1
            try:
                fd = os.open(str(lock_file), os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        lock_file.unlink()
                        removed += 1
                    finally:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    # Actively held by another process (e.g. codex-rollout-<id>.lock mid-write); keep!
                    pass
            except OSError:
                pass
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        return removed
