<p align="right">
  <strong>English</strong> · <a href="./docs/README_ZH.md">简体中文</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/images/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./docs/images/hero-light.svg">
    <img alt="codex-agy-bridge — Federated Session Sharing, Exclusive Write Locks, and Multi-Device Sync" src="./docs/images/hero-dark.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/yangxiaowai/codex-agy-bridge/actions/workflows/ci.yml"><img src="https://github.com/yangxiaowai/codex-agy-bridge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-10B981.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B%20(zero%20deps)-3B82F6.svg" alt="Python 3.9+ Zero Dependencies">
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-64748B.svg" alt="macOS and Linux">
  <a href="./docs/PROTOCOL.md"><img src="https://img.shields.io/badge/protocol-v2%20spec-F59E0B.svg" alt="Protocol v2 Spec"></a>
  <a href="https://m8ven.ai/mcp/yangxiaowai/codex-agy-bridge?s=readme"><img src="https://m8ven.ai/badge/mcp/yangxiaowai/codex-agy-bridge?variant=verified" alt="M8ven Verified"></a>
</p>

<p align="center">
  <b>Mirror live conversations directly into both OpenAI Codex and Google Antigravity native chat threads with clear origin badges, shared model memory, SSH-style exclusive write locks, and MacBook Pro ⇄ Mac mini multi-device sync.</b>
</p>

---

## Why `codex-agy-bridge`?

Switching between **OpenAI Codex** and **Google Antigravity** — or moving between your **MacBook Pro** and **Mac mini** — usually breaks your flow:

| Pain Point | Without Bridge | With `codex-agy-bridge` |
| :--- | :--- | :--- |
| **Fragmented History** | Codex and Antigravity keep separate, incompatible local stores | **Direct Native In-Chat Mirroring**: peer turns appear directly inside both apps' native conversations with `[App · @Device · #id · Model · git]` badges (plus a unified Console) |
| **Re-explaining Context** | Manually copy-pasting diffs & summaries when switching models or quotas | **Shared Model Memory + Task Continuity Capsule**: Antigravity turns project natively into Codex rollout history & switching harnesses mid-task transfers active goals, interrupted tool steps, uncommitted `git status` files, and `- [ ]` checklists |
| **Locked Into 2 Tools** | Hardcoded point-to-point scripts can't add Claude Code, Gemini CLI, or Cursor | **Extensible Multi-Harness Adapter SPI**: Drop a zero-dep `*.py` adapter into `~/.codex-agy-bridge/harnesses/` to federate additional coding agents with pointer-only storage & shared write locks |
| **Concurrent Overwrites** | Two apps or two Macs editing the same repo/session collide silently | **SSH-Style Exclusive Write Lease**: hard-blocks concurrent turns on both ends (with queueing, TTL recovery & force-steal) |
| **Multi-Machine Drift** | Different checkout paths on MacBook Pro vs Mac mini don't match | **Hub-Spoke + Folder Sync**: matches repos via normalized Git `repo_fingerprint`, syncs over Tailscale/LAN/SSH or iCloud/Syncthing, and auto-mirrors into the remote Mac's native Codex chats |
| **Fragile Hacks** | Directly mutating private SQLite/Protobuf files breaks on updates | **Strictly Safe Native Integration**: Antigravity `.db` & Codex SQLite are strictly read-only; uses Codex's own `thread/resume` rollout projector, `ConversationService`, `agentapi`, and official lifecycle hooks |

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/images/provenance-preview-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./docs/images/provenance-preview-light.svg">
    <img alt="Unified origin-badged timeline and exclusive write lock telemetry bar" src="./docs/images/provenance-preview-dark.svg" width="100%">
  </picture>
</p>

---

## Key Features

- **Seamless Cross-Harness Task Continuity (`<task_continuity_capsule>` + 1-Click `⚡ Resume`)**:
  - Switching apps or models mid-task (for example after hitting a rate limit or interrupting a long turn) never stalls your work: the bridge synthesizes a structured **`<task_continuity_capsule>`** capturing the active user goal, whether the previous harness stopped mid-turn (`interrupted_mid_turn`), completed vs remaining `- [ ]` checklist items, recently modified files, and live uncommitted working-tree state (`git status --porcelain`).
  - The Session Bridge Console surfaces an on-demand **Task Continuity Banner** and **`⚡ Resume`** action (`bridge_handoff(auto_resume=True)` / `codex-agy-bridge handoff --resume`) so the receiving model picks up partial edits cleanly without restarting from scratch.
- **Extensible Multi-Harness Adapter SPI (`HarnessAdapter` / `HarnessRegistry`)**:
  - Clean Service Provider Interface (`BaseHarnessAdapter` in `codex_agy_bridge.harness`) allowing contributors to plug in **Claude Code**, **Gemini CLI**, **Cursor**, **Windsurf**, **Aider**, or custom internal harnesses by dropping a `*.py` file into `~/.codex-agy-bridge/harnesses/` (or `CODEX_AGY_BRIDGE_HARNESS_DIRS`). See **[Extending Harnesses](./docs/EXTENDING_HARNESSES.md)**.
- **Human-Readable Turn-Grouped Conversations & GFM Tables**:
  - Coalesces tool-call execution summaries directly inside each assistant turn's collapsible `<details>` block across Antigravity inline cards, Codex native bubbles (with compact file basenames), and the Session Bridge Console UI — plus renders responsive sticky-header GFM Markdown data tables and safe clickable links.
- **Hands-Free Auto-Sync Toggle (`Auto-Sync` ON/OFF)**:
  - Flip **Auto-Sync** ON in the Console header (or run `./bin/codex-agy-bridge auto-sync on` / MCP `bridge_auto_sync`) to continuously synchronize merged projects and conversations across Codex and Antigravity in the background (default every 20 s, zero LLM tokens, strictly idempotent, skips writer-locked Codex threads).
- **Federated Shared Projects & Sleek Codex/Antigravity Mini Icons**:
  - Automatically discovers and merges projects across Codex (`projects` / `project_roots` + `project/create`) and Antigravity (`project_id` + workspaces) using three rules: **same folder path**, **same Git `repo_fingerprint`**, or **same project name**.
  - **Smart Name Display**: When both apps share the same project name, displays that single name; when the same folder has different names in Codex vs Antigravity, displays **both app-specific names** side-by-side with each app's mini icon.
  - **Real Local App Icons & Clean Foreign-Only Badges**: The Session Bridge Console UI renders your locally installed macOS **Codex** & **Antigravity** app icons (48×48 runtime `sips` cache with MIT vector SVG fallback, showing **both icons** whenever both apps have edited a project or conversation), while native sidebar titles stay completely clean for same-app chats and use minimal single-glyph indicators only for foreign/shared chats (`❖` Codex-origin in Antigravity, `✦` Antigravity-origin in Codex, `⇄` edited in both).
  - One click (**Projects** tab or **Sync Project** modal), MCP tool (`bridge_sync_project`), or CLI (`sync-project`) shares & synchronizes conversations across all merged roots in a project (creating Codex projects via `project/create` and zero-token Antigravity conversations in the matching `projectId`).
- **Direct Native In-Chat Mirroring & Chronological Turn Splicing**:
  - **Into Codex (Chronological Interleaving, Zero Tokens)**: When Antigravity (or a remote Mac's Codex) finishes a turn and the paired local Codex thread is idle, the bridge inserts Codex's standard rollout turn records (`task_started`, `response_item`, `item_completed`, `task_complete`) at their **exact chronological turn boundary**, aligns authentic historical timestamps (`created_at`/`updated_at`/`recency_at`), and triggers `codex app-server` `thread/resume`. Codex's own official projector populates `thread_history_1.sqlite` automatically — rendering clean `[Antigravity · @MacBook Pro · #id]` user & assistant bubbles in true chronological order **and** loading them into Codex's model history. If Codex currently holds the writer lock, mirroring defers safely and auto-repairs chronology once idle.
  - **Into Antigravity (Native Multi-Turn Hydration + Zero-Blue-Dot Silent Mode)**: Hydrates Codex conversations as true alternating User ⇄ Assistant bubbles (folding mid-turn progress & tool calls into collapsed Antigravity-style `<details>` blocks) in a single zero-token `CreateConversation` / `PreInvocation` intercept. Supports 3 update policies (`initial_only` default for zero unread blue-dot spam on ongoing updates, `always` for instant live push, or `off`).
- **Zero-Duplicate Pointer-Only Index & Zero Runtime Dependencies**: Pure Python 3.9+ standard library core (`/usr/bin/python3`) + pre-built single-file UI (`ui/app.html`). Local conversation text is **never duplicated** inside `bridge.sqlite` (`pointer_only_events = True`): `shared_events` stores only lightweight `raw_ref` pointers + compact hashes (~80%+ smaller SQLite footprint) and loads message bodies directly from Codex's `thread_history_1.sqlite`/rollout or Antigravity's `transcript.jsonl` on demand. Combines O(1) ordinal probes, slim SQLite JSON projection, pre-deduplicated WAL writes, and automatic Sidecar hot-reload (`doctor --compact`) to keep disk, memory, and CPU near zero.
- **Dual-End Hard Write Locking**:
  - **Antigravity**: `PreInvocation` hook returns `terminationBehavior: "terminate"` + inline lock banner when locked.
  - **Codex**: `UserPromptSubmit` hook returns `decision: "block"` when locked, and injects any unmirrored deltas via `additionalContext`.
  - **Anti-Orphan Protection**: Combines OS `fcntl.flock`, TTL heartbeats, 15 s pre-turn grace window, and local-scoped runtime probes (`thread-writer-locks/` & `ConversationService/GetConversation`).
- **Dual-Mode Console UI**:
  - **Antigravity Embedded MCP App** (`aux_pane` right panel + `global` left sidebar view) built with `@modelcontextprotocol/ext-apps` inheriting live host themes.
  - **Standalone Companion Web Console** (`http://127.0.0.1:<port>/` with real-time SSE) for Codex Desktop & SSH workflows.
- **Two Multi-Device Sync Modes**:
  - **Hub-Spoke (Tailscale / LAN / SSH Tunnel)**: Always-on machine (e.g. **Mac mini**) acts as authoritative lock & sync Hub for **MacBook Pro** and other Spokes — and automatically mirrors incoming remote turns straight into local paired Codex chats!
  - **Append-Only Folder Sync (iCloud Drive / Syncthing / Dropbox)**: Each device appends only to its own `devices/<device_id>.events.jsonl` — SQLite WAL is never synced over cloud drives.
- **Security by Design**: Peer-framed `<peer_history_data>` isolation against cross-model indirect prompt injection, deterministic `bridge-sync-*` & `<!-- codex-agy-bridge:... -->` anti-echo guards, secret redaction, and `0600` Bearer-authenticated loopback APIs. See [SECURITY.md](./SECURITY.md).

---

## 60-Second Quick Start

### 1. Install on Your Mac (Single Machine)

**One-line install** ([inspect `install.sh`](./install.sh) first):
```bash
curl -fsSL https://raw.githubusercontent.com/yangxiaowai/codex-agy-bridge/main/install.sh | sh
```

<details>
<summary><b>Or clone manually & preview with <code>--dry-run</code></b></summary>

```bash
git clone https://github.com/yangxiaowai/codex-agy-bridge.git
cd codex-agy-bridge

# Preview every path that will be touched (read-only dry run)
./bin/codex-agy-bridge install --dry-run

# Install Antigravity plugin + register Codex hooks & MCP (auto-backs up ~/.codex files)
./bin/codex-agy-bridge install        # or `--dev` to symlink this checkout
./bin/codex-agy-bridge doctor
```
</details>

> [!NOTE]
> **One-time activation steps:**
> 1. **Antigravity App**: Open **Plugins → Installed** and verify **Codex ⇄ Antigravity Session Bridge** (and its **Session Bridge Daemon** sidecar) is enabled. Open **Session Bridge** from the left sidebar or side pane `+` menu.
> 2. **Codex Desktop / CLI**: On your next Codex launch, click **Trust** once in the *"Hooks need review"* prompt so lock & delta hooks run automatically.

### 2. Enable Cross-Device Sync (MacBook Pro ⇄ Mac mini)

#### Option A — Hub-Spoke Real-Time Sync + Global Write Lock *(Recommended)*

```bash
# On Mac mini (Hub):
./bin/codex-agy-bridge remote init-hub --name "Mac mini" --host 0.0.0.0 --port 7788
./bin/codex-agy-bridge serve --host 0.0.0.0 --port 7788   # or restart Antigravity Sidecar

# On MacBook Pro (Spoke — over Tailscale or LAN):
./bin/codex-agy-bridge remote join http://<mac-mini-ip>:7788 --token <SYNC_TOKEN> --name "MacBook Pro"
```

<details>
<summary><b>Prefer zero exposed LAN ports? Use an encrypted SSH tunnel instead</b></summary>

```bash
# 1. On Mac mini (bind loopback only):
./bin/codex-agy-bridge remote init-hub --name "Mac mini" --host 127.0.0.1 --port 7788
./bin/codex-agy-bridge serve --host 127.0.0.1 --port 7788

# 2. On MacBook Pro (forward local 7788 -> Mac mini 127.0.0.1:7788):
./bin/codex-agy-bridge remote tunnel mac-mini --local-port 7788 --remote-port 7788
./bin/codex-agy-bridge remote join http://127.0.0.1:7788 --token <SYNC_TOKEN> --ssh mac-mini --name "MacBook Pro"
```
</details>

#### Option B — Zero-Config Shared Folder Sync *(iCloud Drive / Syncthing)*

```bash
# Run on both MacBook Pro and Mac mini (can be combined with Hub-Spoke as offline backup):
./bin/codex-agy-bridge device set-name "MacBook Pro"   # set "Mac mini" on the other machine
./bin/codex-agy-bridge remote folder "$HOME/Library/Mobile Documents/com~apple~CloudDocs/codex-agy-bridge"
```

---

## Architecture

```mermaid
flowchart TB
    subgraph AGY["Google Antigravity"]
        AGY_UI["Chat Canvas (inline user_markdown badges)"]
        AGY_APP["MCP App Console (Global Sidebar + Aux Pane)"]
        AGY_HOOK["hooks.json (SessionStart / PreInvocation / Stop)"]
        AGY_API["ConversationService + agentapi"]
        AGY_FS["conversation_summaries.db + transcript.jsonl (RO)"]
    end

    subgraph CORE["codex-agy-bridge (Zero-Dep Python 3.9+ Core)"]
        DAEMON["Sidecar Daemon (HTTP + SSE + Hub/Spoke Sync)"]
        LOCK["Lease Lock Manager (flock + TTL + Hub Delegation)"]
        SYNC["Delta Sync Engine (Lamport + Anti-Echo + Peer Framing)"]
        DB[("~/.codex-agy-bridge/bridge.sqlite (WAL v2)")]
        MCP["Stdio MCP Server + ui:// App Host"]
    end

    subgraph CODEX["OpenAI Codex (Desktop / CLI)"]
        CX_UI["Codex Desktop / TUI + Companion Web UI"]
        CX_HOOK["~/.codex/hooks.json (UserPromptSubmit / Stop / Interrupt)"]
        CX_RPC["codex app-server --stdio (thread/start, inject_items, queue)"]
        CX_FS["state_5.sqlite + thread_history_1.sqlite + thread-writer-locks/ (RO)"]
    end

    AGY_HOOK <--> DAEMON
    AGY_APP <--> MCP
    AGY_FS --> SYNC
    DAEMON --> AGY_API

    CX_HOOK <--> DAEMON
    CX_UI <--> MCP
    CX_FS --> SYNC
    SYNC <--> CX_RPC

    DAEMON <--> LOCK
    DAEMON <--> SYNC
    LOCK <--> DB
    SYNC <--> DB
    MCP <--> DAEMON
```

> **Graceful Offline Fallback**: Even when Antigravity or the Sidecar daemon is closed (e.g. working in standalone Codex CLI on an airplane), hooks and MCP tools transparently fall back directly to local SQLite WAL + OS `flock`.

---

## Everyday Usage

<details>
<summary><b>CLI Commands Reference</b></summary>

```bash
# Diagnostics, SQLite compaction, registered harnesses & unified session browser
./bin/codex-agy-bridge doctor [--compact]
./bin/codex-agy-bridge harnesses
./bin/codex-agy-bridge list [--workspace /path/to/repo] [-q keyword]

# Pair an existing Codex thread, Antigravity conversation, or custom harness session
./bin/codex-agy-bridge bind --codex <thread_id> --agy <conversation_id> [--harness claude-code:<id>] --title "Auth refactor"

# Inspect origin-badged merged timeline
./bin/codex-agy-bridge timeline --shared-id <shared_id>

# Exclusive write lock control & lock-free queueing
./bin/codex-agy-bridge lock inspect <shared_id>
./bin/codex-agy-bridge lock release <shared_id>
./bin/codex-agy-bridge lock steal <shared_id> --app codex --id <thread_id>
./bin/codex-agy-bridge queue <shared_id> --target codex -m "Run pytest after finishing"

# Hands-free continuous auto-sync (toggleable in Console UI too)
./bin/codex-agy-bridge auto-sync on [--interval 20] [--limit 15]
./bin/codex-agy-bridge auto-sync status|run|off

# Federated shared projects (merge by folder, Git repo, or same name; sync by path or name)
./bin/codex-agy-bridge projects
./bin/codex-agy-bridge sync-project "MyProject" --dry-run
./bin/codex-agy-bridge sync-project /path/to/repo --direction both --limit 20

# Seamless handoff (with optional --resume Task Continuity prompt) & direct native in-chat mirroring
./bin/codex-agy-bridge handoff --shared-id <shared_id> --target codex --resume
./bin/codex-agy-bridge handoff --shared-id <shared_id> --target codex -p "Review the latest diff"
./bin/codex-agy-bridge mirror [--shared-id <shared_id>] [--push-agy]
./bin/codex-agy-bridge mirror --agy-live-push on|off   # toggle instant zero-token multi-turn hydration into Antigravity (default ON)

# Multi-device sync controls
./bin/codex-agy-bridge device show
./bin/codex-agy-bridge remote status
./bin/codex-agy-bridge remote sync
./bin/codex-agy-bridge serve --open   # open standalone Companion Web Console

# Clean uninstall (add --purge to remove ~/.codex-agy-bridge)
./bin/codex-agy-bridge uninstall
```
</details>

<details>
<summary><b>MCP Tools Exposed to Both Codex & Antigravity</b></summary>

| Tool | Purpose |
| :--- | :--- |
| `bridge_open_console` | Opens the unified **Session Bridge** MCP App in Antigravity's side pane or left sidebar |
| `bridge_list_sessions` | Lists paired shared sessions (`✓`/`↻` sync state & locks), standalone Codex threads, and Antigravity conversations |
| `bridge_read_timeline` | Reads origin-badged merged events with `after_seq`/`before_seq` pagination |
| `bridge_bind_sessions` / `bridge_unbind_session` | Pairs or unpairs native sessions into a federated `SharedSession` |
| `bridge_handoff` | Switches and syncs context to Codex (with native chat bubbles) or Antigravity (respects locks or queues safely) |
| `bridge_auto_sync` | Inspects or toggles hands-free background Auto-Sync for all shared projects & sessions |
| `bridge_list_projects` / `bridge_sync_project` | Lists merged shared projects (same folder, Git repo, or same name) and syncs project conversations with `❖` / `✦` / `⇄` badges |
| `bridge_mirror_now` | Immediately mirrors & chronologically splices unsynced peer turns into local native Codex/Antigravity chats |
| `bridge_archive_session` / `bridge_delete_session` / `bridge_cleanup_sessions` | Reversibly archives sessions, permanently deletes a conversation, or batch-tidies outdated & duplicate chats (preserving pinned/starred/active chats) |
| `bridge_lock_control` | Inspects, acquires, releases, or force-steals exclusive write leases |
| `bridge_queue_message` | Queues a follow-up prompt while a peer runtime or device holds the lock |
| `bridge_sync_now` / `bridge_devices` | Triggers cross-device sync and lists connected devices (`MacBook Pro`, `Mac mini`, etc.) |
</details>

---

## Documentation & Governance

- **[Architecture Deep Dive](./docs/ARCHITECTURE.md)** — Federated model, Sidecar credential host pattern, lock state machine, multi-device Lamport ordering.
- **[Extending with Custom Harnesses](./docs/EXTENDING_HARNESSES.md)** — `BaseHarnessAdapter` SPI, drop-in `~/.codex-agy-bridge/harnesses/*.py` plugins, and a complete Claude Code adapter example.
- **[Protocol Specification (v2)](./docs/PROTOCOL.md)** — Wire contracts, HTTP `/api/sync/*` schema, append-only JSONL folder format, and peer-framing spec.
- **[Security Policy](./SECURITY.md)** — Threat model, loopback/Bearer isolation, indirect prompt-injection defenses, and vulnerability reporting.
- **[Contributing Guide](./CONTRIBUTING.md)** — Running tests (`python3 -m unittest discover -s tests -v`), rebuilding `ui/app.html`, and PR checklist.
- **[Code of Conduct](./CODE_OF_CONDUCT.md)** · **[Changelog](./CHANGELOG.md)** · **[MIT License](./LICENSE)**

---

## Acknowledgements

`codex-agy-bridge` is an independent clean-room MIT implementation inspired by lessons from the open-source coding-agent ecosystem:
- Per-destination cursor syncing & condensed handoff ergonomics — [AaronWong1999/ccx](https://github.com/AaronWong1999/ccx)
- Antigravity Sidecar credential host architecture — [KeeVeeG/multi-agent-bridge](https://github.com/KeeVeeG/multi-agent-bridge)
- Codex single-writer lock awareness & lock-free queueing — [hitsmaxft/codex-bridge](https://github.com/hitsmaxft/codex-bridge)
- Codex `app-server` `source='vscode'` thread visibility — [khusdasz-cmd/antigravity-codex-bridge](https://github.com/khusdasz-cmd/antigravity-codex-bridge)
- Tool-output isolation against cross-model indirect prompt injection — [pma1999/session-bridge](https://github.com/pma1999/session-bridge)

---

<p align="center">
  Released under the <a href="./LICENSE">MIT License</a> · Built for seamless multi-agent & multi-Mac workflows.
</p>
