# Changelog

All notable changes to `codex-agy-bridge` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-27

### Added
- **Authentic Historical Timestamp Preservation Across Metadata RPCs & Chronological Sync**:
  - Added `CodexAdapter.get_authentic_thread_timestamps()` reading true non-bridge conversation bounds from `thread_history_1.sqlite` / rollout logs and automatically preserving original timestamps after `set_thread_name()`, `assign_thread_project()`, and `assign_threads_project_batch()` so metadata updates never bump old conversations to "just now".
  - Stamped full authentic original date-time (`YYYY-MM-DD HH:MM`) inside every synced Antigravity turn header.
- **Pure Project-First Organization (Unified Conversations Directly Inside Projects)**:
  - Simplified the Session Bridge Console UI (`ui-src/` → `ui/app.html`) **Projects** and **Shared** views so all conversations live directly inside their **Project** in unified chronological order without app-source sub-folders.
  - Added `CodexAdapter.assign_thread_project()` & `assign_threads_project_batch()` (via official `thread/metadata/update`) to bind existing Codex threads directly to their native Codex `projectId` (even when `cwd` vs `project_roots` differ by symlinks).
- **Silent Ongoing Antigravity Updates (`agy_live_push_mode = "initial_only"`, Zero Blue-Dot Spam)**:
  - Added 3-mode Antigravity update policy (`initial_only` default, `always`, `off`) in `RemoteSyncConfig`, `/api/auto_sync`, `bridge_auto_sync`, and the Session Bridge Console UI top telemetry strip.
  - Under `initial_only`, first-time synced Codex chats hydrate immediately with full native multi-turn history (never empty), while subsequent Codex turns sync silently to `bridge.sqlite` & the Session Bridge UI without calling `send-message --as-user` — eliminating Antigravity's native unread/completed blue-dot notifications on ongoing updates while `PreInvocation` still injects all new turns + model memory automatically on the user's next Antigravity message.
- **Turn-Atomic Codex→Antigravity Sync (Zero Mid-Turn `[Codex 同步记录]` Fragment Bubbles)**:
  - Upgraded `CodexAdapter._read_from_history_db()` to join `thread_turns`, skipping `status='inProgress'` turns until completion and folding intermediate mid-turn commentary (`item_id != final_agent_item_id`) alongside tool calls into a single collapsed `<details>` execution summary (`Codex · N 次工具调用 · M 条阶段进度`) directly above the final assistant reply.
  - Guarded Antigravity live push (`mirror_to_local_peers()` & `_create_agy_peer_conversation()`) so assistant-only or orphan `tool_summary` deltas NEVER emit synthetic `[Codex 同步记录 (...)]` user bubbles — every synced turn renders cleanly as 1 real User bubble → 1 collapsed execution block → 1 final answer.
- **Session Tidying, Ghost-Chat Filtering, Shared-Project-Only Auto-Sync & Time/Size Filters**:
  - Filtered empty-title ghost rows from `conversation_summaries.db` and intersected Antigravity discovery with live `ListConversations(includeArchived=false)` so deleted/archived/batch-run rows never inflate project counts.
  - Added `auto_sync_only_shared_projects = True` default in `RemoteSyncConfig` (and `require_agy_project` guard in `sync_project()`) so background `Auto-Sync` only mirrors projects present in both apps and never dumps Codex-only projects into Antigravity's fallback default project.
  - Added reversible archiving & confirmed deletion across Codex (`thread/archive`, `thread/delete`), Antigravity (`UpdateConversation(archived: true)`, `DeleteConversation`), and `bridge.sqlite` (`archive_shared_session`, `delete_shared_session`), plus batch `cleanup_sessions()` (strictly protecting pinned, starred, running, and active caller conversations) exposed via `/api/session/archive`, `/api/session/delete`, `/api/cleanup`, and MCP tools `bridge_archive_session`, `bridge_delete_session`, `bridge_cleanup_sessions`.
  - Upgraded the Session Bridge Console UI (`ui-src/` → `ui/app.html`) with a **Time Range filter (`7d` / `30d` / `All`)**, a **`Hide 1-chat`** project filter, per-session **Archive** & confirmed **Delete** buttons, and a **`Tidy`** modal with live dry-run preview.
- **Per-Project Nested Collapsible Cards (`Codex + Antigravity` / `Codex` / `Antigravity`), Foreign-Only Single-Glyph Badges & Real Local App Icons**:
  - Redesigned the default **Projects** tab in the Session Bridge Console UI (`ui-src/` → `ui/app.html`) so **every project** expands to show **3 nested collapsible `<details>` cards** — **`Codex + Antigravity`**, **`Codex`**, and **`Antigravity`** — with real local macOS software icons (runtime `sips` cached 48×48 PNGs exposed via `/api/app_icon/*` and base64 `app_icons` in `bridge_health`, with MIT SVG fallback), session counts, deduplicated chronological sorting, preserved fold state, Expand/Collapse All, and per-project `⇄ Sync`.
  - Replaced bulky `[Codex]` / `[AGY]` / `[Codex·AGY]` sidebar brackets with sleek foreign-only single-glyph indicators: native same-app chats stay completely clean (zero prefix), Codex-origin chats in Antigravity show `❖`, Antigravity-origin chats in Codex show `✦`, and dual-edited chats show `⇄`.
  - Kept Codex Desktop threads inside their native **Projects** by default (`codex_sections_enabled = False`, with opt-in global foldable sections and `CodexAdapter.clear_bridge_sections()` to restore threads from global bridge sections back into their Projects cleanly without touching `Pinned` or custom user sections), plus optional user-linked Antigravity `conversationGroupId` routing (`agy_group_ids`).
- **Native Multi-Turn Conversation Format in Antigravity & Bidirectional Chronological Timestamp Sync**:
  - Enabled `agy_live_push` by default (`RemoteSyncConfig.agy_live_push = True`) and upgraded Antigravity hydration to render **true alternating multi-turn native conversation bubbles** (`User prompt bubble` → optional collapsed Antigravity-style `<details>` tool-call block mapping Codex `commandExecution`/`fileChange`/`mcpToolCall`/`webSearch`/`imageView`/`subAgentActivity` to `run_command`/`edit_file`/`read_file`/`call_mcp_tool`/`search_web`/`invoke_subagent` with clickable `file://` links → clean assistant reply with a minimal `` `Codex` · MM-DD HH:MM `` badge) in ONE single atomic `CreateConversation` call (~0.2s, 0 LLM tokens, zero duplicate model context on turns 2..N, zero `⇄ Synced ...` banners, zero visible HTML comments!).
  - Hardened Antigravity mirror-push hook (`hooks_agy.py`) with invisible `pending_agy_push` / hash coordination, fast <10ms local SQLite WAL reads (skipping redundant 2.4GB Codex DB re-scans), dual anti-echo protection (`source == "SYSTEM_SDK"` + SHA-256 user text hashes), and a strict **fail-closed** `terminationBehavior: "terminate"` guarantee so mirror triggers never leak to an LLM even under contention.
  - Added title-based deduplication in `sync_project()` and a `24h` recent-session window (`auto_sync_recent_hours`) for background `Auto-Sync` so continuous sync never duplicates conversations or floods sidebars with months-old archives.
  - Added oldest-first (`updated_at_ms ASC`) creation & sequential hydration (`wait_until_hydrated`) in `sync_project()`, `run_auto_sync_pass()`, and `mirror_all_pending_local_peers()` so Antigravity's sidebar preserves authentic chronological order (newest on top, oldest at bottom).
  - Added `CodexAdapter.sync_thread_timestamps()` aligning rollout `session_meta`, rollout `mtime`, and writer-unlocked `state_5.sqlite` (`created_at`, `updated_at`, `recency_at` and `*_ms`) with canonical shared session activity timestamps — preserving exact historical ages and interleaved chronological sorting in Codex Desktop across all sort keys (`updated_at`, `recency_at`, `created_at`) even after title badge renames.
  - Fixed Go zero-date (`0001-01-01 00:00:00+00:00`) parsing in `agy_adapter._iso_to_ms` and authentic activity timestamp tracking in `BridgeStore`.
- **Hands-Free `Auto-Sync` Mode & Redesigned Studio Console UI**:
  - Added continuous background `Auto-Sync` toggle (`remote.json` `auto_sync`, daemon `/api/auto_sync`, MCP `bridge_auto_sync`, CLI `auto-sync on|off|status|run`, and real-time SSE `auto_sync_changed` updates) that automatically keeps shared projects and conversations synchronized across both apps at zero LLM token cost.
  - Redesigned the Session Bridge Console UI (`ui-src/` → `ui/app.html`) with an accessible `Auto-Sync` pill switch, live telemetry ribbon, dedicated **Projects** tab, inline SVG icon sprite (crisp **Codex** hexagonal terminal & **Antigravity** levitation delta icons everywhere — replacing all colored dots), and updated `assets/logo.svg` & README preview SVGs.
- **Federated Shared Projects & Sleek Codex / Antigravity Mini Icons (Schema v3)**:
  - Persisted `shared_projects` table replicated across Hub-Spoke / Folder multi-device sync, with Union-Find merging across **same folder path**, **same Git `repo_fingerprint`**, and **same project name**.
  - Smart display naming: identical project names show a single shared name; same folder with different Codex vs Antigravity names displays both app-specific names side-by-side with each app's mini icon.
  - Added Codex `projects` / `project_roots` discovery, official `codex app-server` `project/create` & `thread/start(projectId)` support, and automatic Antigravity `project_id` resolution (zero-token empty `CreateConversation`).
  - Replaced emoji balls (`🟢`/`🟣`) with hand-crafted inline vector **Codex** & **Antigravity** mini SVG icons (showing paired dual icons whenever both apps edit) in the Console UI (plus a dedicated **Projects** tab) and clean `[Codex]` / `[AGY]` / `[Codex·AGY]` typographic micro-tags in plain-text native sidebar titles.
- **Direct Native In-Chat Mirroring into Codex**: Appends structured peer turns (`task_started`, `response_item`, `item_completed`, `task_complete`) with deterministic `bridge-sync-*` IDs to idle Codex `rollout-*.jsonl` files and triggers `codex app-server` `thread/resume` so Codex's own projector populates `thread_history_1.sqlite` with clean origin-badged native chat bubbles (`🟣 [Antigravity · @Device · #id]`, `🟢 [Codex · @Device · #id]`) AND full model memory at zero token cost.
- **Full Native In-Chat Conversation Cards in Antigravity**: Upgraded `build_agy_user_markdown()` from 220-char single-line previews to full, rich, origin-badged conversation cards rendered inline in Antigravity chat on both `SessionStart` and `PreInvocation`.
- **Optional Zero-Token Live Push into Idle Antigravity Chats (`agy_live_push`)**: Sidecar sends a `<!-- codex-agy-bridge:mirror ... -->` trigger via `agentapi send-message --as-user` which `PreInvocation` intercepts to inject full native cards + model memory and cleanly terminates before calling the LLM (`TERMINAL_CUSTOM_HOOK`).
- **Auto-Mirror Across Devices**: Hub `POST /api/sync/push` and Spoke/Folder background sync automatically mirror newly replicated turns straight into local paired Codex rollouts.
- **New Controls**: `bridge_mirror_now` MCP tool, `POST /api/mirror` & `POST /api/hooks/passive_sync` daemon endpoints, and `codex-agy-bridge mirror` CLI command (`--push-agy`, `--codex-native`, `--agy-live-push`).
- **E2E Verification Suite (`tests/test_native_chat_mirror.py`)**: Verified Codex rollout projection against real `codex 0.175.0 app-server`, anti-echo isolation, writer-lock deferral fallback, Antigravity zero-token live push, and MacBook Pro ⇄ Mac mini Hub auto-mirroring.

### Fixed
- Explicitly closed `codex app-server` subprocess pipes (`stdin`/`stdout`/`stderr`) in `CodexAdapter` to eliminate `ResourceWarning` on cleanup.

## [0.1.0] - 2026-12-26

### Added
- **Federated Session Store (Schema v2)**: Zero-dependency SQLite WAL event ledger (`shared_sessions`, `session_bindings`, `shared_events`, `session_leases`, `message_queue`, `peer_devices`, `sync_journal`) with Lamport logical clocks and cross-machine Git `repo_fingerprint` matching.
- **SSH-Style Exclusive Write Leases**: Atomic SQLite + OS `flock` locking with 15s probe grace window, TTL expiration, local-scoped PID & native lock probes, message queueing while locked, and force-steal/release controls.
- **Dual-End Lifecycle Hooks**:
  - Antigravity `SessionStart`, `PreInvocation` (lock enforcement via `terminationBehavior: "terminate"`, debounced `invocationNum == 0` delta injection, inline `metadata.user_markdown` provenance cards), and `Stop`.
  - Codex `SessionStart`, `UserPromptSubmit` (`decision: "block"` + `additionalContext` injection), `Stop`, and `Interrupt` (3s timeout compliant with Codex CLI 0.175.0).
- **Codex & Antigravity Adapters**: Read-only SQLite/JSONL harvesters + live `codex app-server` single-session JSON-RPC (`thread/start` with `source='vscode'`, `thread/name/set`, `thread/inject_items`, `codex queue`) and Antigravity `ConversationService` / `agentapi`.
- **Multi-Device Sync (MacBook Pro ⇄ Mac mini)**:
  - Hub-Spoke real-time HTTP sync + authoritative distributed locking over Tailscale, LAN, or SSH tunnels (`remote init-hub / join / tunnel / sync / status`).
  - Append-only per-device JSONL folder sync (`remote folder`) safe for iCloud Drive / Syncthing / Dropbox.
- **Dual-Mode Console UI (`ui/app.html`)**: Single-file bundle supporting both Antigravity MCP Apps (`aux_pane` + `global` sidebar via `@modelcontextprotocol/ext-apps`) and standalone Companion Web Console (SSE live stream).
- **Safe Idempotent Installer & Diagnostics**: Backup-first setup for Antigravity plugins and Codex `hooks.json` / `config.toml` plus `doctor` diagnostics.
