"""Codex local storage reader, native writer-lock detector, and app-server RPC client."""

from __future__ import annotations

import datetime
import errno
import fcntl
import json
import os
import select
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import APP_CODEX, __version__
from .config import BridgeConfig, normalize_workspace_path
from .security import has_bridge_marker, redact_secrets, strip_nul_and_surrogates


def _iso_to_ms(value: Optional[str]) -> int:
    if not value:
        return 0
    try:
        s = value.replace("Z", "+00:00")
        return int(datetime.datetime.fromisoformat(s).timestamp() * 1000)
    except (ValueError, TypeError):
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


class CodexAdapter:
    """Interfaces with Codex local databases, rollouts, locks, and app-server RPC."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config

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
            if workspace_path:
                norm = normalize_workspace_path(workspace_path)
                clauses.append("cwd = ?")
                params.append(norm)
            if query:
                like = f"%{query}%"
                clauses.append("(title LIKE ? OR preview LIKE ? OR name LIKE ? OR id LIKE ?)")
                params.extend([like, like, like, like])
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(int(limit))
            rows = conn.execute(
                f"""
                SELECT id, rollout_path, created_at, updated_at, created_at_ms, updated_at_ms,
                       source, thread_source, originator, model_provider, model, cwd,
                       title, name, preview, first_user_message, archived, history_mode, tokens_used
                  FROM threads
                  {where}
                 ORDER BY COALESCE(updated_at_ms, updated_at * 1000) DESC
                 LIMIT ?
                """,
                params,
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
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
                        "workspace_path": normalize_workspace_path(r["cwd"]),
                        "originator": r["originator"] or r["source"] or "Codex",
                        "source": r["source"] or "",
                        "model": r["model"] or "",
                        "rollout_path": r["rollout_path"] or "",
                        "archived": bool(r["archived"]),
                        "created_at_ms": created_ms,
                        "updated_at_ms": updated_ms,
                        "native_active": bool(self.is_thread_writer_locked(tid)),
                    }
                )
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
        meta = self.get_thread_meta(thread_id)
        origin_client = (meta or {}).get("originator") or "Codex"
        model = (meta or {}).get("model") or ""
        rollout_path = (meta or {}).get("rollout_path") or ""

        events = self._read_from_history_db(thread_id, origin_client, model, limit)
        if events:
            return events
        if rollout_path and os.path.isfile(rollout_path):
            return self._read_from_rollout_file(thread_id, Path(rollout_path), origin_client, model, limit)
        # Try scanning sessions dir by thread_id suffix
        sessions_dir = self.config.codex_home / "sessions"
        if sessions_dir.is_dir():
            for match in sessions_dir.rglob(f"*{thread_id}.jsonl"):
                return self._read_from_rollout_file(thread_id, match, origin_client, model, limit)
        return []

    def _read_from_history_db(
        self,
        thread_id: str,
        origin_client: str,
        model: str,
        limit: int,
    ) -> List[Dict[str, Any]]:
        conn = _open_ro_sqlite(self.config.codex_history_db)
        if conn is None:
            return []
        try:
            rows = conn.execute(
                """
                SELECT turn_id, item_id, rollout_ordinal, created_at_ms, item_type, item_json
                  FROM thread_items
                 WHERE thread_id = ?
                 ORDER BY rollout_ordinal ASC
                """,
                (thread_id,),
            ).fetchall()
            if not rows:
                return []

            events: List[Dict[str, Any]] = []
            tool_buf: List[str] = []
            files_buf: List[str] = []
            last_tool_turn = ""
            last_tool_ts = 0
            last_tool_ord = 0

            def flush_tools() -> None:
                nonlocal tool_buf, files_buf
                if not tool_buf and not files_buf:
                    return
                summary_lines = tool_buf[:12]
                if len(tool_buf) > 12:
                    summary_lines.append(f"... (+{len(tool_buf) - 12} more tool calls)")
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

            for r in rows:
                itype = str(r["item_type"] or "")
                turn_id = str(r["turn_id"] or "")
                item_id = str(r["item_id"] or "")
                ordinal = int(r["rollout_ordinal"] or 0)
                ts_ms = int(r["created_at_ms"] or 0)
                try:
                    payload = json.loads(r["item_json"])
                except json.JSONDecodeError:
                    continue

                if itype == "userMessage":
                    flush_tools()
                    text = self._extract_codex_user_text(payload)
                    if not text or has_bridge_marker(text):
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
                    flush_tools()
                    text = str(payload.get("text") or "").strip()
                    if not text or has_bridge_marker(text):
                        continue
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
                    cmd = str(payload.get("command") or "").strip()
                    ec = payload.get("exitCode")
                    status = payload.get("status") or ""
                    label = f"$ {cmd[:140]}" + (f" (exit={ec})" if ec is not None else f" ({status})")
                    tool_buf.append(label)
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
                                tool_buf.append(f"edit: {p}")
                    last_tool_turn = turn_id
                    last_tool_ts = ts_ms
                    last_tool_ord = ordinal
                elif itype == "mcpToolCall":
                    srv = payload.get("server") or ""
                    tool = payload.get("tool") or ""
                    if srv != "codex_agy_bridge":
                        tool_buf.append(f"mcp:{srv}/{tool}")
                        last_tool_turn = turn_id
                        last_tool_ts = ts_ms
                        last_tool_ord = ordinal

            flush_tools()
            return events[-limit:]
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
                    etype = obj.get("type")
                    payload = obj.get("payload") or {}
                    if etype == "turn_context" and isinstance(payload, dict):
                        if payload.get("model"):
                            current_model = str(payload["model"])
                    elif etype == "response_item" and isinstance(payload, dict):
                        ptype = payload.get("type")
                        if ptype == "message":
                            role = payload.get("role")
                            if role not in ("user", "assistant"):
                                continue
                            text = self._extract_responses_api_text(payload.get("content"))
                            if not text or has_bridge_marker(text):
                                continue
                            # Skip Codex injected environment_context / system wrapper blocks
                            if text.startswith("<environment_context>") or text.startswith("<permissions"):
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
        timeout_sec: float = 15.0,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Execute a short sequence of JSON-RPC requests against codex app-server --stdio."""
        if not self.config.codex_bin:
            return [], "codex binary not found in PATH or ~/.local/bin"

        self.config.codex_home.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.config.codex_home)
        proc = subprocess.Popen(
            [self.config.codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )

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
                if msg.get("id") == req_id:
                    return msg
            return None

        results: List[Dict[str, Any]] = []
        deadline = time.time() + timeout_sec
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
            init_resp = recv_id(1, deadline)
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
                send({"id": req_id, "method": method, "params": params})
                resp = recv_id(req_id, deadline)
                if resp is None:
                    return results, f"timeout waiting for {method}"
                results.append(resp)
                if "error" in resp:
                    return results, f"{method} error: {resp['error']}"
                req_id += 1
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
                except Exception:
                    pass

    def create_thread_with_context(
        self,
        cwd: str,
        title: str = "",
        initial_context_text: str = "",
        first_prompt: str = "",
    ) -> Dict[str, Any]:
        """Create a persistent Codex thread (source='vscode') with optional injected context in one RPC session."""
        if not self.config.codex_bin:
            return {"ok": False, "error": "codex binary not found in PATH or ~/.local/bin"}

        self.config.codex_home.mkdir(parents=True, exist_ok=True)
        norm_cwd = normalize_workspace_path(cwd) or os.getcwd()
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.config.codex_home)
        proc = subprocess.Popen(
            [self.config.codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )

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
                if msg.get("id") == req_id:
                    return msg
            return None

        deadline = time.time() + 20.0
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

            send({"id": 2, "method": "thread/start", "params": {"ephemeral": False, "cwd": norm_cwd}})
            r2 = recv_id(2, deadline)
            if not r2 or "error" in r2:
                return {"ok": False, "error": f"thread/start failed: {r2}"}

            thread = (r2.get("result") or {}).get("thread") or {}
            thread_id = str(thread.get("id") or "")
            if not thread_id:
                return {"ok": False, "error": "Codex app-server returned empty thread id"}

            warnings: List[str] = []
            req_id = 3
            if title:
                send({"id": req_id, "method": "thread/name/set", "params": {"threadId": thread_id, "name": title[:140]}})
                rn = recv_id(req_id, deadline)
                if not rn or "error" in rn:
                    warnings.append(f"thread/name/set: {rn}")
                req_id += 1

            if initial_context_text:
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

            if first_prompt:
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

            # Brief flush pause so rollout JSONL reaches disk before terminating
            time.sleep(0.25)
            out: Dict[str, Any] = {
                "ok": True,
                "thread_id": thread_id,
                "source": thread.get("source", "vscode"),
                "cwd": norm_cwd,
            }
            if warnings:
                out["warnings"] = warnings
            return out
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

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
