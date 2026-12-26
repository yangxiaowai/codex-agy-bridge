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

### 3. Pair & Synchronize Two Conversations
- Call `bridge_bind_sessions` passing `codex_thread_id` and/or
  `agy_conversation_id`. Existing turns are harvested into the shared ledger
  immediately.
- Once bound, **Antigravity (`PreInvocation` / `Stop`)** and **Codex
  (`UserPromptSubmit` / `Stop`)** hooks automatically enforce exclusive write
  locks and inject incremental peer deltas before each turn.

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
