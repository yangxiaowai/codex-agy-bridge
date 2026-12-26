# Architecture Deep Dive

## 1. Why Federated Paired Sessions Instead of Mutating Native Stores?

Codex (`codex app-server`) and Antigravity (`language_server`) maintain fundamentally incompatible native persistence engines:

- **Antigravity** persists trajectories in `~/.gemini/antigravity/conversations/<uuid>.db` as private binary protobuf blobs (`steps.step_payload`), indexed by `conversation_summaries.db` and mirrored as human-readable JSONL under `~/.gemini/antigravity/brain/<uuid>/.system_generated/logs/transcript.jsonl`. Writing directly into `.db` risks corrupting active language-server caches or breaking across upgrades.
- **Codex** persists paginated UI history in `~/.codex/thread_history_1.sqlite` projected from append-only `sessions/YYYY/MM/DD/rollout-*.jsonl` files via `thread_history_projection_state`. External SQLite writes desynchronize the byte-offset projector.

`codex-agy-bridge` keeps both native stores **strictly read-only** (using SQLite URI `mode=ro` + JSONL readers) and uses only documented/protocol write paths:
- **Codex writes**: `codex app-server` JSON-RPC 2.0 (`thread/start`, `thread/name/set`, `thread/inject_items`, `turn/start`), `codex queue`, and `~/.codex/hooks.json` (`UserPromptSubmit` `additionalContext` & `decision: "block"`).
- **Antigravity writes**: `ConversationService` (`CreateConversation`, `UpdateConversation`), `agentapi send-message --as-user` (from the Sidecar), `hooks.json` (`PreInvocation` `injectSteps` with `metadata.user_markdown` & `terminationBehavior: "terminate"`), and MCP App `app.sendMessage()` / `app.updateModelContext()`.

## 2. Sidecar Host Pattern (Solving Antigravity Env Isolation)

In Antigravity App, plugin MCP servers and lifecycle hooks do **not** inherit `ANTIGRAVITY_LS_ADDRESS` or `ANTIGRAVITY_CSRF_TOKEN`, whereas bundled **Sidecars** (`sidecars/bridge-daemon/sidecar.json`) do.

Therefore:
1. `bridge-daemon` runs inside the Antigravity Sidecar, binding exclusively to `127.0.0.1` with a random 192-bit bearer token stored in `~/.codex-agy-bridge/runtime.json` (`0600`) and Host-header DNS-rebinding checks.
2. Hooks and the MCP server route requests to `bridge-daemon` when alive (gaining `ConversationService`, `agentapi`, and live SSE push updates) and transparently fall back to direct local SQLite WAL + `fcntl.flock` when the Sidecar is offline.

## 3. Lock State Machine & Anti-Orphan Recovery

1. Acquiring a lease takes a short-lived OS `fcntl.flock` on `~/.codex-agy-bridge/locks/<shared_id>.lock` and runs an atomic SQLite `BEGIN IMMEDIATE` transition on `session_leases`.
2. Re-entrant acquisitions by the same `(holder_app, holder_native_id)` refresh `heartbeat_at_ms`.
3. Before rejecting a peer with a lock conflict, `LeaseLockManager` checks three staleness signals:
   - `now - heartbeat_at_ms > ttl_ms` (default 5 min)
   - Passive native probe: Codex `thread-writer-locks/<id>.lock` unlocked (`LOCK_SH | LOCK_NB` succeeds) or Antigravity `GetConversation` reports `RUN_STATE_IDLE`
   - Tracked process PID exited (when `holder_pid > 0`)
4. Antigravity's `PreInvocation` fires on every tool round within a single turn (`invocationNum = 0, 1, 2...`). `hooks_agy.py` strictly gates lock acquisition & delta injection on `invocationNum == 0` and only refreshes the lease heartbeat on `invocationNum > 0`.

## 4. Security Framing & Anti-Echo

- Every injected delta starts with `<!-- codex-agy-bridge:sync shared_id=... seq=A..B -->`. Harvesters skip any message matching this marker so peer summaries never bounce back.
- Tool logs and peer transcripts are enclosed inside `<peer_history_data>...</peer_history_data>` with secret redaction, backtick/tag escaping, and explicit read-only peer framing rules in `rules/AGENTS.md`.

## 5. Multi-Device Replication & Distributed Locking (MBP ⇄ Mac mini)

- **Lamport Logical Clock + Local Delivery Watermark**: Every event carries a globally unique `event_id`, idempotent `(shared_id, dedup_key)`, `origin_device_id`/`origin_device_name`, Git `(git_branch, git_sha)`, and `lamport_ts`. Local SQLite `seq` remains each machine's monotonic ingestion watermark, so late-arriving cross-device events always receive a higher local `seq > binding.synced_seq` and are guaranteed to be injected into the local model on the next turn.
- **Cross-Path Repository Matching**: Different machines frequently check out the same repository at different paths (e.g., `/Users/mbp/work/app` vs `/Volumes/SSD/app`). `detect_git_context()` normalizes `remote.origin.url` (SSH/HTTPS, case-insensitive) into a portable `repo_fingerprint`.
- **Two Transports**:
  1. **Hub-Spoke (`mode="hub"` / `"spoke"`)**: Spoke hooks and lock controls delegate directly to the Hub's `/api/sync/lock/*` endpoints with a shared Bearer `sync_token` over Tailscale, LAN, or an encrypted SSH tunnel (`ssh -N -L`), providing strict real-time cross-device mutual exclusion. Local PID and native-runtime probes are strictly scoped to `holder_device_id == local_device_id` so a machine never misjudges a remote machine's process state.
  2. **Append-Only Folder Sync (`sync_dir`)**: Designed for iCloud Drive / Syncthing / Dropbox. Each machine appends strictly to its own `devices/<device_id>.events.jsonl` and publishes atomic `devices/<device_id>.meta.json` and `locks/<shared_id>.lease.json`. `.sqlite` files are never placed in synced folders.

