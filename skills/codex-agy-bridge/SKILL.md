---
name: codex-agy-bridge
description: >-
  Manage federated Codex <-> Antigravity shared sessions: open the unified
  Session Bridge console, inspect Codex/Antigravity conversation histories with
  origin badges, pair conversations for automatic delta sync, control SSH-style
  exclusive write locks, queue messages while locked, and hand off active work
  between Codex and Antigravity.
---

# Codex ⇄ Antigravity Session Bridge

Use the `codex-agy-bridge_bridge` MCP tools to inspect, pair, synchronize, lock,
and seamlessly switch conversations between **OpenAI Codex** and **Google
Antigravity**.

## Core Workflows

### 1. Open the Unified Console
Call `bridge_open_console` (with `{}` or an optional `workspace_path` /
`shared_id`) to open the interactive **Session Bridge** panel in the side pane
or left sidebar.

### 2. Browse & Read Histories Across Both Apps
- Call `bridge_list_sessions` to view paired shared sessions (with lock LEDs and
  `✓`/`↻` sync states) plus standalone Codex threads and Antigravity
  conversations.
- Call `bridge_read_timeline` with `shared_id` (for paired sessions) or
  `app_kind` + `native_id` (for standalone sessions) to inspect chronological
  messages with software/thread origin badges.

### 3. Pair & Synchronize Two Conversations (Direct Native In-Chat Sync)
- Call `bridge_bind_sessions` passing `codex_thread_id` and/or
  `agy_conversation_id`. Existing turns are harvested into the shared ledger
  and immediately mirrored into local idle Codex threads as native chat bubbles.
- Once bound:
  - **Into Codex**: Completed Antigravity (or remote-device Codex) turns
    automatically mirror into idle paired Codex threads (`rollout-*.jsonl` +
    `thread/resume` projector) as real native user/assistant bubbles with origin
    badges (`🟣 [Antigravity · @Device · #id]`) AND full model memory at zero
    token cost. If Codex is actively writer-locked, `UserPromptSubmit` injects
    the delta automatically on the next prompt.
  - **Into Antigravity**: `SessionStart` and `PreInvocation` render full,
    origin-badged `🟢 Codex` conversation cards inline in Antigravity's native
    chat canvas (`metadata.user_markdown`) while persisting full
    `<peer_session_sync>` memory for the model. Optional Sidecar live push
    (`codex-agy-bridge mirror --agy-live-push on`) pushes idle updates
    immediately at zero token cost via `PreInvocation` short-circuit.
- Call `bridge_mirror_now` anytime to force an immediate native in-chat mirror
  pass across local bindings.

### 3.5 Share & Sync Merged Projects (Crisp Codex / AGY Icons)
- Call `bridge_list_projects` to discover merged shared projects across Codex
  and Antigravity (automatically merged by same folder path, same Git repo, or
  same project name — showing both app names if the same folder has different
  names, or a single shared name when identical).
- Call `bridge_sync_project` with `project_key` or `workspace_path` (try
  `dry_run: true` first to preview) to share the project and sync conversations:
  - Ensures the Codex project exists via `project/create` and mirrors
    Antigravity-only chats with `[AGY] <title>` and native bubbles.
  - Creates zero-token idle Antigravity conversations in the matching
    `projectId` for Codex-only chats with `[Codex] <title>`.
  - Whenever **both** Codex and Antigravity contribute edits to a shared
    session, titles on **both** apps automatically upgrade to
    `[Codex·AGY] <title>` (and the Console UI renders paired Codex + AGY mini
    SVG icons).

### 4. Seamless Handoff & Concurrent Lock Control
- Call `bridge_handoff` with `target_app` (`"codex"` or `"antigravity"`) and
  optional `prompt`.
  - If the peer currently holds the exclusive write lock, `bridge_handoff`
    either queues the message safely (when `prompt` is provided) or reports the
    active lock holder.
  - Pass `force_steal: true` only when the user explicitly confirms taking over
    an active lock.
- Use `bridge_lock_control` (`inspect` / `acquire` / `release` / `steal`) and
  `bridge_queue_message` to manage contention cleanly.
