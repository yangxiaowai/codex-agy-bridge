"""Localhost & Hub-mode HTTP + SSE Sidecar Daemon with background multi-device sync."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import secrets
import signal
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from . import APP_NAME, __version__
from .config import BridgeConfig
from .locks import is_pid_alive
from .store import now_ms
from .sync_engine import SyncEngine


def _find_ui_html() -> Optional[Path]:
    env_override = os.environ.get("CODEX_AGY_BRIDGE_UI_HTML", "").strip()
    if env_override and os.path.isfile(env_override):
        return Path(env_override)
    candidates = [
        Path(__file__).resolve().parent.parent.parent / "ui" / "app.html",
        Path(os.environ.get("PLUGIN_ROOT", "")) / "ui" / "app.html",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def compute_code_fingerprint(package_dir: Optional[Path] = None) -> str:
    """Compute a fast stat+content digest across installed Python modules and UI bundle."""
    pkg = (package_dir or Path(__file__).resolve().parent).resolve()
    h = hashlib.sha256()
    try:
        for py_file in sorted(pkg.glob("*.py")):
            try:
                st = py_file.stat()
                h.update(f"{py_file.name}:{st.st_size}:{int(st.st_mtime_ns)}\n".encode("utf-8"))
            except OSError:
                continue
        ui_candidate = pkg.parent.parent / "ui" / "app.html"
        if not ui_candidate.is_file():
            ui_found = _find_ui_html()
            if ui_found is not None:
                ui_candidate = ui_found
        if ui_candidate.is_file():
            st_u = ui_candidate.stat()
            h.update(f"ui/app.html:{st_u.st_size}:{int(st_u.st_mtime_ns)}\n".encode("utf-8"))
    except OSError:
        return __version__
    return h.hexdigest()[:16]


class BridgeHTTPServer(ThreadingHTTPServer):
    """Daemon-threaded HTTP/1.1 server with immediate address reuse."""

    allow_reuse_address = True
    daemon_threads = True


class SSEBroadcaster:
    """Thread-safe bounded fan-out broadcaster for live UI state updates."""

    MAX_SUBSCRIBERS = 24

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: List["queue.Queue[str]"] = []

    def subscribe(self) -> "queue.Queue[str]":
        q: "queue.Queue[str]" = queue.Queue(maxsize=64)
        with self._lock:
            while len(self._subscribers) >= self.MAX_SUBSCRIBERS:
                self._subscribers.pop(0)
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue[str]") -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def publish(self, event_type: str, data: Dict[str, Any]) -> None:
        payload = f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self._lock:
            subs = list(self._subscribers)
        stale: List["queue.Queue[str]"] = []
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                stale.append(q)
        if stale:
            with self._lock:
                for sq in stale:
                    if sq in self._subscribers and sq.full():
                        self._subscribers.remove(sq)


class BridgeDaemon:
    """Persistent HTTP+SSE server hosting SyncEngine, Companion Web UI, and optional Hub sync API."""

    def __init__(
        self,
        config: Optional[BridgeConfig] = None,
        engine: Optional[SyncEngine] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        enable_bg_sync: bool = True,
    ) -> None:
        self.config = config or BridgeConfig()
        self.engine = engine or SyncEngine(self.config)
        remote = self.config.load_remote_config()
        if host is not None:
            self.host = host
        elif remote.mode == "hub":
            self.host = remote.hub_host or "127.0.0.1"
        else:
            self.host = "127.0.0.1"

        if port is not None:
            self.port = int(port)
        elif remote.mode == "hub" and self.config.daemon_port == 0:
            self.port = int(remote.hub_port or 7788)
        else:
            self.port = int(self.config.daemon_port)

        self.token = secrets.token_hex(24)
        self.started_at_ms = now_ms()
        self.code_fingerprint = compute_code_fingerprint()
        self.broadcaster = SSEBroadcaster()
        self.enable_bg_sync = enable_bg_sync
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._sync_stop = threading.Event()
        self._auto_sync_kick = threading.Event()
        self._auto_sync_running = False
        self._auto_sync_runs = 0
        self._maintenance_runs = 0
        self._recent_errors: "deque[Dict[str, Any]]" = deque(maxlen=15)
        self._singleton_lock_fp: Optional[Any] = None
        self._sync_thread: Optional[threading.Thread] = None
        self._can_exec_reload = False
        self._reload_requested = False
        self._entry_script = str(Path(sys.argv[0]).resolve()) if sys.argv and sys.argv[0] else ""
        self._entry_args = list(sys.argv[1:]) if len(sys.argv) > 1 else []
        try:
            self._entry_cwd = os.getcwd()
        except OSError:
            self._entry_cwd = ""

    def _sync_token(self) -> str:
        return self.config.load_remote_config().sync_token

    def _is_hub_mode(self) -> bool:
        return self.config.load_remote_config().mode == "hub"

    def _record_error(self, scope: str, exc: BaseException) -> None:
        msg = str(exc)[:300]
        self._recent_errors.append({"ts_ms": now_ms(), "scope": scope, "error": msg})
        self.config.append_daemon_log("ERROR", f"{scope}: {exc}\n{traceback.format_exc()}")

    def _make_handler(self) -> type:
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30.0

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _is_loopback_client(self) -> bool:
                addr = self.client_address[0] if self.client_address else ""
                return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

            def _check_local_host(self) -> bool:
                host = (self.headers.get("Host") or "").split(":")[0].lower()
                return host in ("127.0.0.1", "localhost", "")

            def _extract_bearer(self, parsed_query: Dict[str, List[str]]) -> str:
                auth = self.headers.get("Authorization") or ""
                if auth.startswith("Bearer "):
                    return auth[7:].strip()
                return (parsed_query.get("token") or [""])[0]

            def _is_local_authorized(self, parsed_query: Dict[str, List[str]]) -> bool:
                tok = self._extract_bearer(parsed_query)
                if not tok:
                    return False
                if secrets.compare_digest(tok, daemon.token):
                    return True
                # Allow Hub sync_token on local loopback too for convenience
                st = daemon._sync_token()
                if st and self._is_loopback_client() and secrets.compare_digest(tok, st):
                    return True
                return False

            def _is_sync_authorized(self, parsed_query: Dict[str, List[str]]) -> bool:
                tok = self._extract_bearer(parsed_query)
                if not tok:
                    return False
                if secrets.compare_digest(tok, daemon.token):
                    return True
                st = daemon._sync_token()
                if st and secrets.compare_digest(tok, st):
                    return True
                return False

            def _send_json(self, status: int, body: Dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> Dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0:
                    return {}
                if length > 8 * 1024 * 1024:
                    raise ValueError("Payload too large")
                raw = self.rfile.read(length)
                return json.loads(raw.decode("utf-8"))

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)

                # Multi-device Hub Sync GET endpoints (accessible over LAN/Tailscale/SSH with sync_token)
                if path.startswith("/api/sync/"):
                    if not self._is_sync_authorized(qs):
                        self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid sync token"})
                        return
                    if path == "/api/sync/pull":
                        since_l = int((qs.get("since_lamport") or ["0"])[0])
                        snap = daemon.engine.store.export_sync_snapshot(since_lamport=since_l)
                        self._send_json(HTTPStatus.OK, {"ok": True, "snapshot": snap})
                        return
                    if path == "/api/sync/lock/inspect":
                        sid = (qs.get("shared_id") or [""])[0]
                        if not sid:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "shared_id required"})
                            return
                        info = daemon.engine.locks.inspect_lock(sid, local_only=True)
                        self._send_json(HTTPStatus.OK, {"ok": True, **info})
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown sync route: {path}"})
                    return

                # Local-only routes require loopback + valid Host header
                if not self._is_loopback_client() or not self._check_local_host():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Local loopback access only"})
                    return

                if path in ("/", "/index.html"):
                    ui_file = _find_ui_html()
                    if not ui_file:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "ui/app.html not found"})
                        return
                    html = ui_file.read_text(encoding="utf-8")
                    meta_tag = f'<meta name="bridge-token" content="{daemon.token}">'
                    if "</head>" in html:
                        html = html.replace("</head>", f"  {meta_tag}\n</head>", 1)
                    raw = html.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                if path in ("/api/app_icon/codex", "/api/app_icon/antigravity"):
                    kind = path.rsplit("/", 1)[-1]
                    raw_png = daemon.config.resolve_local_app_icon_png(kind)
                    if not raw_png:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"No local icon for {kind}"})
                        return
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(raw_png)))
                    self.send_header("Cache-Control", "public, max-age=3600")
                    self.end_headers()
                    self.wfile.write(raw_png)
                    return

                if not self._is_local_authorized(qs):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return

                if path == "/api/health":
                    remote_cfg = daemon.config.load_remote_config()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "app": APP_NAME,
                            "version": __version__,
                            "code_fingerprint": daemon.code_fingerprint,
                            "pid": os.getpid(),
                            "host": daemon.host,
                            "port": daemon.bound_port,
                            "started_at_ms": daemon.started_at_ms,
                            "uptime_sec": max(0.0, round((now_ms() - daemon.started_at_ms) / 1000.0, 1)),
                            "auto_sync_runs": daemon._auto_sync_runs,
                            "maintenance_runs": daemon._maintenance_runs,
                            "recent_errors": list(daemon._recent_errors),
                            "harnesses": daemon.engine.harnesses.list_specs(),
                            "has_agy_ls": daemon.engine.agy.has_ls_credentials,
                            "has_codex_bin": bool(daemon.config.codex_bin),
                            "has_agentapi_bin": bool(daemon.config.agentapi_bin),
                            "bridge_home": str(daemon.config.bridge_home),
                            "device": daemon.engine.store.device,
                            "remote_mode": remote_cfg.mode,
                            "mirror_codex_native": daemon.config.mirror_codex_native,
                            "agy_live_push": daemon.config.agy_live_push,
                            "agy_live_push_mode": daemon.config.agy_live_push_mode,
                            "app_icons": daemon.config.get_local_app_icon_data_urls(),
                            "auto_sync": daemon.engine.get_auto_sync_status(running=daemon._auto_sync_running),
                        },
                    )
                    return

                if path == "/api/harnesses":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "harnesses": daemon.engine.harnesses.list_specs(),
                            "plugin_errors": daemon.engine.harnesses.plugin_errors,
                        },
                    )
                    return

                if path == "/api/devices":
                    self._send_json(HTTPStatus.OK, {"ok": True, **daemon.engine.remote.status()})
                    return

                if path == "/api/projects":
                    limit = int((qs.get("limit") or ["100"])[0])
                    projs = daemon.engine.list_projects(limit=limit)
                    self._send_json(HTTPStatus.OK, {"ok": True, "projects": projs})
                    return

                if path == "/api/auto_sync":
                    st = daemon.engine.get_auto_sync_status(running=daemon._auto_sync_running)
                    self._send_json(HTTPStatus.OK, {"ok": True, **st})
                    return

                if path == "/api/sessions":
                    ws = (qs.get("workspace") or [None])[0]
                    q = (qs.get("q") or [""])[0]
                    limit = int((qs.get("limit") or ["50"])[0])
                    data = daemon.engine.list_unified_sessions(workspace_path=ws, query=q, limit=limit)
                    self._send_json(HTTPStatus.OK, {"ok": True, **data})
                    return

                if path == "/api/timeline":
                    sid = (qs.get("shared_id") or [None])[0]
                    app_kind = (qs.get("app_kind") or [None])[0]
                    native_id = (qs.get("native_id") or [None])[0]
                    after_seq = int((qs.get("after_seq") or ["0"])[0])
                    before_raw = (qs.get("before_seq") or [None])[0]
                    before_seq = int(before_raw) if before_raw else None
                    limit = int((qs.get("limit") or ["80"])[0])
                    data = daemon.engine.read_timeline(
                        shared_id=sid,
                        app_kind=app_kind,
                        native_id=native_id,
                        after_seq=after_seq,
                        before_seq=before_seq,
                        limit=limit,
                    )
                    self._send_json(HTTPStatus.OK if data.get("ok") else HTTPStatus.NOT_FOUND, data)
                    return

                if path == "/api/lock/inspect":
                    sid = (qs.get("shared_id") or [""])[0]
                    if not sid:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "shared_id required"})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, **daemon.engine.locks.inspect_lock(sid)})
                    return

                if path == "/api/events/stream":
                    try:
                        self.connection.settimeout(None)
                    except OSError:
                        pass
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    sub = daemon.broadcaster.subscribe()
                    try:
                        hello = f"event: hello\ndata: {json.dumps({'ts': now_ms(), 'version': __version__})}\n\n"
                        self.wfile.write(hello.encode("utf-8"))
                        self.wfile.flush()
                        while True:
                            try:
                                msg = sub.get(timeout=15.0)
                                self.wfile.write(msg.encode("utf-8"))
                                self.wfile.flush()
                            except queue.Empty:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        daemon.broadcaster.unsubscribe(sub)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route: {path}"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)

                # Multi-device Hub Sync POST endpoints
                if path.startswith("/api/sync/") and path != "/api/sync/now":
                    if not self._is_sync_authorized(qs):
                        self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid sync token"})
                        return
                    try:
                        body = self._read_json()
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid JSON: {exc}"})
                        return

                    if path == "/api/sync/register":
                        dev = daemon.engine.store.upsert_peer_device(
                            device_id=str(body["device_id"]),
                            device_name=str(body.get("device_name") or ""),
                            role=str(body.get("role") or "spoke"),
                            endpoint_url=str(body.get("endpoint_url") or ""),
                            platform_name=str(body.get("platform") or ""),
                        )
                        daemon.broadcaster.publish("state_changed", {"action": "device_registered", "device": dev})
                        self._send_json(HTTPStatus.OK, {"ok": True, "device": dev, "hub_device": daemon.engine.store.device})
                        return

                    if path == "/api/sync/push":
                        src_dev = body.get("source_device") or {}
                        if src_dev.get("device_id"):
                            daemon.engine.store.upsert_peer_device(
                                device_id=str(src_dev["device_id"]),
                                device_name=str(src_dev.get("device_name") or ""),
                                role="spoke",
                                platform_name=str(src_dev.get("platform") or ""),
                            )
                        stats = daemon.engine.store.merge_sync_snapshot(body, sync_leases=False)
                        if stats["events_inserted"] > 0 or stats["sessions_merged"] > 0:
                            daemon.broadcaster.publish("state_changed", {"action": "remote_push", "stats": stats})
                        if stats["events_inserted"] > 0:
                            # Asynchronously mirror newly replicated remote turns into local Codex/AGY chats & refresh icons!
                            def _post_remote_push() -> None:
                                daemon.engine.mirror_all_pending_local_peers()
                                for s in daemon.engine.store.list_shared_sessions(limit=50):
                                    daemon.engine.sync_session_title_badges(s["shared_id"])

                            threading.Thread(target=_post_remote_push, daemon=True).start()
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": True, "stats": stats, "lamport_clock": daemon.engine.store.current_lamport()},
                        )
                        return

                    if path == "/api/sync/lock/acquire":
                        res = daemon.engine.locks.acquire(
                            shared_id=str(body["shared_id"]),
                            holder_app=str(body["holder_app"]),
                            holder_native_id=str(body["holder_native_id"]),
                            holder_client=str(body.get("holder_client", "")),
                            holder_pid=int(body.get("holder_pid", 0)),
                            holder_device_id=body.get("holder_device_id"),
                            holder_device_name=body.get("holder_device_name"),
                            ttl_ms=body.get("ttl_ms"),
                            force_steal=bool(body.get("force_steal", False)),
                            local_only=True,
                        )
                        daemon.broadcaster.publish("lock_changed", res.to_dict())
                        self._send_json(HTTPStatus.OK, {"ok": True, **res.to_dict()})
                        return

                    if path == "/api/sync/lock/heartbeat":
                        ok = daemon.engine.locks.heartbeat(
                            shared_id=str(body["shared_id"]),
                            holder_app=str(body["holder_app"]),
                            holder_native_id=str(body["holder_native_id"]),
                            holder_device_id=body.get("holder_device_id"),
                            local_only=True,
                        )
                        self._send_json(HTTPStatus.OK, {"ok": ok})
                        return

                    if path == "/api/sync/lock/release":
                        released = daemon.engine.locks.release(
                            shared_id=str(body["shared_id"]),
                            holder_app=body.get("holder_app"),
                            holder_native_id=body.get("holder_native_id"),
                            holder_device_id=body.get("holder_device_id"),
                            force=bool(body.get("force", False)),
                            local_only=True,
                        )
                        daemon.broadcaster.publish(
                            "lock_changed", {"shared_id": body["shared_id"], "released": released}
                        )
                        self._send_json(HTTPStatus.OK, {"ok": True, "released": released})
                        return

                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown sync route: {path}"})
                    return

                # Local-only routes
                if not self._is_loopback_client() or not self._check_local_host():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Local loopback access only"})
                    return
                if path in ("/api/app_icon/codex", "/api/app_icon/antigravity"):
                    kind = path.rsplit("/", 1)[-1]
                    raw_png = daemon.config.resolve_local_app_icon_png(kind)
                    if not raw_png:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"No local icon for {kind}"})
                        return
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(raw_png)))
                    self.send_header("Cache-Control", "public, max-age=3600")
                    self.end_headers()
                    self.wfile.write(raw_png)
                    return

                if not self._is_local_authorized(qs):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return
                try:
                    body = self._read_json()
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid JSON: {exc}"})
                    return

                try:
                    if path == "/api/sync/now":
                        res = daemon.engine.remote.sync_once()
                        mirror_res = daemon.engine.mirror_all_pending_local_peers()
                        res["mirror"] = mirror_res
                        daemon.broadcaster.publish("state_changed", {"action": "manual_sync", "result": res})
                        self._send_json(HTTPStatus.OK, res)
                        return

                    if path == "/api/mirror":
                        sid = body.get("shared_id")
                        force_agy = body.get("force_agy_push") if "force_agy_push" in body else None
                        if sid:
                            res = daemon.engine.mirror_to_local_peers(str(sid), force_agy_push=force_agy)
                            res["title_sync"] = daemon.engine.sync_session_title_badges(str(sid))
                        else:
                            res = daemon.engine.mirror_all_pending_local_peers(force_agy_push=force_agy)
                        daemon.broadcaster.publish("state_changed", {"action": "mirror", "shared_id": sid})
                        self._send_json(HTTPStatus.OK, res)
                        return

                    if path == "/api/sync_project":
                        res = daemon.engine.sync_project(
                            workspace_path=str(body.get("workspace_path") or ""),
                            direction=str(body.get("direction") or "both"),
                            limit=int(body.get("limit") or 20),
                            push_agy=body.get("push_agy") if "push_agy" in body else None,
                            dry_run=bool(body.get("dry_run", False)),
                            project_id=str(body.get("project_id") or ""),
                            project_key=str(body.get("project_key") or ""),
                        )
                        if not body.get("dry_run"):
                            daemon.broadcaster.publish(
                                "state_changed",
                                {"action": "sync_project", "workspace_path": body.get("workspace_path")},
                            )
                        self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                        return

                    if path == "/api/auto_sync":
                        enabled = body.get("enabled") if "enabled" in body else None
                        interval_sec = body.get("interval_sec") if "interval_sec" in body else None
                        max_projects = body.get("max_projects") if "max_projects" in body else None
                        max_per_project = body.get("max_per_project") if "max_per_project" in body else None
                        agy_live_push_mode = body.get("agy_live_push_mode") if "agy_live_push_mode" in body else None
                        run_now = bool(body.get("run_now", False))
                        st = daemon.engine.configure_auto_sync(
                            enabled=enabled,
                            interval_sec=interval_sec,
                            max_projects=max_projects,
                            max_per_project=max_per_project,
                            agy_live_push_mode=agy_live_push_mode,
                        )
                        if st.get("enabled") or run_now:
                            daemon._auto_sync_kick.set()
                        daemon.broadcaster.publish(
                            "auto_sync_changed",
                            {**st, "running": daemon._auto_sync_running},
                        )
                        self._send_json(HTTPStatus.OK, {"ok": True, **st})
                        return

                    if path == "/api/hooks/passive_sync":
                        res = daemon.engine.prepare_passive_sync(
                            app_kind=str(body["app_kind"]),
                            native_id=str(body["native_id"]),
                            advance_cursor=bool(body.get("advance_cursor", True)),
                            fallback_shared_id=str(body.get("fallback_shared_id") or ""),
                            skip_harvest=bool(body.get("skip_harvest", False)),
                            skip_remote=bool(body.get("skip_remote", False)),
                        )
                        self._send_json(HTTPStatus.OK, {"ok": True, **res})
                        return

                    if path == "/api/bind":
                        res = daemon.engine.bind_sessions(
                            codex_thread_id=body.get("codex_thread_id"),
                            agy_conversation_id=body.get("agy_conversation_id"),
                            shared_id=body.get("shared_id"),
                            title=body.get("title", ""),
                            workspace_path=body.get("workspace_path", ""),
                            extra_bindings=body.get("extra_bindings"),
                            app_kind=body.get("app_kind"),
                            native_id=body.get("native_id"),
                        )
                        daemon.broadcaster.publish("state_changed", {"action": "bind", "shared_id": res["shared_id"]})
                        self._send_json(HTTPStatus.OK, {"ok": True, "session": res})
                        return

                    if path == "/api/unbind":
                        ok = daemon.engine.store.unbind_native_session(
                            str(body.get("app_kind", "")), str(body.get("native_id", ""))
                        )
                        daemon.broadcaster.publish("state_changed", {"action": "unbind"})
                        self._send_json(HTTPStatus.OK, {"ok": ok})
                        return

                    if path == "/api/session/archive":
                        res = daemon.engine.archive_session(
                            shared_id=body.get("shared_id"),
                            app_kind=body.get("app_kind"),
                            native_id=body.get("native_id"),
                            archived=bool(body.get("archived", True)),
                        )
                        daemon.broadcaster.publish("state_changed", {"action": "archive_session"})
                        self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                        return

                    if path == "/api/session/delete":
                        res = daemon.engine.delete_session(
                            shared_id=body.get("shared_id"),
                            app_kind=body.get("app_kind"),
                            native_id=body.get("native_id"),
                        )
                        daemon.broadcaster.publish("state_changed", {"action": "delete_session"})
                        self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
                        return

                    if path == "/api/cleanup":
                        res = daemon.engine.cleanup_sessions(
                            codex_archive_days=float(body.get("codex_archive_days", 30.0)),
                            agy_archive_days=float(body.get("agy_archive_days", 14.0)),
                            remove_duplicates=bool(body.get("remove_duplicates", True)),
                            dry_run=bool(body.get("dry_run", True)),
                        )
                        if not body.get("dry_run", True):
                            daemon.broadcaster.publish("state_changed", {"action": "cleanup_sessions"})
                        self._send_json(HTTPStatus.OK, res)
                        return

                    if path == "/api/compact":
                        max_j = int(body.get("max_journal_rows") or 1500)
                        db_res = daemon.engine.store.compact_database(max_journal_rows=max_j)
                        locks_removed = daemon.engine.locks.cleanup_stale_lock_files()
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": True, **db_res, "stale_locks_removed": locks_removed},
                        )
                        return

                    if path == "/api/reload":
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "reloading": True,
                                "pid": os.getpid(),
                                "code_fingerprint": daemon.code_fingerprint,
                            },
                        )
                        threading.Timer(0.12, daemon.request_reload).start()
                        return

                    if path == "/api/lock/acquire":
                        res = daemon.engine.locks.acquire(
                            shared_id=str(body["shared_id"]),
                            holder_app=str(body["holder_app"]),
                            holder_native_id=str(body["holder_native_id"]),
                            holder_client=str(body.get("holder_client", "")),
                            holder_pid=int(body.get("holder_pid", 0)),
                            force_steal=bool(body.get("force_steal", False)),
                        )
                        daemon.broadcaster.publish("lock_changed", res.to_dict())
                        self._send_json(HTTPStatus.OK, {"ok": res.acquired, **res.to_dict()})
                        return

                    if path == "/api/lock/release":
                        sid_rel = str(body["shared_id"])
                        released = daemon.engine.locks.release(
                            shared_id=sid_rel,
                            holder_app=body.get("holder_app"),
                            holder_native_id=body.get("holder_native_id"),
                            force=bool(body.get("force", False)),
                        )
                        drain_res = daemon.engine.drain_pending_queue(sid_rel) if released else {"dispatched_count": 0}
                        daemon.broadcaster.publish(
                            "lock_changed", {"shared_id": sid_rel, "released": released}
                        )
                        if int(drain_res.get("dispatched_count") or 0) > 0:
                            daemon.broadcaster.publish("queue_changed", {"shared_id": sid_rel, "drain": drain_res})
                        self._send_json(HTTPStatus.OK, {"ok": True, "released": released, "queue_drain": drain_res})
                        return

                    if path == "/api/lock/heartbeat":
                        ok = daemon.engine.locks.heartbeat(
                            shared_id=str(body["shared_id"]),
                            holder_app=str(body["holder_app"]),
                            holder_native_id=str(body["holder_native_id"]),
                        )
                        self._send_json(HTTPStatus.OK, {"ok": ok})
                        return

                    if path == "/api/queue":
                        item = daemon.engine.store.enqueue_message(
                            shared_id=str(body["shared_id"]),
                            target_app=str(body["target_app"]),
                            message_text=str(body["message_text"]),
                            sender_app=str(body.get("sender_app", "user")),
                            sender_native_id=str(body.get("sender_native_id", "")),
                            target_device_id=str(body.get("target_device_id", "")),
                        )
                        daemon.broadcaster.publish("queue_changed", {"shared_id": body["shared_id"], "item": item})
                        self._send_json(HTTPStatus.OK, {"ok": True, "queue_item": item})
                        return

                    if path == "/api/queue/drain":
                        sid_q = str(body.get("shared_id") or "").strip() or None
                        res = daemon.engine.drain_pending_queue(shared_id=sid_q)
                        daemon.broadcaster.publish("queue_changed", {"shared_id": sid_q, "drain": res})
                        self._send_json(HTTPStatus.OK, res)
                        return

                    if path == "/api/queue/cancel":
                        qid = int(body["queue_id"])
                        cancelled = daemon.engine.store.cancel_queued_message(qid)
                        if not cancelled:
                            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Queue item #{qid} not found"})
                            return
                        daemon.broadcaster.publish("queue_changed", {"shared_id": cancelled.get("shared_id"), "cancelled": qid})
                        self._send_json(HTTPStatus.OK, {"ok": True, "queue_item": cancelled})
                        return

                    if path == "/api/handoff":
                        res = daemon.engine.handoff(
                            target_app=str(body["target_app"]),
                            shared_id=body.get("shared_id"),
                            source_app=body.get("source_app"),
                            source_native_id=body.get("source_native_id"),
                            prompt=str(body.get("prompt", "")),
                            workspace_path=str(body.get("workspace_path", "")),
                            force_steal=bool(body.get("force_steal", False)),
                            auto_resume=bool(body.get("auto_resume", False)),
                        )
                        daemon.broadcaster.publish("state_changed", {"action": "handoff", "shared_id": res.get("shared_id")})
                        self._send_json(HTTPStatus.OK, res)
                        return

                    if path == "/api/hooks/enter":
                        res = daemon.engine.prepare_turn_entry(
                            app_kind=str(body["app_kind"]),
                            native_id=str(body["native_id"]),
                            client_name=str(body.get("client_name", "")),
                            pid=int(body.get("pid", 0)),
                            force_steal=bool(body.get("force_steal", False)),
                        )
                        if res.get("bound"):
                            daemon.broadcaster.publish(
                                "turn_entered",
                                {
                                    "shared_id": res.get("shared_id"),
                                    "app_kind": body["app_kind"],
                                    "allowed": res.get("allowed"),
                                },
                            )
                        self._send_json(HTTPStatus.OK, {"ok": True, **res})
                        return

                    if path == "/api/hooks/exit":
                        res = daemon.engine.complete_turn_exit(
                            app_kind=str(body["app_kind"]),
                            native_id=str(body["native_id"]),
                            explicit_transcript_path=body.get("transcript_path"),
                        )
                        if res.get("bound"):
                            daemon.broadcaster.publish(
                                "turn_exited",
                                {
                                    "shared_id": res.get("shared_id"),
                                    "app_kind": body["app_kind"],
                                    "harvested": res.get("harvested", 0),
                                },
                            )
                        self._send_json(HTTPStatus.OK, {"ok": True, **res})
                        return

                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route: {path}"})
                except KeyError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Missing field: {exc}"})
                except Exception as exc:
                    daemon._record_error(f"POST {path}", exc)
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

        return Handler

    @property
    def bound_port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.port

    def _bg_sync_loop(self) -> None:
        last_remote_ts = 0.0
        last_auto_ts = 0.0
        last_code_check_ts = time.monotonic()
        last_maint_ts = time.monotonic()
        try:
            self.engine.locks.cleanup_stale_lock_files()
        except Exception:
            pass
        while not self._sync_stop.is_set():
            cfg = self.config.load_remote_config()
            now_mono = time.monotonic()

            # 0. Automatic hot-reload check when installed plugin files change on disk
            if (
                self._can_exec_reload
                and not self._auto_sync_running
                and (now_mono - last_code_check_ts >= 12.0)
            ):
                last_code_check_ts = now_mono
                cur_fp = compute_code_fingerprint()
                if cur_fp and self.code_fingerprint and cur_fp != self.code_fingerprint:
                    self.request_reload()
                    return

            # 0b. Periodic non-blocking SQLite WAL & stale-lock maintenance every 6 hours
            if not self._auto_sync_running and (now_mono - last_maint_ts >= 21600.0):
                last_maint_ts = now_mono
                try:
                    self.engine.store.passive_maintenance()
                    self.engine.locks.cleanup_stale_lock_files()
                    self._maintenance_runs += 1
                    self.config.append_daemon_log("INFO", f"passive_maintenance completed (run #{self._maintenance_runs})")
                except Exception as exc:
                    self._record_error("passive_maintenance", exc)

            # 1. Cross-device Hub/Folder background sync
            remote_interval = max(1.0, float(cfg.sync_interval_sec or 5.0))
            if (cfg.mode == "spoke" or cfg.sync_dir) and (now_mono - last_remote_ts >= remote_interval):
                last_remote_ts = now_mono
                try:
                    res = self.engine.remote.sync_once()
                    pulled_ev = int(((res.get("hub") or {}).get("pulled") or {}).get("events_inserted") or 0)
                    folder_ev = int((res.get("folder") or {}).get("imported_events") or 0)
                    if pulled_ev > 0 or folder_ev > 0:
                        self.engine.mirror_all_pending_local_peers()
                        for s in self.engine.store.list_shared_sessions(limit=50):
                            self.engine.sync_session_title_badges(s["shared_id"])
                        self.broadcaster.publish(
                            "state_changed",
                            {"action": "bg_sync", "events_inserted": pulled_ev + folder_ev},
                        )
                except Exception as exc:
                    self._record_error("remote_bg_sync", exc)

            # 2. Hands-free Auto-Sync (automatically syncs projects + sessions across Codex & Antigravity!)
            kicked = self._auto_sync_kick.is_set()
            auto_interval = max(5.0, float(cfg.auto_sync_interval_sec or 20.0))
            auto_due = (self.config.auto_sync_enabled and (now_mono - last_auto_ts >= auto_interval)) or kicked
            if auto_due:
                self._auto_sync_kick.clear()
                last_auto_ts = now_mono
                self._auto_sync_running = True
                self._auto_sync_runs += 1
                self.broadcaster.publish(
                    "auto_sync_changed",
                    self.engine.get_auto_sync_status(running=True),
                )
                try:
                    ares = self.engine.run_auto_sync_pass()
                    sm = ares.get("summary") or {}
                    changed = (
                        int(sm.get("to_codex") or 0)
                        + int(sm.get("to_antigravity") or 0)
                        + int(sm.get("mirrored_sessions") or 0)
                    )
                    if changed > 0:
                        self.broadcaster.publish("state_changed", {"action": "auto_sync", "summary": sm})
                except Exception as exc:
                    self._record_error("auto_sync", exc)
                finally:
                    self._auto_sync_running = False
                    self.broadcaster.publish(
                        "auto_sync_changed",
                        self.engine.get_auto_sync_status(running=False),
                    )

            # Wait up to 1.5s or wake immediately when user toggles Auto-Sync ON
            if self._auto_sync_kick.wait(timeout=1.5):
                continue

    def _start_bg_sync_if_enabled(self) -> None:
        if not self.enable_bg_sync:
            return
        self._sync_stop.clear()
        self._sync_thread = threading.Thread(target=self._bg_sync_loop, daemon=True)
        self._sync_thread.start()

    def _write_runtime_file(self) -> None:
        self.config.ensure_dirs()
        remote = self.config.load_remote_config()
        info = {
            "pid": os.getpid(),
            "host": self.host,
            "port": self.bound_port,
            "url": f"http://127.0.0.1:{self.bound_port}",
            "token": self.token,
            "version": __version__,
            "code_fingerprint": self.code_fingerprint,
            "has_agy_ls": self.engine.agy.has_ls_credentials,
            "remote_mode": remote.mode,
            "device": self.engine.store.device,
            "started_at_ms": self.started_at_ms,
        }
        tmp = self.config.runtime_file.with_suffix(".json.tmp")
        fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(info, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, self.config.runtime_file)

    def _remove_runtime_file(self) -> None:
        try:
            if self.config.runtime_file.exists():
                cur = json.loads(self.config.runtime_file.read_text(encoding="utf-8"))
                if int(cur.get("pid") or 0) == os.getpid():
                    self.config.runtime_file.unlink()
        except Exception:
            pass

    def start_background(self) -> int:
        self._httpd = BridgeHTTPServer((self.host, self.port), self._make_handler())
        self._write_runtime_file()
        self._start_bg_sync_if_enabled()
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.bound_port

    def _acquire_singleton_guard(self) -> bool:
        """Prevent duplicate Sidecar daemons from racing over runtime.json."""
        if fcntl is None or self.port != 0:
            return True
        try:
            self.config.ensure_dirs()
            lock_path = self.config.locks_dir / "daemon-singleton.lock"
            fp = open(lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._singleton_lock_fp = fp
                return True
            except BlockingIOError:
                fp.close()
                live = DaemonClient(self.config).request("GET", "/api/health", timeout=1.2)
                if live and live.get("ok") and live.get("code_fingerprint") == self.code_fingerprint:
                    self.config.append_daemon_log(
                        "INFO",
                        f"Singleton daemon already active on port {live.get('port')} (pid={live.get('pid')}); exiting duplicate spawn.",
                    )
                    return False
                return True
        except OSError:
            return True

    def _release_singleton_guard(self) -> None:
        fp = self._singleton_lock_fp
        self._singleton_lock_fp = None
        if fp is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fp.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._sync_stop.set()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        self._remove_runtime_file()
        self._release_singleton_guard()

    def request_reload(self) -> None:
        """Stop the HTTP server cleanly and request an in-place exec reload (if running as main server)."""
        if self._can_exec_reload:
            self._reload_requested = True
        threading.Thread(target=self.stop, daemon=True).start()

    def serve_forever(self) -> None:
        if not self._acquire_singleton_guard():
            return
        self._can_exec_reload = True
        self._httpd = BridgeHTTPServer((self.host, self.port), self._make_handler())
        self._write_runtime_file()
        self._start_bg_sync_if_enabled()

        def _handle_sig(signum: int, _frame: Any) -> None:
            threading.Thread(target=self.stop, daemon=True).start()

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)
        self.config.append_daemon_log(
            "INFO",
            f"BridgeDaemon v{__version__} (fp={self.code_fingerprint}) started on {self.host}:{self.bound_port} "
            f"harnesses={list(self.engine.harnesses.kinds())}",
        )
        sys.stderr.write(
            f"[{APP_NAME}] Bridge daemon ({self.engine.store.device['device_name']}, "
            f"mode={self.config.load_remote_config().mode}) listening on "
            f"http://{self.host}:{self.bound_port} (agy_ls={self.engine.agy.has_ls_credentials})\n"
        )
        sys.stderr.flush()
        try:
            self._httpd.serve_forever()
        finally:
            self._sync_stop.set()
            self._remove_runtime_file()
            self._release_singleton_guard()

        if self._reload_requested and self._entry_script and os.path.isfile(self._entry_script):
            try:
                if self._entry_cwd and os.path.isdir(self._entry_cwd):
                    os.chdir(self._entry_cwd)
                sys.stderr.write(f"[{APP_NAME}] Hot-reloading updated bridge-daemon code in place...\n")
                sys.stderr.flush()
                os.execv(sys.executable, [sys.executable, self._entry_script, *self._entry_args])
            except OSError:
                # Fall back to clean exit 0 so Antigravity Sidecar (restart_policy=always) respawns it
                pass


class DaemonClient:
    """Thin client routing requests to the local BridgeDaemon when alive, else None."""

    def __init__(self, config: Optional[BridgeConfig] = None) -> None:
        self.config = config or BridgeConfig()

    def _load_runtime(self) -> Optional[Dict[str, Any]]:
        rf = self.config.runtime_file
        if not rf.is_file():
            return None
        try:
            info = json.loads(rf.read_text(encoding="utf-8"))
            pid = int(info.get("pid") or 0)
            if pid > 0 and not is_pid_alive(pid):
                return None
            if not info.get("port") or not info.get("token"):
                return None
            return info
        except Exception:
            return None

    def request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout: float = 3.0,
    ) -> Optional[Dict[str, Any]]:
        info = self._load_runtime()
        if not info:
            return None
        url = f"http://127.0.0.1:{info['port']}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {info['token']}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None


def main() -> None:
    port_env = int(os.environ.get("CODEX_AGY_BRIDGE_PORT", "0"))
    host_env = os.environ.get("CODEX_AGY_BRIDGE_HOST", "").strip() or None
    daemon = BridgeDaemon(host=host_env, port=port_env if port_env > 0 else None)
    daemon.serve_forever()


if __name__ == "__main__":
    main()
