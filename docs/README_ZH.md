<p align="right">
  <a href="../README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./images/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./images/hero-light.svg">
    <img alt="codex-agy-bridge — 原生会话同步、跨软件无缝任务接续、零重复指针存储与多 Harness 扩展接口" src="./images/hero-dark.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/yangxiaowai/codex-agy-bridge/actions/workflows/ci.yml"><img src="https://github.com/yangxiaowai/codex-agy-bridge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="../CHANGELOG.md"><img src="https://img.shields.io/badge/release-v0.3.0-10B981.svg" alt="Release v0.3.0"></a>
  <a href="../LICENSE"><img src="https://img.shields.io/badge/license-MIT-059669.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B%20(%E9%9B%B6%E4%BE%9D%E8%B5%96)-2563EB.svg" alt="Python 3.9+ Zero Dependencies">
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-64748B.svg" alt="macOS and Linux">
  <a href="./EXTENDING_HARNESSES.md"><img src="https://img.shields.io/badge/harnesses-Codex%20%E2%87%84%20AGY%20%2B%20SPI-D97706.svg" alt="Extensible Multi-Harness SPI"></a>
  <a href="https://m8ven.ai/mcp/yangxiaowai/codex-agy-bridge?s=readme"><img src="https://m8ven.ai/badge/mcp/yangxiaowai/codex-agy-bridge?variant=verified" alt="M8ven Verified"></a>
</p>

<p align="center">
  <b>打通 OpenAI Codex、Google Antigravity 与可扩展智能体 Harness 的联邦会话层：原生聊天窗口按时间序双向同步、切换软件不断活的任务接续胶囊、零重复指针存储、仿 SSH 排他写锁，以及 MacBook Pro ⇄ Mac mini 跨机协同。</b>
</p>

<p align="center">
  <a href="#60-秒快速上手">快速上手</a> ·
  <a href="#为什么做-codex-agy-bridge">解决什么痛点</a> ·
  <a href="#切换软件不断活跨-harness-任务接续">无缝任务接续</a> ·
  <a href="#四大核心体验">核心体验</a> ·
  <a href="#扩充自定义-harness-接口">扩展其他智能体</a> ·
  <a href="#跨设备协同macbook-pro--mac-mini">多机同步</a> ·
  <a href="#命令行与-mcp-工具参考">命令与 MCP 参考</a>
</p>

---

## 为什么做 `codex-agy-bridge`？

日常开发中，我们经常在 **OpenAI Codex** 与 **Google Antigravity**（以及 Claude Code、Gemini CLI、Cursor 等工具）之间切换模型分工，也会在外出用的 **MacBook Pro** 与桌面 **Mac mini** 之间接力开发。没有统一会话层时，每次切换都会打断节奏：

| 常见痛点 | 没有 Bridge 时 | 使用 `codex-agy-bridge` 后 |
| :--- | :--- | :--- |
| **会话历史割裂** | 各软件数据库格式封闭，切过去看不到前因后果 | **原生会话窗口直写同步**：对端对话按真实发生时间穿插写回两边原生窗口，工具步骤自动折叠进对应回复卡片 |
| **切软件导致任务中断** | 遇到额度限制或中途停下时，换软件得重新交代进度 | **任务接续胶囊（`⚡ Resume`）**：自动提炼当前目标、中途打断的工具步骤、未提交 `git status` 改动与 `- [ ]` 待办清单，接手即续做 |
| **双份存储占硬盘** | 传统同步把几百 MB 对话正文再抄一份落盘 | **零重复指针索引存储**：`bridge.sqlite` 仅存轻量 `raw_ref` 指针（**文本重复率直降 99.7%**），展示与同步时直接从源库按需读取 |
| **双端并发改乱代码** | 两款软件或两台电脑同时改同一会话互相覆盖 | **仿 Codex SSH 排他写锁**：双端 Hook 硬拦截写冲突，支持锁定期间安全排队、释放后自动按序派发（Auto-Drain） |
| **多机目录路径不同** | MBP 与 Mac mini 代码路径不同，项目无法对齐 | **Git 指纹 + 智能项目合并**：按同目录、同 Git 仓库或同名项目自动合并，支持 Tailscale/SSH 实时 Hub 或 iCloud 追加日志同步 |
| **只能绑定固定两款软件** | 硬编码脚本无法接入新的 CLI / IDE 智能体 | **可扩展多 Harness SPI**：往 `~/.codex-agy-bridge/harnesses/` 放入零依赖 `*.py` 插件即可接入 Claude Code、Gemini CLI、Cursor 等 |

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./images/provenance-preview-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./images/provenance-preview-light.svg">
    <img alt="Session Bridge 控制台：顶部任务接续横幅、回合内折叠工具调用摘要与来源徽章时间线" src="./images/provenance-preview-dark.svg" width="100%">
  </picture>
</p>

---

## 四大核心体验

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>⚡ 切换软件不断活（Task Continuity）</h3>
      <p>不论是额度耗尽、中途打断还是主动换模型审代码，Bridge 都会结合对话历史与实时 <code>git status --porcelain</code> 生成结构化 <code>&lt;task_continuity_capsule&gt;</code>，让下一个模型保留磁盘上已完成的部分修改，精准接续剩余的 <code>- [ ]</code> 任务。</p>
    </td>
    <td width="50%" valign="top">
      <h3>📖 舒服自然的原生阅读体验</h3>
      <p>告别杂乱的同步日志：工具调用与阶段进度自动折叠在每轮助手回复的 <code>&lt;details&gt;</code> 中，冗长路径精简为紧凑文件名；历史对话严格按发生时间穿插重排；Antigravity 默认采用静默更新策略（<b>日常后台同步零蓝点打扰</b>），控制台原生支持响应式 GFM 表格与安全链接。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🗂️ 项目级自动合并 + Auto-Sync 免维护</h3>
      <p>拨开顶栏 <b>Auto-Sync</b> 开关后全程无需手动点同步。同目录、同 Git 仓库或同名的项目自动合并（同目录异名并排展示双端名称与本机真实软件图标；原生侧边栏本端会话零前缀，仅跨端会话标示极简 <code>❖</code> / <code>✦</code> / <code>⇄</code> 符号），后台同步 <b>0 LLM Token 消耗</b>。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🔌 多 Harness 扩展接口 + 7×24 常驻稳定</h3>
      <p>100% Python 3.9+ 标准库实现（<b>零第三方依赖</b>）。预留标准 <code>BaseHarnessAdapter</code> 协议供社区自由扩展新智能体；守护进程常驻内存仅 ~34 MB、空闲 CPU &lt;1%，内置单实例锁、1 MB 日志自动轮转与每 6 小时非阻塞 WAL 自愈维护。</p>
    </td>
  </tr>
</table>

---

## 切换软件不断活：跨 Harness 任务接续

当某个模型在执行中途停下（例如遇到限流、手动中断，或你想切到另一个更擅长前端/测试的模型继续收尾），`codex-agy-bridge` 传递的不只是聊天文本，而是**完整的可执行现场**：

```mermaid
sequenceDiagram
    autonumber
    participant Dev as "开发者"
    participant CX as "Harness A (如 Codex)"
    participant BR as "Session Bridge (任务接续引擎)"
    participant AG as "Harness B (如 Antigravity / 自定义)"

    Dev->>CX: "重构 JWT 中间件并补齐刷新令牌单测"
    CX->>CX: 已修改 auth.py 与 middleware.py（中途限流或手动停止）
    CX-->>BR: 增量索引事件指针 + 识别 interrupted_mid_turn 状态
    Dev->>BR: 点击控制台「⚡ Resume in AGY」或执行 `handoff --resume`
    BR->>BR: 探测实时 `git status` 未提交文件 + 提取当前目标与 `- [ ]` 待办项
    BR->>AG: 注入 `<task_continuity_capsule>` + `<peer_history_data>` + 续做指令
    AG->>AG: 先检查磁盘已有改动，跳过已完成步骤，直接补完剩余测试
```

- **安全沙箱防提示词注入**：对端历史工具输出严格隔离在只读 `<peer_history_data>` 标签内，而高可信任务状态（活跃目标、中断标记、工作区未提交文件、待办清单）由 `<task_continuity_capsule>` 结构化承载。
- **三种一键接力方式**：在控制台点击 **`⚡ Resume`** 按钮、让模型调用 MCP `bridge_handoff(target_app="antigravity", auto_resume=True)`，或在终端执行 `./bin/codex-agy-bridge handoff --target codex --resume`。

---

## 运行质量与资源占用实测

全程坚持**只读采集 + 官方接口集成**（Codex 原生 SQLite 与 Antigravity `.db` 严格只读，通过 Codex 官方 `app-server` `thread/resume` 投影器、`ConversationService`、`agentapi` 与标准 Hooks 协同，绝不篡改签名 `.app` 或私有 `.pb` 文件）：

| 指标维度 | 实测表现 | 核心工程机制 |
| :--- | :--- | :--- |
| **`bridge.sqlite` 重复正文占用** | **0 字节重复落盘**（*减少 99.7%*） | 零重复指针账本（仅存 `raw_ref` 与 64 字节防回环哈希），按需从源库直读 |
| **常驻内存与空闲 CPU** | **~34 MB RSS** · **&lt; 1% CPU** | O(1) 最右序号 B-Tree 探针、SQLite JSON 瘦身投影、`(mtime_ns, size)` 缓存 |
| **控制台列表刷新延迟（60 会话）** | **~20 ms**（*项目合并 ~14 ms*） | 4 条批量 SQL 消除 N+1 查询、5 秒会话状态缓存、45 秒 Git 上下文缓存 |
| **7×24 小时常驻自愈** | **无句柄/日志膨胀** | `daemon-singleton.lock` 单实例锁、1 MB 日志原子轮转、SSE 队列上限淘汰、6 小时 WAL 自动维护 |
| **外部运行时依赖** | **0 个第三方包** | 纯 macOS / Linux 系统自带 Python 3.9+ 标准库 + 预编译单文件前端 `ui/app.html` |

---

## 60 秒快速上手

### 1. 单机一键安装

**一行命令安装**（安装前可随时审阅 [install.sh](../install.sh)）：

```bash
curl -fsSL https://raw.githubusercontent.com/yangxiaowai/codex-agy-bridge/main/install.sh | sh
```

<details>
<summary><b>或手动克隆仓库并通过 <code>--dry-run</code> 预览写入路径</b></summary>

```bash
git clone https://github.com/yangxiaowai/codex-agy-bridge.git
cd codex-agy-bridge

# 只读预览将触碰的配置路径
./bin/codex-agy-bridge install --dry-run

# 安装 Antigravity 插件并注册 Codex Hooks & MCP（仅在配置有变化时备份 ~/.codex 文件）
./bin/codex-agy-bridge install        # 本地二次开发可加 `--dev` 软链模式
./bin/codex-agy-bridge doctor
```
</details>

> [!NOTE]
> **首次启用只需两步：**
> 1. **Antigravity App**：打开 **Plugins → Installed**，确认 **Codex ⇄ Antigravity Session Bridge** 及其 Sidecar 已启用；从左侧栏或右侧 `+` 面板打开 **Session Bridge** 并开启顶栏 **`Auto-Sync`**。
> 2. **Codex Desktop / CLI**：下次启动 Codex 时在 *"Hooks need review"* 提示中点一次 **Trust**，即可激活自动写锁与增量同步。

---

## 跨设备协同（MacBook Pro ⇄ Mac mini）

### 模式 A：Hub-Spoke 实时同步 + 跨机全局强排他锁 *(推荐)*

```bash
# 1. 在常驻主机 Mac mini（Hub）上初始化并启动：
./bin/codex-agy-bridge remote init-hub --name "Mac mini" --host 0.0.0.0 --port 7788
./bin/codex-agy-bridge serve --host 0.0.0.0 --port 7788   # 或直接由 Antigravity Sidecar 托管

# 2. 在随身主机 MacBook Pro（Spoke，通过 Tailscale 或局域网）接入：
./bin/codex-agy-bridge remote join http://<mac-mini-ip>:7788 --token <上方生成的TOKEN> --name "MacBook Pro"
```

<details>
<summary><b>不想暴露任何局域网端口？使用纯加密 SSH 隧道连接</b></summary>

```bash
# 1. Mac mini 仅绑定本机回环 127.0.0.1：
./bin/codex-agy-bridge remote init-hub --name "Mac mini" --host 127.0.0.1 --port 7788
./bin/codex-agy-bridge serve --host 127.0.0.1 --port 7788

# 2. MacBook Pro 建立 SSH 端口转发并接入：
./bin/codex-agy-bridge remote tunnel mac-mini --local-port 7788 --remote-port 7788
./bin/codex-agy-bridge remote join http://127.0.0.1:7788 --token <TOKEN> --ssh mac-mini --name "MacBook Pro"
```
</details>

### 模式 B：零网络配置云盘目录同步 *(iCloud Drive / Syncthing / Dropbox)*

每台设备仅向各自的 `devices/<device_id>.events.jsonl` 追加事件，**绝不跨云盘同步 SQLite 数据库**，彻底杜绝云盘冲突坏库：

```bash
./bin/codex-agy-bridge device set-name "MacBook Pro"   # 另一台设为 "Mac mini"
./bin/codex-agy-bridge remote folder "$HOME/Library/Mobile Documents/com~apple~CloudDocs/codex-agy-bridge"
```

---

## 扩充自定义 Harness 接口

`codex-agy-bridge` 内置零依赖 **`BaseHarnessAdapter` SPI**。只需在 `~/.codex-agy-bridge/harnesses/` 放入一个 `*.py` 文件并实现 4 个基础方法，即可把 **Claude Code**、**Gemini CLI**、**Cursor**、**Windsurf**、**Aider** 或团队内部 Agent 接入同一套联邦会话体系：

```python
# ~/.codex-agy-bridge/harnesses/claude_code.py
from codex_agy_bridge.harness import BaseHarnessAdapter, HarnessCapabilities, HarnessSpec

class ClaudeCodeHarness(BaseHarnessAdapter):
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

保存后无需改动任何核心代码，`./bin/codex-agy-bridge harnesses`、控制台配对弹窗、底栏 `Continue in …` 切换按钮、零重复指针按需加载与 `<task_continuity_capsule>` 任务接续全部自动生效。
👉 **完整接口规范与可直接复制使用的 Claude Code 适配器源码**：**[docs/EXTENDING_HARNESSES.md](./EXTENDING_HARNESSES.md)**

---

## 系统架构总览

```mermaid
flowchart TB
    subgraph HARNESSES["已接入的智能体 Harnesses"]
        CX["OpenAI Codex<br/>(Desktop / CLI / app-server + Hooks)"]
        AGY["Google Antigravity<br/>(App / MCP App / ConversationService + Hooks)"]
        EXT["第三方扩展 Harnesses (SPI)<br/>(~/.codex-agy-bridge/harnesses/*.py)"]
    end

    subgraph CORE["codex-agy-bridge (零依赖 Python 3.9+ 核心)"]
        REG["HarnessRegistry 多智能体注册表"]
        CONT["Task Continuity 任务接续引擎<br/>(&lt;task_continuity_capsule&gt; + Git 工作区探针)"]
        SYNC["时间序穿插引擎 &amp; 回合折叠格式化器"]
        LOCK["仿 SSH 排他租约锁 &amp; 自动排空队列"]
        DAEMON["7×24 常驻 Sidecar 守护进程 (HTTP + SSE + Hub/Spoke)"]
        DB[("bridge.sqlite (WAL v3)<br/>零重复指针索引 · Lamport 逻辑时钟")]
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

> **离线无感降级**：即使关闭 Antigravity 或后台守护进程（例如断网单独使用 Codex CLI），双端 Hooks 与 MCP 工具也会自动回退至本地 SQLite WAL + OS `flock` 直接读写，绝不阻塞正常工作。

---

## 命令行与 MCP 工具参考

<details>
<summary><b>CLI 常用命令速查表</b></summary>

```bash
# 环境体检、数据库紧缩与查看已注册的 Harness 适配器
./bin/codex-agy-bridge doctor [--compact]
./bin/codex-agy-bridge harnesses
./bin/codex-agy-bridge list [--workspace /path/to/repo] [-q 关键词]

# 绑定双端或多 Harness 会话
./bin/codex-agy-bridge bind --codex <thread_id> --agy <conv_id> [--harness claude-code:<id>]

# 跨软件无缝切换（加 --resume 自动合成任务接续指令，不中断当前任务）
./bin/codex-agy-bridge handoff --shared-id <shared_id> --target codex --resume
./bin/codex-agy-bridge handoff --shared-id <shared_id> --target antigravity -p "继续跑完集成测试"

# 全自动双向同步开关与合并项目管理
./bin/codex-agy-bridge auto-sync on|off|status|run
./bin/codex-agy-bridge projects
./bin/codex-agy-bridge sync-project [项目路径或名称] [--dry-run]

# 查看回合聚合时间线与触发原生聊天窗口镜像
./bin/codex-agy-bridge timeline --shared-id <shared_id>
./bin/codex-agy-bridge mirror [--shared-id <shared_id>] [--agy-live-push initial_only|always|off]

# 仿 SSH 排他写锁管理与锁定期间安全排队
./bin/codex-agy-bridge lock inspect|release|steal <shared_id>
./bin/codex-agy-bridge queue <shared_id> --target codex -m "锁释放后自动执行的后续指令"

# 多机状态与独立伴生 Web 控制台
./bin/codex-agy-bridge device show | set-name "Mac mini"
./bin/codex-agy-bridge remote status | sync
./bin/codex-agy-bridge serve --open
./bin/codex-agy-bridge uninstall [--purge]
```
</details>

<details>
<summary><b>向 Codex、Antigravity 与 MCP 客户端暴露的 18 个工具</b></summary>

| 分类 | MCP 工具名 | 核心用途 |
| :--- | :--- | :--- |
| **控制台与检索** | `bridge_open_console` | 在 Antigravity 左侧全局栏或右侧面板打开 **Session Bridge** 控制台 |
| | `bridge_list_sessions` | 列出已配对共享会话、Codex 线程、Antigravity 对话及第三方 Harness 会话 |
| | `bridge_read_timeline` | 按序号分页读取时间线与 `continuity` 任务接续摘要（支持自动识别当前调用方会话） |
| **任务接续与配对** | `bridge_handoff` | 携带 `<task_continuity_capsule>` 切换至目标软件，支持 `auto_resume=True` 一键续做未完任务 |
| | `bridge_bind_sessions` / `bridge_unbind_session` | 绑定或解绑多端会话（支持 `extra_bindings` 扩展第 3+ 个智能体） |
| | `bridge_mirror_now` | 立即按发生时间序穿插镜像对端最新轮次至本地原生聊天窗口 |
| **项目与自动同步** | `bridge_auto_sync` | 开关后台免维护自动同步及 Antigravity 静默更新策略（`initial_only` / `always` / `off`） |
| | `bridge_list_projects` / `bridge_sync_project` | 查看同目录/同仓库/同名自动合并的共享项目并批量同步旗下会话 |
| **排他锁与排队** | `bridge_lock_control` | 查看、获取、释放或强制接管共享会话的排他写锁 |
| | `bridge_queue_message` | 锁定期间安全入队、查看、立即排空（`drain`）或取消（`cancel`）排队消息 |
| **整理与跨机同步** | `bridge_archive_session` / `bridge_delete_session` / `bridge_cleanup_sessions` | 可逆归档、删除或批量清理过期与重复副本（自动保护置顶/星标/运行中/当前活跃会话） |
| | `bridge_sync_now` / `bridge_devices` | 立即触发跨机同步并查看 Hub / Spoke 在线设备拓扑 |
</details>

---

## 文档体系与开源治理

- **[多 Harness 扩展开发指南](./EXTENDING_HARNESSES.md)** — `BaseHarnessAdapter` 接口契约、插件自动发现机制、Hook 接入规范及完整 Claude Code 适配器实现。
- **[架构深度解析](./ARCHITECTURE.md)** — 联邦存储模型、Sidecar 凭据宿主模式、租约状态机与 Lamport 因果时钟。
- **[同步与锁协议规范 (v2)](./PROTOCOL.md)** — HTTP `/api/sync/*` 增量报文结构、云盘 JSONL 追加格式与对端消息封装协议。
- **[安全策略与威胁模型](../SECURITY.md)** — `<peer_history_data>` 间接提示词注入隔离、本地回环 Bearer 鉴权与密钥脱敏机制。
- **[贡献指南](../CONTRIBUTING.md)** · **[行为准则](../CODE_OF_CONDUCT.md)** · **[更新日志](../CHANGELOG.md)** · **[MIT 开源协议](../LICENSE)**

---

## 设计致谢

本项目为基于 MIT 协议的独立自研实现，设计过程中借鉴了开源智能体社区的诸多宝贵实践：
[AaronWong1999/ccx](https://github.com/AaronWong1999/ccx) ·
[KeeVeeG/multi-agent-bridge](https://github.com/KeeVeeG/multi-agent-bridge) ·
[hitsmaxft/codex-bridge](https://github.com/hitsmaxft/codex-bridge) ·
[khusdasz-cmd/antigravity-codex-bridge](https://github.com/khusdasz-cmd/antigravity-codex-bridge) ·
[pma1999/session-bridge](https://github.com/pma1999/session-bridge)

---

<p align="center">
  基于 <a href="../LICENSE">MIT License</a> 开源发布 · 为多智能体与多 Mac 连续开发流打造。
</p>
