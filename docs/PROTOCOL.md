# Session Bridge Protocol Specification (v2)

This document defines the wire formats, synchronization invariants, distributed locking rules, and security boundaries implemented by **`codex-agy-bridge`**.

---

## 1. Core Data Contracts

### 1.1 `SharedSession`
A logical cross-software, cross-device conversation container.

| Field | Type | Description |
| :--- | :--- | :--- |
| `shared_id` | `UUID string` | Globally unique session identifier |
| `title` | `string` | Human-visible session title |
| `workspace_path` | `string` | Normalized local workspace path where first created |
| `repo_fingerprint` | `string` | Portable Git identity (lowercased `host/org/repo` or `git-root:<sha16>`) used to match checkouts at different paths across machines |
| `git_branch` | `string` | Last observed Git branch name |
| `latest_seq` | `int` | Node-local monotonic ingestion watermark |
| `lamport_clock` | `int` | Causal Lamport clock across all participating devices |

### 1.2 `SessionBinding`
Maps a native runtime thread/conversation on a specific device to a `SharedSession`.

| Field | Type | Description |
| :--- | :--- | :--- |
| `shared_id` | `UUID string` | Owning shared session |
| `app_kind` | `"codex" \| "antigravity"` | Runtime identifier |
| `native_id` | `string` | Codex `thread_id` or Antigravity `conversation_id` |
| `device_id` / `device_name` | `string` | Machine identity (`~/.codex-agy-bridge/device.json`) |
| `synced_seq` | `int` | **Strictly local** delivery watermark; never overwritten by remote snapshots |
| `harvested_cursor` | `string` | Last harvested native `dedup_key` |

### 1.3 `SharedEvent`
Immutable, idempotently deduplicated event record (`UNIQUE(shared_id, dedup_key)`).

| Field | Type | Description |
| :--- | :--- | :--- |
| `seq` | `int` | Local SQLite `AUTOINCREMENT` ingestion order (drives local `synced_seq` delivery) |
| `event_id` | `UUID string` | Globally unique event identifier |
| `dedup_key` | `string` | Deterministic native origin key (e.g. `codex:<tid>:<item_id>`, `agy:<cid>:step:<idx>`) |
| `origin_app` | `"codex" \| "antigravity"` | Originating software |
| `origin_native_id` | `string` | Originating thread/conversation ID |
| `origin_client` | `string` | Originating surface (e.g. `Codex Desktop`, `Antigravity App`, `codex_exec`) |
| `origin_device_id` / `origin_device_name` | `string` | Originating machine identity |
| `model` | `string` | Model identifier (e.g. `gpt-6.3-astra`, `gemini-4-neon`) |
| `role` | `"user" \| "assistant" \| "tool_summary"` | Normalized semantic role |
| `content_md` | `string` | Secret-redacted, NUL-free Markdown payload |
| `changed_files` | `string[]` | Paths modified during the step/turn |
| `git_branch` / `git_sha` | `string` | Git branch & short HEAD SHA observed on the authoring machine |
| `lamport_ts` | `int` | Logical causal timestamp |
| `created_at_ms` | `int` | Wall-clock timestamp in UTC milliseconds |

---

## 2. Dual-Clock Delivery Invariant

Cross-device systems suffer from clock skew and offline reconnects. `codex-agy-bridge` separates **display ordering** from **delivery tracking**:

1. **Human Timeline Order**: Sorted by `(created_at_ms ASC, lamport_ts ASC, seq ASC)`.
2. **Peer Delivery Watermark**: Every newly inserted event — whether harvested locally or replicated from a remote machine that was offline for hours — receives a **fresh, strictly higher local `seq`**. Because `binding.synced_seq` tracks local `seq` and is never overwritten by remote metadata, **no late-arriving cross-device event is ever skipped**.

---

## 3. Exclusive Write Lease Protocol

To prevent simultaneous overlapping turns across apps or devices (inspired by Codex's `~/.codex/thread-writer-locks/<id>.lock`):

1. **Acquisition**: Guarded by an OS `fcntl.flock` mutex (`~/.codex-agy-bridge/locks/<shared_id>.lock`) + atomic SQLite `BEGIN IMMEDIATE` transaction.
2. **Hub Delegation**: In `spoke` mode, `acquire`, `heartbeat`, `release`, and `inspect` delegate directly to the authoritative Hub (`/api/sync/lock/*`). If the Hub is unreachable, behavior follows `offline_lock_policy` (`local_fallback` or `fail_closed`).
3. **Hard Enforcement via Lifecycle Hooks**:
   - **Antigravity `PreInvocation` (`invocationNum == 0`)**: On conflict, emits `{"injectSteps": [{"errorMessage": {"userMessage": "🔒 ..."}}], "terminationBehavior": "terminate"}`. On `invocationNum > 0`, refreshes heartbeat only.
   - **Codex `UserPromptSubmit`**: On conflict, emits `{"decision": "block", "reason": "🔒 ..."}`.
4. **Anti-Orphan Staleness Recovery**:
   - **TTL Expiry**: Reclaimed if `now_ms - heartbeat_at_ms > ttl_ms` (default `300000` ms).
   - **Local-Scoped Probes**: Only when `holder_device_id == local_device_id` and past `probe_grace_ms` (15 s): checks Codex `thread-writer-locks/<id>.lock` (`LOCK_SH | LOCK_NB`), Antigravity `ConversationService/GetConversation` (`runState`), and tracked local PID liveness. Remote device PIDs are never probed locally.

---

## 4. Sync Transports

### 4.1 Hub-Spoke HTTP API
Authenticated via `Authorization: Bearer <sync_token>` (stored `0600` in `~/.codex-agy-bridge/remote.json`).

| Method & Route | Purpose |
| :--- | :--- |
| `POST /api/sync/register` | Upsert Spoke machine into `peer_devices` |
| `POST /api/sync/push` | Idempotently merge Spoke `SyncEnvelope` snapshot into Hub |
| `GET /api/sync/pull?since_lamport=N` | Fetch Hub snapshot (`sessions`, `bindings`, `events`, `leases`, `devices`) above Lamport `N` |
| `POST /api/sync/lock/acquire` | Acquire/refresh/steal authoritative Hub write lease |
| `POST /api/sync/lock/heartbeat` | Extend Hub lease TTL |
| `POST /api/sync/lock/release` | Release Hub lease |
| `GET /api/sync/lock/inspect?shared_id=...` | Inspect effective Hub lock state |

### 4.2 Append-Only Folder Sync (iCloud Drive / Syncthing / Dropbox)
SQLite databases are **never** written into synced folders. Instead, each machine exclusively writes its own files:

```text
<sync_dir>/
├── devices/
│   ├── <device_id>.events.jsonl   # Append-only NDJSON (single writer = zero conflicts)
│   └── <device_id>.meta.json      # Atomic temp+rename device/sessions/bindings metadata
└── locks/
    └── <shared_id>.lease.json     # Advisory cross-device lease snapshot
```

Peer machines read other devices' `*.events.jsonl` incrementally using persistent byte offsets stored in local `schema_meta`.

---

## 5. Direct Native In-Chat Mirroring Protocol (v0.2.0)

### 5.1 Codex Native Rollout Projection
When a paired local Codex thread is idle (`is_thread_writer_locked(tid) is not True`), the bridge mirrors unsynced peer turns directly into Codex's `rollout-*.jsonl` under an advisory bridge mutex (`~/.codex-agy-bridge/locks/codex-rollout-<tid>.lock`):

1. Groups chronological peer events into deterministic turns with `turn_id = "bridge-sync-<shared8>-<seq_start>-<seq_end>"`.
2. Scans existing rollout lines to preserve strictly monotonic `ordinal` numbering and skip already-mirrored `turn_id` values (idempotency).
3. Appends Codex's standard turn records (`task_started`, `response_item:message(user)`, `event_msg:item_completed(UserMessage)`, `event_msg:item_completed(AgentMessage)`, `response_item:message(assistant)`, `task_complete`) using `bridge-sync-*` / `msg-bridge-sync-*` IDs — keeping visible chat bubbles clean with origin tags (`[Antigravity · @Device · #id]`, ``**`Antigravity`** · @Device · model``) and zero raw HTML comments.
4. Invokes `codex app-server` `thread/resume` (`persistExtendedHistory: true`) so **Codex's own projector** populates `thread_history_1.sqlite` (`thread_turns` & `thread_items`) at zero LLM token cost and zero direct SQLite writes, then advances `synced_seq` to prevent redundant `UserPromptSubmit` context injection.
5. If Codex holds an active writer flock, rollout mirroring defers safely and `UserPromptSubmit` injects the delta via `additionalContext` on the next prompt.

### 5.2 Antigravity Native Inline Cards & Optional Zero-Token Live Push
Antigravity's private protobuf databases (`conversations/*.db`) are **never** mutated directly:

1. **Default (`SessionStart` + `PreInvocation`)**: Injects a persistent `systemMessage` containing `<peer_session_sync>` (model memory) paired with `metadata.user_markdown` rendering full origin-badged `` `Codex` `` conversation cards inline inside Antigravity's native chat stream.
2. **Optional Live Push (`agy_live_push = true`)**: When an Antigravity conversation is idle and the Sidecar has `agentapi` + LS credentials, the bridge sends a compact trigger containing `<!-- codex-agy-bridge:mirror shared_id=... seq=... -->` via `agentapi send-message --as-user`. `PreInvocation` intercepts the marker, injects the full `systemMessage` + `metadata.user_markdown`, advances `synced_seq`, and returns `terminationBehavior: "terminate"` before any LLM call (zero tokens). `Stop` ignores `TERMINAL_CUSTOM_HOOK` to prevent echo loops.

---

## 6. Security Framing & Anti-Echo Contract

1. **Anti-Echo Guards**:
   - Injected model payloads and live-push triggers carry `<!-- codex-agy-bridge:(sync|handoff|mirror) ... -->`, dropped by transcript harvesters.
   - Codex mirrored turns use deterministic `bridge-sync-*` (`turn_id` / `item_id`) and `msg-bridge-sync-*` (`response_item.id`) prefixes, filtered out cleanly by `CodexAdapter` without polluting visible chat bubbles.
2. **Peer Data Framing**: Synchronized turns and tool summaries are wrapped inside `<peer_history_data>...</peer_history_data>` with closing-tag escaping (`&lt;/peer_history_data&gt;`), backtick neutralization, and secret redaction (`sk-*`, `AIza*`, `ghp_*`, CSRF/Bearer tokens).
3. **Read-Only Native Database Guarantee**: Antigravity `conversations/*.db` and Codex `state_5.sqlite` / `thread_history_1.sqlite` are opened strictly read-only (`mode=ro`). All updates use documented protocol APIs (`codex app-server`, `codex queue`, `ConversationService`, `agentapi`, lifecycle hooks, and Codex's official rollout projector).
