"""Command-line interface for codex-agy-bridge (local + multi-device Hub-Spoke & folder sync)."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
import webbrowser
from typing import Any, List, Optional

from . import APP_ANTIGRAVITY, APP_CODEX, APP_NAME, __version__
from .config import BridgeConfig, RemoteSyncConfig
from .daemon import BridgeDaemon, DaemonClient
from .installer import (
    install_antigravity_plugin,
    install_codex_integration,
    repo_root,
    run_doctor,
    uninstall_all,
)
from .security import format_origin_header, short_id
from .sync_engine import SyncEngine


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Federated multi-device Codex <-> Antigravity session bridge with SSH-style locking and incremental sync.",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Diagnose local Codex, Antigravity, plugin, device, and daemon status")
    p_doc.add_argument("--compact", action="store_true", help="Compact bridge.sqlite, realign sequences, and remove stale lock files")
    p_doc.add_argument("--json", action="store_true")

    # device
    p_dev = sub.add_parser("device", help="Show or rename this machine's identity (e.g. 'MacBook Pro', 'Mac mini')")
    dev_sub = p_dev.add_subparsers(dest="dev_cmd", required=True)
    dev_sub.add_parser("show", help="Print local device identity")
    p_dset = dev_sub.add_parser("set-name", help="Set human-friendly device name shown in badges & locks")
    p_dset.add_argument("name")

    # remote (multi-device Hub-Spoke & Folder sync)
    p_rem = sub.add_parser("remote", help="Configure cross-device sync (Hub-Spoke over Tailscale/LAN/SSH or iCloud/Syncthing folder)")
    rem_sub = p_rem.add_subparsers(dest="rem_cmd", required=True)

    p_hub = rem_sub.add_parser("init-hub", help="Configure this machine (e.g. Mac mini) as the authoritative Bridge Hub")
    p_hub.add_argument("--host", default="0.0.0.0", help="Bind address (use 127.0.0.1 for SSH-tunnel-only, or 0.0.0.0 for Tailscale/LAN)")
    p_hub.add_argument("--port", type=int, default=7788)
    p_hub.add_argument("--name", default=None, help="Optional friendly name for this Hub machine")
    p_hub.add_argument("--token", default=None, help="Optional custom sync token (auto-generated if omitted)")

    p_join = rem_sub.add_parser("join", help="Configure this machine (e.g. MacBook Pro) as a Spoke syncing with a Hub")
    p_join.add_argument("hub_url", help="Hub URL, e.g. http://100.x.y.z:7788 or http://127.0.0.1:7788")
    p_join.add_argument("--token", required=True, help="Sync token printed by `remote init-hub`")
    p_join.add_argument("--name", default=None, help="Optional friendly name for this device")
    p_join.add_argument("--ssh", dest="ssh_host", default="", help="Optional SSH host alias for tunnel helper")
    p_join.add_argument(
        "--offline-policy",
        choices=["local_fallback", "fail_closed"],
        default="local_fallback",
        help="Behavior if Hub is temporarily unreachable during lock acquisition",
    )

    p_folder = rem_sub.add_parser("folder", help="Enable append-only JSONL sync over iCloud Drive / Syncthing / shared folder")
    p_folder.add_argument("path", help="Shared folder path (never syncs SQLite directly)")

    p_rstat = rem_sub.add_parser("status", help="Inspect multi-device topology and connected peer devices")
    p_rstat.add_argument("--json", action="store_true")

    rem_sub.add_parser("sync", help="Trigger an immediate cross-device sync now")

    p_tun = rem_sub.add_parser("tunnel", help="Open an SSH local port-forward tunnel to your Bridge Hub")
    p_tun.add_argument("ssh_host", help="SSH alias from ~/.ssh/config (e.g. mac-mini)")
    p_tun.add_argument("--local-port", type=int, default=7788)
    p_tun.add_argument("--remote-port", type=int, default=7788)

    rem_sub.add_parser("disable", help="Return to local standalone mode")

    # harnesses
    p_har = sub.add_parser("harnesses", help="List built-in and custom drop-in agent harness adapters")
    p_har.add_argument("--json", action="store_true")

    # list
    p_list = sub.add_parser("list", help="List shared, Codex, Antigravity, and custom harness sessions")
    p_list.add_argument("--workspace", default=None)
    p_list.add_argument("--query", "-q", default="")
    p_list.add_argument("--limit", type=int, default=30)
    p_list.add_argument("--json", action="store_true")

    # bind
    p_bind = sub.add_parser("bind", help="Bind a Codex thread, Antigravity conversation, and/or custom harness session")
    p_bind.add_argument("--codex", dest="codex_id", default=None)
    p_bind.add_argument("--agy", dest="agy_id", default=None)
    p_bind.add_argument(
        "--harness",
        dest="extra_harnesses",
        action="append",
        default=[],
        metavar="KIND:ID",
        help="Bind an additional registered harness session, e.g. --harness claude-code:sess_123",
    )
    p_bind.add_argument("--shared-id", default=None)
    p_bind.add_argument("--title", default="")
    p_bind.add_argument("--workspace", default="")
    p_bind.add_argument("--json", action="store_true")

    # unbind
    p_un = sub.add_parser("unbind", help="Detach a native conversation/thread from its shared session")
    p_un.add_argument("--app", required=True, help="Harness kind (codex, antigravity, or custom slug)")
    p_un.add_argument("--id", required=True)

    # timeline
    p_tl = sub.add_parser("timeline", help="Inspect merged conversation timeline with origin & device badges")
    p_tl.add_argument("--shared-id", default=None)
    p_tl.add_argument("--app", default=None, help="Harness kind (codex, antigravity, or custom slug)")
    p_tl.add_argument("--id", default=None)
    p_tl.add_argument("--limit", type=int, default=40)
    p_tl.add_argument("--json", action="store_true")

    # lock
    p_lock = sub.add_parser("lock", help="Inspect, acquire, release, or force-steal a shared session lock")
    p_lock.add_argument("action", choices=["inspect", "acquire", "release", "steal"])
    p_lock.add_argument("shared_id")
    p_lock.add_argument("--app", default=APP_CODEX)
    p_lock.add_argument("--id", default="cli-manual")
    p_lock.add_argument("--json", action="store_true")

    # queue
    p_q = sub.add_parser("queue", help="Queue a follow-up message while peer holds the write lock")
    p_q.add_argument("shared_id")
    p_q.add_argument("--target", required=True)
    p_q.add_argument("--message", "-m", required=True)

    # handoff
    p_ho = sub.add_parser("handoff", help="Switch and sync a session to Codex, Antigravity, or a custom harness")
    p_ho.add_argument("--target", required=True, help="Target harness slug (codex, antigravity, or custom)")
    p_ho.add_argument("--shared-id", default=None)
    p_ho.add_argument("--from-app", default=None)
    p_ho.add_argument("--from-id", default=None)
    p_ho.add_argument("--prompt", "-p", default="")
    p_ho.add_argument("--resume", action="store_true", help="Auto-synthesize a Task Continuity resume prompt")
    p_ho.add_argument("--workspace", default="")
    p_ho.add_argument("--steal", action="store_true")
    p_ho.add_argument("--json", action="store_true")

    # projects & sync-project (merged shared projects with [Codex] / [AGY] / [Codex·AGY] tags)
    p_prjs = sub.add_parser("projects", help="List merged shared projects across Codex and Antigravity")
    p_prjs.add_argument("--limit", type=int, default=30)
    p_prjs.add_argument("--json", action="store_true")

    p_sp = sub.add_parser(
        "sync-project",
        help="Share & sync conversations under a merged project across Codex & Antigravity",
    )
    p_sp.add_argument("target", nargs="?", default=None, help="Project folder path, name, or project_key (defaults to cwd)")
    p_sp.add_argument("--direction", choices=["both", "to_codex", "to_antigravity"], default="both")
    p_sp.add_argument("--limit", type=int, default=20, help="Max recent conversations per app (default 20)")
    p_sp.add_argument("--push-agy", dest="push_agy", action="store_true", default=None, help="Hydrate newly synced Antigravity chats via zero-token live push (default ON)")
    p_sp.add_argument("--no-push-agy", dest="push_agy", action="store_false", help="Skip immediate Sidecar hydration for newly synced Antigravity chats")
    p_sp.add_argument("--project-id", default="", help="Optional explicit Antigravity projectId")
    p_sp.add_argument("--dry-run", action="store_true", help="Preview conversations to sync without mutating anything")
    p_sp.add_argument("--json", action="store_true")

    # auto-sync (hands-free continuous project & session sync)
    p_as = sub.add_parser("auto-sync", help="Enable, disable, inspect, or run hands-free automatic project & session sync")
    p_as.add_argument("action", nargs="?", choices=["on", "off", "status", "run"], default="status")
    p_as.add_argument("--interval", type=float, default=None, help="Sync sweep interval in seconds (default 20)")
    p_as.add_argument("--max-projects", type=int, default=None, help="Max active projects per sweep (default 12)")
    p_as.add_argument("--limit", type=int, default=None, help="Max conversations per project (default 15)")

    # mirror (direct native in-chat mirroring)
    p_mir = sub.add_parser("mirror", help="Mirror peer turns directly into local native Codex/Antigravity chats or configure mirror settings")
    p_mir.add_argument("--shared-id", default=None, help="Specific shared_id to mirror (defaults to all pending local sessions)")
    p_mir.add_argument("--push-agy", action="store_true", help="Also push zero-token mirror card into idle local Antigravity chat via Sidecar")
    p_mir.add_argument("--codex-native", choices=["on", "off"], default=None, help="Persistently enable/disable automatic Codex native rollout mirroring")
    p_mir.add_argument(
        "--agy-live-push",
        choices=["on", "off", "initial_only", "always"],
        default=None,
        help="Configure Antigravity hydration mode: initial_only (0 blue dots on updates), always (live push), or off",
    )

    # serve
    p_srv = sub.add_parser("serve", help="Run the HTTP/SSE Bridge Daemon & Companion Web UI")
    p_srv.add_argument("--host", default=None)
    p_srv.add_argument("--port", type=int, default=None)
    p_srv.add_argument("--open", dest="open_browser", action="store_true")

    # install / uninstall
    p_inst = sub.add_parser("install", help="Install Antigravity plugin and register Codex hooks & MCP")
    p_inst.add_argument("--dev", action="store_true")
    p_inst.add_argument("--antigravity-only", action="store_true")
    p_inst.add_argument("--codex-only", action="store_true")
    p_inst.add_argument("--dry-run", action="store_true")
    p_inst.add_argument("--json", action="store_true")

    p_uinst = sub.add_parser("uninstall", help="Remove Antigravity plugin and Codex hooks/MCP registrations")
    p_uinst.add_argument("--purge", action="store_true")
    p_uinst.add_argument("--dry-run", action="store_true")
    p_uinst.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    config = BridgeConfig()

    if args.cmd == "device":
        if args.dev_cmd == "show":
            _print_json(config.get_device_identity())
        elif args.dev_cmd == "set-name":
            ident = config.set_device_name(args.name)
            # Refresh local peer_devices row
            SyncEngine(config).store.upsert_peer_device(
                device_id=ident["device_id"],
                device_name=ident["device_name"],
                role=config.load_remote_config().mode,
                platform_name=ident["platform"],
            )
            _print_json(ident)
        return 0

    if args.cmd == "remote":
        if args.rem_cmd == "init-hub":
            if args.name:
                config.set_device_name(args.name)
            ident = config.get_device_identity()
            cur = config.load_remote_config()
            token = args.token or cur.sync_token or secrets.token_hex(24)
            cur.mode = "hub"
            cur.hub_host = args.host
            cur.hub_port = args.port
            cur.sync_token = token
            config.save_remote_config(cur)
            print(f"Configured '{ident['device_name']}' as Bridge Hub on {args.host}:{args.port}")
            print("\n1. Start the Hub daemon on this machine (or restart Antigravity Sidecar):")
            print(f"   codex-agy-bridge serve --host {args.host} --port {args.port}")
            print("\n2. Join from your other Mac (Option A — Tailscale / LAN direct):")
            print(f"   codex-agy-bridge remote join http://<THIS_MACHINE_IP>:{args.port} --token {token} --name \"MacBook Pro\"")
            print("\n   Or Option B — Encrypted SSH Tunnel (keep --host 127.0.0.1 on Hub):")
            print(f"   codex-agy-bridge remote tunnel <ssh-alias-to-this-host> --local-port {args.port} --remote-port {args.port}")
            print(f"   codex-agy-bridge remote join http://127.0.0.1:{args.port} --token {token} --ssh <ssh-alias-to-this-host>")
            return 0

        if args.rem_cmd == "join":
            if args.name:
                config.set_device_name(args.name)
            cur = config.load_remote_config()
            cur.mode = "spoke"
            cur.hub_url = args.hub_url.rstrip("/")
            cur.sync_token = args.token
            cur.ssh_host = args.ssh_host
            cur.offline_lock_policy = args.offline_policy
            config.save_remote_config(cur)
            eng = SyncEngine(config)
            sync_res = eng.remote.sync_once()
            _print_json({"ok": True, "device": eng.store.device, "remote": cur.to_dict(), "initial_sync": sync_res})
            return 0

        if args.rem_cmd == "folder":
            cur = config.load_remote_config()
            cur.sync_dir = os.path.abspath(os.path.expanduser(args.path))
            config.save_remote_config(cur)
            eng = SyncEngine(config)
            sync_res = eng.remote.sync_once()
            _print_json({"ok": True, "sync_dir": cur.sync_dir, "initial_sync": sync_res})
            return 0

        if args.rem_cmd == "status":
            eng = SyncEngine(config)
            st = eng.remote.status()
            if args.json:
                _print_json(st)
            else:
                print(f"Device : {st['device']['device_name']} ({short_id(st['device']['device_id'])})")
                print(f"Mode   : {st['mode']} | Lamport: {st['lamport_clock']}")
                if st["hub_url"]:
                    print(f"Hub URL: {st['hub_url']} (offline_policy={st['offline_lock_policy']})")
                if st["hub_listen"]:
                    print(f"Hub Bind: {st['hub_listen']}")
                if st["sync_dir"]:
                    print(f"Folder : {st['sync_dir']}")
                print("Devices:")
                for d in st["peer_devices"]:
                    tag = "LOCAL" if d["is_local"] else ("ONLINE" if d["online"] else "OFFLINE")
                    print(f"  - [{tag}] {d['device_name']} ({d['role']}, #{short_id(d['device_id'])})")
            return 0

        if args.rem_cmd == "sync":
            daemon_res = DaemonClient(config).request("POST", "/api/sync/now", body={}, timeout=10.0)
            if daemon_res:
                res = daemon_res
            else:
                eng = SyncEngine(config)
                res = eng.remote.sync_once()
                res["mirror"] = eng.mirror_all_pending_local_peers()
            _print_json(res)
            return 0 if res.get("ok") else 1

        if args.rem_cmd == "tunnel":
            cmd = [
                "ssh",
                "-N",
                "-o",
                "ServerAliveInterval=30",
                "-o",
                "ExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{args.local_port}:127.0.0.1:{args.remote_port}",
                args.ssh_host,
            ]
            print(f"Opening SSH tunnel: {' '.join(cmd)}")
            return subprocess.call(cmd)

        if args.rem_cmd == "disable":
            config.save_remote_config(RemoteSyncConfig())
            print("Cross-device sync disabled; returned to local standalone mode.")
            return 0

    if args.cmd == "doctor":
        compact_res = None
        if getattr(args, "compact", False):
            compact_res = DaemonClient(config).request("POST", "/api/compact", body={}, timeout=15.0)
            if not compact_res:
                eng_c = SyncEngine(config)
                db_c = eng_c.store.compact_database()
                locks_c = eng_c.locks.cleanup_stale_lock_files()
                compact_res = {"ok": True, **db_c, "stale_locks_removed": locks_c}
        res = run_doctor(config)
        if compact_res is not None:
            res["compaction"] = compact_res
        res["device"] = config.get_device_identity()
        res["remote"] = {
            "mode": config.load_remote_config().mode,
            "hub_url": config.load_remote_config().hub_url,
            "sync_dir": config.load_remote_config().sync_dir,
        }
        if args.json:
            _print_json(res)
        else:
            print(f"{APP_NAME} v{res['version']} (Python {res['python']})")
            print(f"  Device      : {res['device']['device_name']} ({short_id(res['device']['device_id'])}) | sync={res['remote']['mode']}")
            print(f"  Bridge Home : {res['bridge_home']} (db={res['db_exists']})")
            print(f"  UI Bundle   : {res['ui_bundle'] or 'MISSING'}")
            print(f"  Codex       : bin={res['codex']['binary']} | state_db={res['codex']['state_db_readable']} | hooks={res['codex']['hooks_registered']} | mcp={res['codex']['mcp_registered']}")
            print(f"  Antigravity : agentapi={res['antigravity']['agentapi']} | summaries_db={res['antigravity']['summaries_db_readable']} | plugin={res['antigravity']['plugin_installed']}")
            print(f"  Native Sync : codex_rollout={'ON' if config.mirror_codex_native else 'OFF'} | agy_in_chat=ON (live_push={config.agy_live_push_mode}) | auto_sync={'ON' if config.auto_sync_enabled else 'OFF'}")
            d = res["daemon"]
            fp_s = f" (fp={(d['info'] or {}).get('code_fingerprint')})" if (d.get("info") or {}).get("code_fingerprint") else ""
            print(f"  Daemon      : {'ONLINE ' + str((d['info'] or {}).get('port')) + fp_s if d['online'] else 'offline (hooks use direct SQLite fallback)'}")
            if compact_res:
                saved_kb = (int(compact_res.get("saved_bytes") or 0)) / 1024.0
                after_kb = (int(compact_res.get("bytes_after") or 0)) / 1024.0
                evicted = int(compact_res.get("evicted_duplicate_event_bodies") or 0)
                print(
                    f"  Compaction  : db={after_kb:.1f} KB (saved {saved_kb:.1f} KB, evicted_dup_bodies={evicted}) | "
                    f"seq={compact_res.get('sqlite_seq_before')}->{compact_res.get('sqlite_seq_after')} | "
                    f"stale_locks_removed={compact_res.get('stale_locks_removed', 0)}"
                )
        return 0

    if args.cmd == "install":
        out: dict = {"ok": True}
        install_root = repo_root()
        if not args.codex_only:
            out["antigravity"] = install_antigravity_plugin(
                config, source_root=install_root, dev_symlink=args.dev, dry_run=args.dry_run
            )
            if not args.dev and not args.dry_run:
                install_root = config.agy_config_home / "plugins" / APP_NAME
        if not args.antigravity_only:
            out["codex"] = install_codex_integration(
                config, install_root=install_root, dry_run=args.dry_run
            )
        _print_json(out)
        return 0

    if args.cmd == "uninstall":
        out = uninstall_all(config, purge_data=args.purge, dry_run=args.dry_run)
        _print_json(out)
        return 0

    if args.cmd == "serve":
        daemon = BridgeDaemon(config=config, host=args.host, port=args.port)
        if args.open_browser:
            port = daemon.start_background()
            url = f"http://127.0.0.1:{port}/"
            print(f"Serving Session Bridge Console at {url} (bind={daemon.host}:{port})")
            webbrowser.open(url)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                daemon.stop()
        else:
            daemon.serve_forever()
        return 0

    engine = SyncEngine(config)

    if args.cmd == "harnesses":
        specs = engine.harnesses.list_specs()
        errs = engine.harnesses.plugin_errors
        if args.json:
            _print_json({"ok": True, "harnesses": specs, "plugin_errors": errs})
            return 0
        print(f"Registered agent harnesses ({len(specs)}):")
        for sp in specs:
            caps = [k for k, v in (sp.get("capabilities") or {}).items() if v]
            print(f"  {sp.get('glyph', '◈')} {sp['kind']:<14} | {sp['display_name']} [{sp['short_tag']}] | caps={','.join(caps)}")
        for err in errs:
            print(f"  ! plugin error ({err.get('file')}): {err.get('error')}")
        return 0

    if args.cmd == "list":
        data = engine.list_unified_sessions(
            workspace_path=args.workspace, query=args.query, limit=args.limit
        )
        if args.json:
            _print_json(data)
            return 0
        s = data["summary"]
        print(
            f"Device: {engine.store.device['device_name']} ({data['remote']['mode']}) | "
            f"Shared: {s['shared_count']} (locked: {s['locked_count']}) | "
            f"Codex: {s['codex_count']} | Antigravity: {s['antigravity_count']} | Devices: {s['device_count']}\n"
        )
        if data["shared_sessions"]:
            print("== Shared Sessions ==")
            for item in data["shared_sessions"]:
                linfo = item["lock"]
                if linfo.get("locked") and linfo.get("lease"):
                    dev = linfo["lease"].get("holder_device_name") or ""
                    lstr = f"🔒 {linfo['lease']['holder_app']}{'@' + dev if dev else ''}#{short_id(linfo['lease']['holder_native_id'])}"
                else:
                    lstr = "IDLE"
                peers = " ⇄ ".join(
                    f"{b['app_kind']}{'@' + b['device_name'] if b.get('device_name') else ''}#{short_id(b['native_id'])}({'↻' + str(b['unsynced_peer_events']) if b['sync_state'] == 'behind' else '✓'})"
                    for b in item["bindings"]
                )
                badge = item.get("origin_badge") or "⇄"
                print(f"  [{lstr}] {badge} {item['title']} ({short_id(item['shared_id'])}) | {peers}")
        print("\n== Recent Codex Threads ==")
        for t in data["codex_threads"][:10]:
            flag = f"⇄ {short_id(t['shared_id'])}" if t.get("shared_id") else "○"
            print(f"  {flag} {t['native_id']} | {t['title'][:65]} ({t['model'] or 'codex'})")
        print("\n== Recent Antigravity Conversations ==")
        for c in data["antigravity_conversations"][:10]:
            flag = f"⇄ {short_id(c['shared_id'])}" if c.get("shared_id") else "○"
            print(f"  {flag} {c['native_id']} | {c['title'][:65]}")
        return 0

    if args.cmd == "bind":
        extra_map: dict = {}
        for pair in getattr(args, "extra_harnesses", []) or []:
            if ":" not in pair:
                print(f"Error: --harness expects KIND:ID, got '{pair}'", file=sys.stderr)
                return 1
            hk, hid = pair.split(":", 1)
            extra_map[hk.strip().lower()] = hid.strip()
        res = engine.bind_sessions(
            codex_thread_id=args.codex_id,
            agy_conversation_id=args.agy_id,
            shared_id=args.shared_id,
            title=args.title,
            workspace_path=args.workspace,
            extra_bindings=extra_map or None,
        )
        if args.json:
            _print_json(res)
        else:
            print(f"Bound shared_id={res['shared_id']} ({res['title']}), harvested {res['harvested_events']} events.")
        return 0

    if args.cmd == "unbind":
        ok = engine.store.unbind_native_session(args.app, args.id)
        print("Unbound." if ok else "Binding not found.")
        return 0 if ok else 1

    if args.cmd == "timeline":
        data = engine.read_timeline(
            shared_id=args.shared_id,
            app_kind=args.app,
            native_id=args.id,
            limit=args.limit,
        )
        if args.json:
            _print_json(data)
            return 0 if data.get("ok") else 1
        if not data.get("ok"):
            print(f"Error: {data.get('error')}", file=sys.stderr)
            return 1
        for ev in data.get("events", []):
            hdr = format_origin_header(ev)
            print(f"\n--- seq #{ev['seq']} [{ev['role'].upper()}] {hdr} ---")
            print(ev["content_md"][:800])
        return 0

    if args.cmd == "lock":
        if args.action == "inspect":
            res = engine.locks.inspect_lock(args.shared_id)
        elif args.action in ("acquire", "steal"):
            res = engine.locks.acquire(
                shared_id=args.shared_id,
                holder_app=args.app,
                holder_native_id=args.id,
                force_steal=(args.action == "steal"),
            ).to_dict()
        else:
            res = {"released": engine.locks.release(args.shared_id, force=True)}
        _print_json(res)
        return 0

    if args.cmd == "queue":
        item = engine.store.enqueue_message(args.shared_id, args.target, args.message)
        _print_json(item)
        return 0

    if args.cmd == "projects":
        daemon_res = DaemonClient(config).request("GET", f"/api/projects?limit={args.limit}", timeout=4.0)
        projs = (daemon_res or {}).get("projects") if daemon_res else engine.list_projects(limit=args.limit)
        if args.json:
            _print_json({"ok": True, "projects": projs})
            return 0
        print(f"Detected {len(projs)} merged project(s):")
        for p in projs:
            badge = p.get("origin_badge") or "⇄"
            if p.get("names_differ"):
                title_line = f"{badge} Codex: {p.get('codex_name')} | AGY: {p.get('agy_name')}"
            else:
                title_line = f"{badge} {p.get('display_name') or p.get('name')}"
            print(
                f"  - {title_line} | shared={p['shared_count']} "
                f"Codex={p['codex_count']}(+{p['codex_unbound']}) "
                f"AGY={p['antigravity_count']}(+{p['antigravity_unbound']})"
            )
            roots = p.get("workspace_paths") or ([p["workspace_path"]] if p.get("workspace_path") else [])
            for r in roots[:3]:
                print(f"    root: {r}")
            if len(roots) > 3:
                print(f"    ... (+{len(roots) - 3} more roots)")
        return 0

    if args.cmd == "sync-project":
        raw_target = args.target or os.getcwd()
        is_path = os.path.sep in raw_target or raw_target.startswith(("~", "."))
        req_body: dict = {
            "workspace_path": raw_target if is_path else "",
            "project_key": "" if is_path else raw_target,
            "direction": args.direction,
            "limit": args.limit,
            "dry_run": args.dry_run,
            "project_id": args.project_id,
        }
        if args.push_agy is not None:
            req_body["push_agy"] = args.push_agy
        daemon_res = DaemonClient(config).request("POST", "/api/sync_project", body=req_body, timeout=90.0)
        res = daemon_res or engine.sync_project(**req_body)
        if args.json or args.dry_run:
            _print_json(res)
        else:
            sm = res.get("summary") or {}
            print(
                f"Project synced: {res.get('workspace_path')}\n"
                f"  [AGY]   -> Codex       : {sm.get('to_codex', 0)}\n"
                f"  [Codex] -> Antigravity : {sm.get('to_antigravity', 0)}\n"
                f"  [Codex·AGY] refreshed  : {sm.get('refreshed', 0)}\n"
                f"  Errors                 : {sm.get('errors', 0)}"
            )
            for item in res.get("synced_to_codex") or []:
                print(f"    + {item['title']} (codex #{short_id(item['codex_id'])}, {item['events']} events)")
            for item in res.get("synced_to_antigravity") or []:
                print(f"    + {item['title']} (agy #{short_id(item['agy_id'])}, {item['events']} events)")
            for err in res.get("errors") or []:
                print(f"    ! error ({err.get('step')}): {err.get('error')}")
        return 0 if res.get("ok") else 1

    if args.cmd == "auto-sync":
        if args.action == "status":
            daemon_res = DaemonClient(config).request("GET", "/api/auto_sync", timeout=3.0)
            st = daemon_res or {"ok": True, **engine.get_auto_sync_status()}
            _print_json(st)
            return 0
        if args.action == "run":
            daemon_res = DaemonClient(config).request("POST", "/api/auto_sync", body={"run_now": True}, timeout=15.0)
            res = daemon_res or engine.run_auto_sync_pass(max_projects=args.max_projects, max_per_project=args.limit)
            _print_json(res)
            return 0 if res.get("ok") else 1
        enabled = args.action == "on"
        payload: dict = {"enabled": enabled, "run_now": enabled}
        if args.interval is not None:
            payload["interval_sec"] = args.interval
        if args.max_projects is not None:
            payload["max_projects"] = args.max_projects
        if args.limit is not None:
            payload["max_per_project"] = args.limit
        daemon_res = DaemonClient(config).request("POST", "/api/auto_sync", body=payload, timeout=15.0)
        if daemon_res:
            res = daemon_res
        else:
            st = engine.configure_auto_sync(
                enabled=enabled,
                interval_sec=args.interval,
                max_projects=args.max_projects,
                max_per_project=args.limit,
            )
            res = {"ok": True, **st}
        _print_json(res)
        return 0

    if args.cmd == "mirror":
        if args.codex_native is not None or args.agy_live_push is not None:
            cur = config.load_remote_config()
            if args.codex_native is not None:
                cur.mirror_codex_native = args.codex_native == "on"
            if args.agy_live_push is not None:
                if args.agy_live_push == "off":
                    cur.agy_live_push_mode = "off"
                    cur.agy_live_push = False
                elif args.agy_live_push in ("always", "on"):
                    cur.agy_live_push_mode = "always"
                    cur.agy_live_push = True
                else:
                    cur.agy_live_push_mode = "initial_only"
                    cur.agy_live_push = True
            config.save_remote_config(cur)
            _print_json(
                {
                    "ok": True,
                    "mirror_codex_native": cur.mirror_codex_native,
                    "agy_live_push": cur.agy_live_push,
                    "agy_live_push_mode": cur.agy_live_push_mode,
                }
            )
            return 0

        mirror_body: dict = {"shared_id": args.shared_id}
        force_agy: Optional[bool] = True if args.push_agy else None
        if force_agy is not None:
            mirror_body["force_agy_push"] = force_agy
        daemon_res = DaemonClient(config).request(
            "POST",
            "/api/mirror",
            body=mirror_body,
            timeout=60.0,
        )
        if daemon_res:
            res = daemon_res
        elif args.shared_id:
            res = engine.mirror_to_local_peers(args.shared_id, force_agy_push=force_agy)
        else:
            res = engine.mirror_all_pending_local_peers(force_agy_push=force_agy)
        _print_json(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "handoff":
        daemon_res = DaemonClient(config).request(
            "POST",
            "/api/handoff",
            body={
                "target_app": args.target,
                "shared_id": args.shared_id,
                "source_app": args.from_app,
                "source_native_id": args.from_id,
                "prompt": args.prompt,
                "workspace_path": args.workspace,
                "force_steal": args.steal,
                "auto_resume": args.resume,
            },
            timeout=25.0,
        )
        res = daemon_res or engine.handoff(
            target_app=args.target,
            shared_id=args.shared_id,
            source_app=args.from_app,
            source_native_id=args.from_id,
            prompt=args.prompt,
            workspace_path=args.workspace,
            force_steal=args.steal,
            auto_resume=args.resume,
        )
        _print_json(res)
        return 0 if res.get("ok") else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
