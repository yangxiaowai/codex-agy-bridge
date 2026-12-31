<p align="right">
  <strong>English</strong> · <a href="./docs/README_ZH.md">简体中文</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/images/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./docs/images/hero-light.svg">
    <img alt="codex-agy-bridge — Native Session Sync, Unbroken Task Continuity, Zero-Duplicate Storage, and Extensible Multi-Harness SPI" src="./docs/images/hero-dark.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/yangxiaowai/codex-agy-bridge/actions/workflows/ci.yml"><img src="https://github.com/yangxiaowai/codex-agy-bridge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="./CHANGELOG.md"><img src="https://img.shields.io/badge/release-v0.3.0-10B981.svg" alt="Release v0.3.0"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-059669.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B%20(zero%20deps)-2563EB.svg" alt="Python 3.9+ Zero Dependencies">
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-64748B.svg" alt="macOS and Linux">
  <a href="./docs/EXTENDING_HARNESSES.md"><img src="https://img.shields.io/badge/harnesses-Codex%20%E2%87%84%20AGY%20%2B%20SPI-D97706.svg" alt="Extensible Multi-Harness SPI"></a>
  <a href="https://m8ven.ai/mcp/yangxiaowai/codex-agy-bridge?s=readme"><img src="https://m8ven.ai/badge/mcp/yangxiaowai/codex-agy-bridge?variant=verified" alt="M8ven Verified"></a>
</p>

<p align="center">
  <b>Unite OpenAI Codex, Google Antigravity, and custom coding-agent harnesses into one continuous workspace — with native in-chat mirroring, unbroken mid-task handoffs, zero-duplicate pointer storage, SSH-style write locks, and multi-Mac sync.</b>
</p>

<p align="center">
  <a href="#60-second-quick-start">Quick Start</a> ·
  <a href="#why-codex-agy-bridge">Why Bridge?</a> ·
  <a href="#unbroken-task-continuity">Task Continuity</a> ·
  <a href="#core-capabilities">Core Capabilities</a> ·
  <a href="#extend-to-any-coding-agent">Extend Harnesses</a> ·
  <a href="#multi-device-sync-macbook-pro--mac-mini">Multi-Device Sync</a> ·
  <a href="#everyday-cli--mcp-reference">CLI &amp; MCP Reference</a>
</p>

---

## Why `codex-agy-bridge`?

Developers routinely bounce between **OpenAI Codex** and **Google Antigravity** (or Claude Code / Gemini CLI / Cursor) — and between a **MacBook Pro** on the go and a **Mac mini** at the desk. Without a session layer, every switch fractures context and interrupts active tasks:

| Workflow Friction | Without Bridge | With `codex-agy-bridge` |
| :--- | :--- | :--- |
| **Fragmented Chat History** | Separate, incompatible local stores per app | **Direct Native In-Chat Mirroring**: peer turns appear natively inside both apps' conversations in true chronological order, with turn-grouped collapsible tool steps |
| **Tasks Break on App Switch** | Hitting a rate limit or switching mid-turn forces manual re-prompting | **Task Continuity Capsule (`⚡ Resume`)**: transfers active goals, interrupted tool steps, uncommitted `git status` files, and remaining `- [ ]` checklists automatically |
| **Duplicate Disk Bloat** | Naive sync tools copy gigabytes of transcripts twice | **Zero-Duplicate Pointer-Only Index**: `bridge.sqlite` stores lightweight `raw_ref` pointers (**99.7% less stored text**) and hydrates directly from native stores on demand |
| **Concurrent Overwrites** | Two apps or two Macs edit the same session simultaneously | **SSH-Style Exclusive Write Lease**: dual-end lifecycle hooks hard-block conflicting turns, queue follow-ups safely, and auto-drain on lock release |
| **Multi-Machine Path Drift** | Different checkout paths across Macs fail to pair | **Git Fingerprint + Merged Projects**: clusters shared projects by folder, Git `repo_fingerprint`, or project name across Hub-Spoke (Tailscale/SSH) or iCloud JSONL |
| **Locked Into Two Harnesses** | Point-to-point scripts cannot integrate other agents | **Extensible Multi-Harness SPI**: drop a zero-dependency `*.py` file into `~/.codex-agy-bridge/harnesses/` to federate Claude Code, Gemini CLI, Cursor, or internal agents |

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./docs/images/provenance-preview-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./docs/images/provenance-preview-light.svg">
    <img alt="Session Bridge Console showing Task Continuity resume banner, turn-grouped collapsible tool disclosures, and origin-badged timeline" src="./docs/images/provenance-preview-dark.svg" width="100%">
  </picture>
</p>

---

## Core Capabilities

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>⚡ Unbroken Cross-Harness Continuity</h3>
      <p>Switching models or apps mid-task never stalls momentum. The bridge synthesizes a structured <code>&lt;task_continuity_capsule&gt;</code> from conversation history + live <code>git status --porcelain</code> so the receiving model preserves partial edits and finishes remaining <code>- [ ]</code> items without starting over.</p>
    </td>
    <td width="50%" valign="top">
      <h3>📖 Effortless Native Reading Flow</h3>
      <p>Conversations read like clean human dialogues: tool calls fold neatly inside each assistant turn's <code>&lt;details&gt;</code> disclosure, peer turns splice at their exact historical timestamps, ongoing Antigravity updates stay silent by default (<b>0 unread blue-dot spam</b>), and GFM tables + links render natively.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🗂️ Federated Projects &amp; Hands-Free Auto-Sync</h3>
      <p>Flip <b>Auto-Sync</b> ON once. Projects sharing the same folder, Git remote, or name merge automatically (showing real local app icons in the Console and minimal foreign-only glyphs <code>❖</code> / <code>✦</code> / <code>⇄</code> in native sidebars) and sync in the background at <b>0 LLM token cost</b>.</p>
    </td>
    <td width="50%" valign="top">
      <h3>🔌 Extensible Multi-Harness SPI &amp; 24/7 Stability</h3>
      <p>Pure Python 3.9+ standard library core with <b>zero external dependencies</b>. Drop custom harness adapters into <code>~/.codex-agy-bridge/harnesses/</code>; run 24/7 with ~34 MB RSS, &lt;1% idle CPU, 1 MB rotating logs, singleton flock guard, and 6-hour self-healing WAL maintenance.</p>
    </td>
  </tr>
</table>

---

## Unbroken Task Continuity

When a turn stops halfway in one harness (quota limit, network drop, or intentional model switch to a stronger planner/reviewer), `codex-agy-bridge` bridges **execution state**, not just raw chat logs:

```mermaid
sequenceDiagram
    autonumber
    participant Dev as "Developer"
    participant CX as "Harness A (e.g. Codex)"
    participant BR as "Session Bridge (Continuity Engine)"
    participant AG as "Harness B (e.g. Antigravity / Custom)"

    Dev->>CX: "Refactor JWT middleware & add refresh-token tests"
    CX->>CX: Edits auth.py & middleware.py (interrupted / rate-limited mid-turn)
    CX-->>BR: Harvest pointer refs + detect interrupted turn
    Dev->>BR: Click "⚡ Resume in AGY" (or run `handoff --resume`)
    BR->>BR: Probe live `git status` + extract active goal & `- [ ]` checklist
    BR->>AG: Inject `<task_continuity_capsule>` + `<peer_history_data>` + resume prompt
    AG->>AG: Inspects uncommitted edits on disk, skips finished work & completes tests
```

- **Sandboxed Against Prompt Injection**: Raw peer tool outputs remain strictly enclosed inside read-only `<peer_history_data>` tags while high-level task state (`interrupted_mid_turn`, `unanswered_user_prompt`, `has_pending_subtasks`, dirty Git paths) travels in `<task_continuity_capsule>`.
- **1-Click or CLI Takeover**: Click **`⚡ Resume`** in the Console UI, call MCP `bridge_handoff(target_app="antigravity", auto_resume=True)`, or run `./bin/codex-agy-bridge handoff --target codex --resume`.

---

## Engineering Footprint & Reliability

Built strictly on documented integration points (**read-only** SQLite/JSONL harvesting, Codex's official `app-server` `thread/resume` projector, Antigravity `ConversationService` / `agentapi`, and official lifecycle hooks — never binary-patching `.app` bundles or mutating private `.pb` files):

| Metric | Measured Profile | Architectural Mechanism |
| :--- | :--- | :--- |
| **Duplicate Text in `bridge.sqlite`** | **0 bytes** (*-99.7% vs full-text copy*) | Pointer-only ledger (`raw_ref` + 64-byte anti-echo hash) hydrated live from source DBs |
| **Daemon Memory & Idle CPU** | **~34 MB RSS** · **&lt; 1% CPU** | O(1) rightmost ordinal B-tree probes, slim SQLite JSON projection, `(mtime_ns, size)` stat cache |
| **Console Poll Latency (60 sessions)** | **~20 ms** (*projects: ~14 ms*) | 4 batch SQLite queries (zero N+1), 5 s `ListConversations` cache, 45 s Git context TTL cache |
| **24/7 Long-Running Hygiene** | **Zero unbounded growth** | 1 MB atomic `daemon.log` rotation, bounded SSE queues, 30 s socket timeouts, 6 h passive WAL maintenance |
| **Runtime Dependencies** | **0 PyPI packages** | 100% Python 3.9+ stdlib (`/usr/bin/python3`) + pre-built single-file Console (`ui/app.html`) |

---

## 60-Second Quick Start

### 1. Install on a Single Machine

**One-line install** ([inspect `install.sh`](./install.sh) first):

```bash
curl -fsSL https://raw.githubusercontent.com/yangxiaowai/codex-agy-bridge/main/install.sh | sh
```

<details>
<summary><b>Or clone manually &amp; preview touched paths with <code>--dry-run</code></b></summary>

```bash
git clone https://github.com/yangxiaowai/codex-agy-bridge.git
cd codex-agy-bridge

# Preview every path that will be touched (read-only dry run)
./bin/codex-agy-bridge install --dry-run

# Install Antigravity plugin + register Codex hooks & MCP (backs up ~/.codex config only on diff)
./bin/codex-agy-bridge install        # pass `--dev` to symlink this checkout
./bin/codex-agy-bridge doctor
```
</details>

> [!NOTE]
> **First-run checklist:**
> 1. **Antigravity App**: Open **Plugins → Installed**, confirm **Codex ⇄ Antigravity Session Bridge** (and its Sidecar) is enabled, then open **Session Bridge** from the left sidebar or right `+` panel and toggle **Auto-Sync** ON.
> 2. **Codex Desktop / CLI**: On your next Codex launch, click **Trust** once in the *"Hooks need review"* prompt to activate lock & delta hooks.

---

## Multi-Device Sync (MacBook Pro ⇄ Mac mini)

### Option A — Real-Time Hub-Spoke + Global Distributed Write Lock *(Recommended)*

```bash
# 1. On Mac mini (always-on Hub):
./bin/codex-agy-bridge remote init-hub --name "Mac mini" --host 0.0.0.0 --port 7788
./bin/codex-agy-bridge serve --host 0.0.0.0 --port 7788   # or let Antigravity Sidecar host it

# 2. On MacBook Pro (Spoke over Tailscale or LAN):
./bin/codex-agy-bridge remote join http://<mac-mini-ip>:7788 --token <SYNC_TOKEN> --name "MacBook Pro"
```

<details>
<summary><b>Prefer zero exposed LAN ports? Connect over an encrypted SSH tunnel</b></summary>

```bash
# 1. On Mac mini (loopback only):
./bin/codex-agy-bridge remote init-hub --name "Mac mini" --host 127.0.0.1 --port 7788
./bin/codex-agy-bridge serve --host 127.0.0.1 --port 7788

# 2. On MacBook Pro (forward local 7788 -> Mac mini 127.0.0.1:7788):
./bin/codex-agy-bridge remote tunnel mac-mini --local-port 7788 --remote-port 7788
./bin/codex-agy-bridge remote join http://127.0.0.1:7788 --token <SYNC_TOKEN> --ssh mac-mini --name "MacBook Pro"
```
</details>

### Option B — Zero-Config Cloud Folder Sync *(iCloud Drive / Syncthing / Dropbox)*

Each device appends exclusively to its own `devices/<device_id>.events.jsonl` file — SQLite databases are never synced across cloud folders:

```bash
./bin/codex-agy-bridge device set-name "MacBook Pro"   # set "Mac mini" on the other Mac
./bin/codex-agy-bridge remote folder "$HOME/Library/Mobile Documents/com~apple~CloudDocs/codex-agy-bridge"
```

---

## Extend to Any Coding Agent

`codex-agy-bridge` exposes a clean **Multi-Harness Adapter SPI** (`BaseHarnessAdapter` in `codex_agy_bridge.harness`). Drop any `*.py` file into `~/.codex-agy-bridge/harnesses/` to connect **Claude Code**, **Gemini CLI**, **Cursor**, **Windsurf**, **Aider**, or your own internal harness:

```python
# ~/.codex-agy-bridge/harnesses/my_agent.py
from codex_agy_bridge.harness import BaseHarnessAdapter, HarnessCapabilities, HarnessSpec

class MyAgentHarness(BaseHarnessAdapter):
    spec = HarnessSpec(
        kind="claude-code",
        display_name="Anthropic Claude Code",
        short_tag="Claude",
        glyph="✻",
        accent_color="#d97706",
        capabilities=HarnessCapabilities(hook_injection=True, pointer_hydration=True),
    )

    def list_sessions(self, workspace_path=None, query="", limit=50): ...
    def get_session_meta(self, native_id): ...
    def read_session_events(self, native_id, limit=300): ...
```

Once saved, your harness automatically appears in `./bin/codex-agy-bridge harnesses`, the Console UI's **Pair** & **Continue in …** controls, pointer-only hydration, and `<task_continuity_capsule>` handoffs.
👉 **Full guide + copy-pasteable Claude Code adapter**: **[docs/EXTENDING_HARNESSES.md](./docs/EXTENDING_HARNESSES.md)**

---

## System Architecture

```mermaid
flowchart TB
    subgraph HARNESSES["Connected Coding-Agent Harnesses"]
        CX["OpenAI Codex<br/>(Desktop / CLI / app-server + hooks)"]
        AGY["Google Antigravity<br/>(App / MCP App / ConversationService + hooks)"]
        EXT["Custom Harnesses via SPI<br/>(~/.codex-agy-bridge/harnesses/*.py)"]
    end

    subgraph CORE["codex-agy-bridge (Zero-Dep Python 3.9+ Core)"]
        REG["HarnessRegistry &amp; Adapter SPI"]
        CONT["Task Continuity Engine<br/>(&lt;task_continuity_capsule&gt; + Git Working-Tree Probe)"]
        SYNC["Chronological Sync &amp; Turn-Grouped Formatter"]
        LOCK["SSH-Style Lease Lock &amp; Auto-Drain FIFO Queue"]
        DAEMON["24/7 Sidecar Daemon (HTTP + SSE + Hub/Spoke Sync)"]
        DB[("bridge.sqlite (WAL v3)<br/>Pointer-Only Index · Lamport Clock")]
    end

    CX <--> REG
    AGY <--> REG
    EXT <--> REG
    REG <--> SYNC
    SYNC <--> CONT
    DAEMON <--> SYNC
    DAEMON <--> LOCK
    SYNC <--> DB
    LOCK <--> DB
```

> **Graceful Offline Fallback**: Even when Antigravity or the Sidecar daemon is closed (for example, running standalone Codex CLI offline), hooks and MCP tools fall back transparently to local SQLite WAL + OS `flock`.

---

## Everyday CLI & MCP Reference

<details>
<summary><b>CLI Commands Cheat Sheet</b></summary>

```bash
# Health diagnostics, pointer-only DB compaction & registered harnesses
./bin/codex-agy-bridge doctor [--compact]
./bin/codex-agy-bridge harnesses
./bin/codex-agy-bridge list [--workspace /path/to/repo] [-q keyword]

# Pair Codex, Antigravity, and/or custom harness sessions
./bin/codex-agy-bridge bind --codex <thread_id> --agy <conversation_id> [--harness claude-code:<id>]

# Seamless handoff (add --resume to auto-synthesize a Task Continuity continuation prompt)
./bin/codex-agy-bridge handoff --shared-id <shared_id> --target codex --resume
./bin/codex-agy-bridge handoff --shared-id <shared_id> --target antigravity -p "Run integration tests"

# Hands-free continuous Auto-Sync & merged project sharing
./bin/codex-agy-bridge auto-sync on|off|status|run
./bin/codex-agy-bridge projects
./bin/codex-agy-bridge sync-project [path-or-project-name] [--dry-run]

# Read merged origin-badged timeline & trigger native mirroring
./bin/codex-agy-bridge timeline --shared-id <shared_id>
./bin/codex-agy-bridge mirror [--shared-id <shared_id>] [--agy-live-push initial_only|always|off]

# Exclusive write lock & deferred queue management
./bin/codex-agy-bridge lock inspect|release|steal <shared_id>
./bin/codex-agy-bridge queue <shared_id> --target codex -m "Verify edge cases next"

# Multi-device sync & standalone Companion Web Console
./bin/codex-agy-bridge device show | set-name "Mac mini"
./bin/codex-agy-bridge remote status | sync
./bin/codex-agy-bridge serve --open
./bin/codex-agy-bridge uninstall [--purge]
```
</details>

<details>
<summary><b>18 MCP Tools Exposed to Codex, Antigravity &amp; MCP Clients</b></summary>

| Category | MCP Tool | Purpose |
| :--- | :--- | :--- |
| **Console & Discovery** | `bridge_open_console` | Opens the **Session Bridge** MCP App in Antigravity (`aux_pane` + `global` sidebar) |
| | `bridge_list_sessions` | Lists paired shared sessions, Codex threads, Antigravity chats, and custom harness sessions |
| | `bridge_read_timeline` | Reads chronological origin-badged turns + `continuity` brief (`after_seq` / `before_seq` pagination) |
| **Continuity & Pairing** | `bridge_handoff` | Switches to Codex, Antigravity, or a custom harness with `<task_continuity_capsule>` & `auto_resume` |
| | `bridge_bind_sessions` / `bridge_unbind_session` | Pairs or detaches native sessions (including `extra_bindings` for 3+ harnesses) |
| | `bridge_mirror_now` | Chronologically splices & mirrors pending peer turns into local native chats |
| **Projects & Auto-Sync** | `bridge_auto_sync` | Toggles hands-free background project/session sync and Antigravity update mode (`initial_only`/`always`/`off`) |
| | `bridge_list_projects` / `bridge_sync_project` | Discovers merged projects (folder / Git repo / same name) and syncs project conversations |
| **Locks & Queue** | `bridge_lock_control` | Inspects, acquires, releases, or force-steals SSH-style exclusive write leases |
| | `bridge_queue_message` | Enqueues, lists, drains (`drain`), or cancels (`cancel`) deferred follow-up messages |
| **Hygiene & Multi-Mac** | `bridge_archive_session` / `bridge_delete_session` / `bridge_cleanup_sessions` | Reversibly archives, deletes, or batch-tidies outdated & duplicate chats (protecting pinned/starred/active chats) |
| | `bridge_sync_now` / `bridge_devices` | Triggers cross-device replication and inspects connected Hub/Spoke devices |
</details>

---

## Documentation & Governance

- **[Extending with Custom Harnesses](./docs/EXTENDING_HARNESSES.md)** — `BaseHarnessAdapter` SPI, `~/.codex-agy-bridge/harnesses/*.py` discovery, hook endpoints, and a full Claude Code adapter.
- **[Architecture Deep Dive](./docs/ARCHITECTURE.md)** — Federated model, Sidecar credential host pattern, lease state machine, and Lamport causal ordering.
- **[Protocol Specification (v2)](./docs/PROTOCOL.md)** — HTTP `/api/sync/*` replication schema, append-only JSONL folder format, and peer-framing spec.
- **[Security Policy](./SECURITY.md)** — Threat model, `<peer_history_data>` indirect prompt-injection sandboxing, loopback/Bearer auth, and secret redaction.
- **[Contributing Guide](./CONTRIBUTING.md)** · **[Code of Conduct](./CODE_OF_CONDUCT.md)** · **[Changelog](./CHANGELOG.md)** · **[MIT License](./LICENSE)**

---

## Acknowledgements

`codex-agy-bridge` is an independent clean-room MIT implementation informed by practical lessons across the open-source coding-agent community:
[AaronWong1999/ccx](https://github.com/AaronWong1999/ccx) ·
[KeeVeeG/multi-agent-bridge](https://github.com/KeeVeeG/multi-agent-bridge) ·
[hitsmaxft/codex-bridge](https://github.com/hitsmaxft/codex-bridge) ·
[khusdasz-cmd/antigravity-codex-bridge](https://github.com/khusdasz-cmd/antigravity-codex-bridge) ·
[pma1999/session-bridge](https://github.com/pma1999/session-bridge)

---

<p align="center">
  Released under the <a href="./LICENSE">MIT License</a> · Crafted for continuous multi-harness &amp; multi-Mac engineering.
</p>
