"""Cross-device synchronization transports: Hub-Spoke (LAN/Tailscale/SSH) + Folder (iCloud/Syncthing).

Two complementary transports sharing the same Lamport-ordered idempotent snapshot model:
1. Hub-Spoke Mode (HTTP over Tailscale / LAN / SSH tunnel):
   - Authoritative global exclusive write locks hosted on the Hub (e.g. always-on Mac mini)
   - Instant push/pull delta replication with Bearer token authentication
2. Folder Sync Mode (iCloud Drive / Syncthing / Dropbox / shared folder):
   - Append-only per-device JSONL (`devices/<device_id>.events.jsonl`) so no two machines
     ever write the same file and SQLite WAL is never synced directly over cloud drives
   - Atomic `devices/<device_id>.meta.json` and advisory `locks/<shared_id>.lease.json`
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import BridgeConfig, RemoteSyncConfig
from .store import BridgeStore, now_ms


class HubSyncClient:
    """HTTP client connecting a Spoke device (e.g. MBP) to a Bridge Hub (e.g. Mac mini)."""

    def __init__(self, config: BridgeConfig, store: BridgeStore, remote: RemoteSyncConfig) -> None:
        self.config = config
        self.store = store
        self.remote = remote
        self.device = store.device

    @property
    def enabled(self) -> bool:
        return self.remote.mode == "spoke" and bool(self.remote.hub_url)

    def _call(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout: float = 4.0,
    ) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        url = f"{self.remote.hub_url.rstrip('/')}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.remote.sync_token:
            headers["Authorization"] = f"Bearer {self.remote.sync_token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return None

    def register_self(self, endpoint_url: str = "") -> Optional[Dict[str, Any]]:
        return self._call(
            "POST",
            "/api/sync/register",
            body={
                "device_id": self.device["device_id"],
                "device_name": self.device["device_name"],
                "role": "spoke",
                "endpoint_url": endpoint_url,
                "platform": self.device.get("platform", ""),
            },
            timeout=3.0,
        )

    def sync_once(self) -> Dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "skipped": True, "reason": "spoke mode not configured"}

        reg = self.register_self()
        if reg is None:
            return {"ok": False, "reachable": False, "error": f"Hub unreachable at {self.remote.hub_url}"}

        # 1. Push local changes above watermark
        pushed_l = int(self.store.get_meta("hub_pushed_lamport", "0") or "0")
        snap = self.store.export_sync_snapshot(since_lamport=pushed_l)
        push_res = self._call("POST", "/api/sync/push", body=snap, timeout=8.0)
        if not push_res or not push_res.get("ok"):
            return {"ok": False, "reachable": False, "error": "Push to Hub failed"}
        new_push_l = int(snap.get("lamport_clock") or pushed_l)
        if new_push_l > pushed_l:
            self.store.set_meta("hub_pushed_lamport", str(new_push_l))

        # 2. Pull remote changes above watermark (always sync authoritative Hub leases!)
        pulled_l = int(self.store.get_meta("hub_pulled_lamport", "0") or "0")
        pull_res = self._call("GET", f"/api/sync/pull?since_lamport={pulled_l}", timeout=8.0)
        if not pull_res or not pull_res.get("ok"):
            return {"ok": False, "reachable": True, "error": "Pull from Hub failed"}

        remote_snap = pull_res.get("snapshot") or {}
        merge_stats = self.store.merge_sync_snapshot(remote_snap, sync_leases=True)
        remote_l = int(remote_snap.get("lamport_clock") or pulled_l)
        if remote_l > pulled_l:
            self.store.set_meta("hub_pulled_lamport", str(remote_l))

        return {
            "ok": True,
            "reachable": True,
            "pushed_events": len(snap.get("events") or []),
            "pulled": merge_stats,
            "hub_lamport": remote_l,
        }

    # Distributed lock delegation to authoritative Hub
    def acquire_lock(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return self._call("POST", "/api/sync/lock/acquire", body=payload, timeout=3.0)

    def heartbeat_lock(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return self._call("POST", "/api/sync/lock/heartbeat", body=payload, timeout=2.0)

    def release_lock(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return self._call("POST", "/api/sync/lock/release", body=payload, timeout=3.0)

    def inspect_lock(self, shared_id: str) -> Optional[Dict[str, Any]]:
        qs = urllib.parse.urlencode({"shared_id": shared_id})
        return self._call("GET", f"/api/sync/lock/inspect?{qs}", timeout=2.5)


class FolderSyncTransport:
    """Append-only per-device JSONL folder sync (safe for iCloud Drive / Syncthing / Dropbox)."""

    def __init__(self, config: BridgeConfig, store: BridgeStore, sync_dir: str) -> None:
        self.config = config
        self.store = store
        self.sync_dir = Path(os.path.expanduser(sync_dir)).resolve() if sync_dir else None
        self.device = store.device

    @property
    def enabled(self) -> bool:
        return self.sync_dir is not None

    @staticmethod
    def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def sync_once(self) -> Dict[str, Any]:
        if not self.sync_dir:
            return {"ok": False, "skipped": True, "reason": "sync_dir not configured"}

        devices_dir = self.sync_dir / "devices"
        locks_dir = self.sync_dir / "locks"
        devices_dir.mkdir(parents=True, exist_ok=True)
        locks_dir.mkdir(parents=True, exist_ok=True)

        my_id = self.device["device_id"]
        exported_events = 0

        # 1. Append new locally-authored events to our own per-device JSONL (single-writer!)
        last_seq = int(self.store.get_meta("folder_exported_seq", "0") or "0")
        conn = self.store._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM shared_events WHERE seq > ? AND origin_device_id = ? ORDER BY seq ASC",
                (last_seq, my_id),
            ).fetchall()
            local_events = [self.store._row_to_event(r) for r in rows]
        finally:
            conn.close()
        local_events = self.store.hydrate_events(local_events)

        my_events_file = devices_dir / f"{my_id}.events.jsonl"
        if local_events:
            with open(my_events_file, "a", encoding="utf-8") as fh:
                for ev in local_events:
                    fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
                    exported_events += 1
            self.store.set_meta("folder_exported_seq", str(local_events[-1]["seq"]))

        # 2. Publish our device metadata, sessions, and bindings
        snap = self.store.export_sync_snapshot(since_lamport=0)
        my_meta = {
            "schema_version": 2,
            "device": {
                **self.device,
                "role": self.config.load_remote_config().mode,
                "last_seen_ms": now_ms(),
            },
            "lamport_clock": snap["lamport_clock"],
            "sessions": snap["sessions"],
            "bindings": snap["bindings"],
            "updated_at_ms": now_ms(),
        }
        self._atomic_write_json(devices_dir / f"{my_id}.meta.json", my_meta)

        # 3. Publish advisory leases held by this device & remove released ones
        my_leases = {
            l["shared_id"]: l
            for l in snap["leases"]
            if l.get("holder_device_id") == my_id
        }
        for sid, lease in my_leases.items():
            self._atomic_write_json(locks_dir / f"{sid}.lease.json", lease)
        for lf in locks_dir.glob("*.lease.json"):
            try:
                ld = json.loads(lf.read_text(encoding="utf-8"))
                if ld.get("holder_device_id") == my_id and ld.get("shared_id") not in my_leases:
                    lf.unlink()
            except Exception:
                pass

        # 4. Ingest all OTHER devices' metadata and incremental JSONL events
        imported_events = 0
        imported_sessions = 0
        peer_devices_seen = 0

        for meta_file in sorted(devices_dir.glob("*.meta.json")):
            if meta_file.name == f"{my_id}.meta.json":
                continue
            try:
                peer_meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            dev_info = peer_meta.get("device") or {}
            peer_devices_seen += 1
            stats = self.store.merge_sync_snapshot(
                {
                    "lamport_clock": peer_meta.get("lamport_clock", 0),
                    "devices": [dev_info] if dev_info.get("device_id") else [],
                    "sessions": peer_meta.get("sessions") or [],
                    "bindings": peer_meta.get("bindings") or [],
                    "events": [],
                },
                sync_leases=False,
            )
            imported_sessions += stats["sessions_merged"]

        for ev_file in sorted(devices_dir.glob("*.events.jsonl")):
            if ev_file.name == f"{my_id}.events.jsonl":
                continue
            offset_key = f"folder_offset:{ev_file.name}"
            prev_offset = int(self.store.get_meta(offset_key, "0") or "0")
            try:
                size = ev_file.stat().st_size
                if size < prev_offset:
                    prev_offset = 0
                if size == prev_offset:
                    continue
                new_events: List[Dict[str, Any]] = []
                with open(ev_file, "rb") as fh:
                    fh.seek(prev_offset)
                    chunk = fh.read()
                    new_offset = fh.tell()
                for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        new_events.append(json.loads(raw_line))
                    except json.JSONDecodeError:
                        continue
                if new_events:
                    stats = self.store.merge_sync_snapshot({"events": new_events}, sync_leases=False)
                    imported_events += stats["events_inserted"]
                self.store.set_meta(offset_key, str(new_offset))
            except OSError:
                continue

        # 5. Ingest active remote advisory leases from other devices
        ts = now_ms()
        remote_advisory: List[Dict[str, Any]] = []
        for lf in locks_dir.glob("*.lease.json"):
            try:
                ld = json.loads(lf.read_text(encoding="utf-8"))
                hb = int(ld.get("heartbeat_at_ms") or ld.get("acquired_at_ms") or 0)
                ttl = int(ld.get("ttl_ms") or self.config.lease_ttl_ms)
                if ts - hb <= ttl:
                    remote_advisory.append(ld)
            except Exception:
                continue
        if remote_advisory:
            # Merge non-local active advisory leases into local cache without wiping local ones
            with self.store._tx(immediate=True) as conn:
                for l in remote_advisory:
                    if l.get("holder_device_id") == my_id:
                        continue
                    sid = str(l.get("shared_id") or "")
                    if not sid:
                        continue
                    exists = conn.execute(
                        "SELECT shared_id FROM shared_sessions WHERE shared_id = ?", (sid,)
                    ).fetchone()
                    if not exists:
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
                            int(l.get("acquired_at_ms") or ts),
                            int(l.get("heartbeat_at_ms") or ts),
                            int(l.get("ttl_ms") or self.config.lease_ttl_ms),
                        ),
                    )

        return {
            "ok": True,
            "sync_dir": str(self.sync_dir),
            "exported_events": exported_events,
            "imported_events": imported_events,
            "imported_sessions": imported_sessions,
            "peer_devices_seen": peer_devices_seen,
        }


class RemoteSyncCoordinator:
    """Unified facade managing both Hub-Spoke real-time sync and Folder append-only sync."""

    def __init__(self, config: BridgeConfig, store: BridgeStore) -> None:
        self.config = config
        self.store = store

    def _remote(self) -> RemoteSyncConfig:
        return self.config.load_remote_config()

    @property
    def is_spoke(self) -> bool:
        r = self._remote()
        return r.mode == "spoke" and bool(r.hub_url)

    @property
    def has_folder_sync(self) -> bool:
        return bool(self._remote().sync_dir)

    def status(self) -> Dict[str, Any]:
        r = self._remote()
        return {
            "mode": r.mode,
            "device": self.store.device,
            "hub_url": r.hub_url if r.mode == "spoke" else "",
            "hub_listen": f"{r.hub_host}:{r.hub_port}" if r.mode == "hub" else "",
            "ssh_host": r.ssh_host,
            "sync_dir": r.sync_dir,
            "offline_lock_policy": r.offline_lock_policy,
            "lamport_clock": self.store.current_lamport(),
            "peer_devices": self.store.list_peer_devices(),
        }

    def sync_once(self) -> Dict[str, Any]:
        r = self._remote()
        out: Dict[str, Any] = {"ok": True, "mode": r.mode}
        if r.mode == "spoke" and r.hub_url:
            hub = HubSyncClient(self.config, self.store, r)
            out["hub"] = hub.sync_once()
            if not out["hub"].get("ok"):
                out["ok"] = False
        if r.sync_dir:
            folder = FolderSyncTransport(self.config, self.store, r.sync_dir)
            out["folder"] = folder.sync_once()
        return out

    def hub_client(self) -> Optional[HubSyncClient]:
        r = self._remote()
        if r.mode == "spoke" and r.hub_url:
            return HubSyncClient(self.config, self.store, r)
        return None
