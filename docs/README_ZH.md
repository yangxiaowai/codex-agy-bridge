<p align="right">
  <a href="../README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./images/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./images/hero-light.svg">
    <img alt="codex-agy-bridge — 联邦会话共享、仿 SSH 排他写锁与跨设备协同同步" src="./images/hero-dark.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/yangxiaowai/codex-agy-bridge/actions/workflows/ci.yml"><img src="https://github.com/yangxiaowai/codex-agy-bridge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="../LICENSE"><img src="https://img.shields.io/badge/license-MIT-10B981.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B%20(%E9%9B%B6%E4%BE%9D%E8%B5%96)-3B82F6.svg" alt="Python 3.9+ Zero Dependencies">
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-64748B.svg" alt="macOS and Linux">
  <a href="./PROTOCOL.md"><img src="https://img.shields.io/badge/protocol-v2%20%E8%A7%84%E8%8C%83-F59E0B.svg" alt="Protocol v2 Spec"></a>
  <a href="https://m8ven.ai/mcp/yangxiaowai/codex-agy-bridge?s=readme"><img src="https://m8ven.ai/badge/mcp/yangxiaowai/codex-agy-bridge?variant=verified" alt="M8ven Verified"></a>
</p>

<p align="center">
  <b>将 OpenAI Codex 与 Google Antigravity 的对话直接双向同步到两边原生会话窗口中：带清晰软件/设备来源标识、共享模型上下文与记忆、仿 Codex SSH 排他写锁，并支持 MacBook Pro ⇄ Mac mini 跨设备协同开发。</b>
</p>

---

## 为什么做 `codex-agy-bridge`？

当你同时使用 **OpenAI Codex** 和 **Google Antigravity**，或者在 **MacBook Pro** 和 **Mac mini** 之间切换干活时，往往会遇到这些痛点：

| 痛点 | 没有 Bridge 时 | 使用 `codex-agy-bridge` 后 |
| :--- | :--- | :--- |
| **历史记录割裂** | Codex 和 Antigravity 各自存储，格式完全不兼容 | **原生会话内直写同步**：对端消息直接出现在 Codex 和 Antigravity 的原生聊天窗口中，每条清楚标明 `[软件 · @设备 · #短ID · 模型 · git]` 来源 |
| **切换中断任务** | 额度用尽、中途打断或换模型时，需要手动复制上下文重新解释进度 | **零 Token 共享记忆 + 任务接续胶囊（`<task_continuity_capsule>`）**：自动提取当前目标、中途打断的工具步骤、工作区未提交 `git status` 改动与 `- [ ]` 待办清单，切换软件后直接接续完成 |
| **难以扩展其他工具** | 点对点死绑定脚本无法接入 Claude Code、Gemini CLI、Cursor 等 | **可扩展多 Harness 适配器接口（SPI）**：只需在 `~/.codex-agy-bridge/harnesses/` 放入零依赖 `*.py` 插件即可接入新智能体并共享指针索引与写锁 |
| **并发写冲突** | 两款软件或两台电脑同时对同一任务发指令，互相踩工作区 | **仿 Codex SSH 排他写锁**：双端 Hook 硬拦截正在运行的共享会话（支持安全排队、TTL 防僵尸锁与一键强释） |
| **多机路径不一致** | MBP 和 Mac mini 的本地代码目录路径不同，会话对不上号 | **跨设备协同 + 自动原生镜像**：通过标准化的 Git `repo_fingerprint` 跨路径匹配仓库，支持 Hub-Spoke / iCloud 同步并在到达后自动写回本机 Codex 原生对话 |
| **篡改原生库风险** | 强行改写原生 Protobuf/SQLite 一升级就崩溃或丢数据 | **严格安全集成**：Antigravity `.db` 与 Codex SQLite 均严格只读，仅通过 Codex 官方 `thread/resume` 投影器、`ConversationService`、`agentapi` 与 Hooks 完成 |

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./images/provenance-preview-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./images/provenance-preview-light.svg">
    <img alt="统一来源徽章时间线与排他写锁状态条示意" src="./images/provenance-preview-dark.svg" width="100%">
  </picture>
</p>

---

## 核心特性

- **跨 Harness 无缝任务接续（`<task_continuity_capsule>` + 一键 `⚡ Resume`）**：
  - 切换软件或模型（包括因限流或中途停止导致未完成的回合）不再中断任务：自动提炼结构化**任务接续胶囊**（包含用户当前目标、`interrupted_mid_turn` 中断检测、已完成/未完成 `- [ ]` 检查项、最近改动文件以及实时 `git status --porcelain` 未提交文件状态），配合控制台顶部的任务接续横幅与 **`⚡ Resume`** 按钮（`bridge_handoff(auto_resume=True)` / `handoff --resume`），让接手模型保留已有改动并直接把剩余工作做完。
- **可扩展多 Harness 适配器协议（`HarnessAdapter` / `HarnessRegistry`）**：
  - 内置标准多智能体 SPI（`BaseHarnessAdapter`），第三方开发者只需在 `~/.codex-agy-bridge/harnesses/` 放入单个 `*.py` 插件即可扩充同步 **Claude Code**、**Gemini CLI**、**Cursor**、**Windsurf**、**Aider** 等会话（自动享受零重复指针加载、来源图标与排他写锁）。详见 **[多 Harness 扩展开发指南](./EXTENDING_HARNESSES.md)**。
- **高可读性回合聚合时间线 + 响应式 GFM 表格**：
  - 将工具调用摘要自动折叠聚合进对应助手回答卡片内（不再拆散成零碎的 `TOOL_SUMMARY` 卡片），文件改动精简为紧凑文件名，并在控制台原生支持粘性表头 GFM Markdown 数据表格与安全可点击链接。
- **一键「Auto-Sync 自动同步」开关（零手动干预）**：
  - 在控制台顶栏一键打开 **`Auto-Sync`** 开关（或执行 `./bin/codex-agy-bridge auto-sync on` / MCP `bridge_auto_sync`），后台守护进程会每隔 20 秒（可调）自动发现并双向同步两边所有活跃项目与会话：零 LLM Token、严格幂等、不抢占正在运行的 Codex 写锁，全程无需再手动点同步！
- **跨端共享项目自动合并 + Codex / Antigravity 定制矢量小图标**：
  - **智能项目合并**：自动读取 Codex（`projects`/`project_roots` + 官方 `project/create`）与 Antigravity（`project_id` + 工作区目录），按**相同文件夹**、**相同 Git 仓库**或**相同项目名称**自动合并为共享项目（并支持跨 MBP ⇄ Mac mini 同步）：
    - **同目录不同名称**：合并为一个共享项目，并用各自小图标**分别展示两款软件中的不同名字**；
    - **同名称（即使路径不同）**：自动合并为同一个共享项目，**直接展示那一个相同的名称**并关联全部目录。
  - **本机真实软件图标 + 极简外源微标**：Session Bridge 控制台运行时自动提取本机已安装的 **Codex** 与 **Antigravity** 真实软件图标（带 MIT 矢量 SVG 兜底，双端均有编辑时并排展示**双图标**）；原生软件侧边栏对本端原生会话保持零前缀干净标题，仅对跨软件同步会话标示极简符号（Antigravity 中来自 Codex 标 `❖`，Codex 中来自 Antigravity 标 `✦`，双端共同编辑自动升级为 **`⇄`**）。
- **原生会话窗口直接同步与严格时间序穿插（`v0.2.0`）**：
  - **同步到 Codex 原生会话（按真实发生时间穿插 · 零 Token）**：当 Antigravity（或另一台 Mac 上的 Codex）完成回复且本机配对的 Codex 线程空闲时，Bridge 将标准轮次记录精准**按发生时间顺序插入对应轮次边界**（而非简单堆在最底部），同步对齐历史时间戳（`created_at`/`updated_at`/`recency_at`）并调用 `codex app-server` 的 `thread/resume` 自动重建投影。若当前 Codex 标签页正持有写锁则安全延后，空闲后自动重排自愈。
  - **同步到 Antigravity 原生会话（原生多轮对话气泡 + 零蓝点静默更新模式）**：通过零 Token `CreateConversation` + `PreInvocation` 短路一次性渲染真实交替的「用户提问 ⇄ 折叠工具/阶段进度 `<details>` ⇄ 助手最终回答」原生多轮对话，并提供三档后台策略（默认 `initial_only` 首次填充后静默同步、彻底告别频繁蓝点打扰，也可切换 `always` 实时推送或 `off`）。
- **零重复指针索引存储 + 低内存增量引擎 + 零运行时依赖**：100% 基于 Python 3.9+ 标准库（`/usr/bin/python3`）+ 单文件预编译前端 `ui/app.html`。本地对话正文**不再在 `bridge.sqlite` 中重复存储第二份**（默认 `pointer_only_events = True`）：`bridge.sqlite` 仅保存轻量级 `raw_ref` 指针与防回环哈希（磁盘占用直降 80%+），同步、时间线查看或跨机导出时直接从源端数据库（Codex `thread_history_1.sqlite` / Antigravity `transcript.jsonl`）按需加载到对端；配合 O(1) 序号探针、SQLite JSON 瘦身投影与 Sidecar 自动热重载（`doctor --compact`），磁盘、内存与 CPU 占用均保持极低水平。
- **双端硬拦截排他锁（仿 Codex SSH 锁并修复僵尸锁痛点）**：
  - **Antigravity 侧**：`PreInvocation` Hook 在冲突时返回 `terminationBehavior: "terminate"` 直接阻断调用。
  - **Codex 侧**：`UserPromptSubmit` Hook 在冲突时返回 `decision: "block"` 硬阻断，放行时自动补全任何尚未镜像的增量上下文。
  - **防死锁机制**：OS `fcntl.flock` + 心跳 TTL + 15 秒启动宽限期 + 仅限本机的 PID/原生状态探针。
- **双模统一控制台 UI**：
  - **Antigravity 内嵌 MCP App**：基于 `@modelcontextprotocol/ext-apps`，同时挂载到左侧全局栏（`global`）与右侧辅助面板（`aux_pane`），自动继承宿主深浅色主题。
  - **Codex 伴生 Web 控制台**：本地 `http://127.0.0.1:<port>/` 实时 SSE 推送视图，方便在 Codex Desktop 或 SSH 终端旁随时查看合流记录与锁状态。
- **双传输跨设备同步**：
  - **Hub-Spoke 实时模式（Tailscale / 局域网 / SSH 隧道）**：由常驻主机（如 **Mac mini**）担任权威锁中心与同步 Hub，并在收到 MBP 推送的新对话后自动镜像到 Mac mini 本机的配对 Codex 会话中。
  - **共享目录模式（iCloud Drive / Syncthing / Dropbox）**：每台设备只追加写入自己的 `devices/<device_id>.events.jsonl`，**绝不同步 `.sqlite`**，彻底避免云盘冲突坏库。
- **安全与隐私隔离**：跨模型工具输出采用 `<peer_history_data>` 只读数据隔离（防间接提示词注入）、确定性 `bridge-sync-*` 与 HTML 注释反回环护栏、密钥自动脱敏与 `0600` Bearer Token 鉴权。详见 [SECURITY.md](../SECURITY.md)。

---

## 60 秒快速上手

### 1. 单机安装

**一行命令安装**（可先审查 [install.sh](../install.sh)）：
```bash
curl -fsSL https://raw.githubusercontent.com/yangxiaowai/codex-agy-bridge/main/install.sh | sh
```

<details>
<summary><b>或手动克隆并通过 <code>--dry-run</code> 预览安装路径</b></summary>

```bash
git clone https://github.com/yangxiaowai/codex-agy-bridge.git
cd codex-agy-bridge

# 先 dry-run 预览将写入的所有路径
./bin/codex-agy-bridge install --dry-run

# 一键安装（自动备份已有 ~/.codex/hooks.json 与 config.toml，不触碰 Antigravity config.json）
./bin/codex-agy-bridge install        # 本地开发可加 --dev 软链安装
./bin/codex-agy-bridge doctor
```
</details>

> [!NOTE]
> **首次启用提示：**
> 1. **Antigravity App**：打开 **Plugins → Installed**，确认 **Codex ⇄ Antigravity Session Bridge** 及其 **Session Bridge Daemon** Sidecar 已启用，即可从左侧栏或右侧 `+` 面板打开 **Session Bridge**。
> 2. **Codex Desktop / CLI**：下次打开 Codex 时，在 *"Hooks need review"* 弹窗点一次 **Trust** 即可激活自动锁与增量同步。

### 2. 开启跨设备协同（MacBook Pro ⇄ Mac mini）

#### 模式 A：Hub-Spoke 实时同步 + 跨机全局强排他锁（推荐）

```bash
# 1. 在 Mac mini（Hub）上初始化并启动服务：
./bin/codex-agy-bridge remote init-hub --name "Mac mini" --host 0.0.0.0 --port 7788
./bin/codex-agy-bridge serve --host 0.0.0.0 --port 7788   # 或重启 Antigravity Sidecar

# 2. 在 MacBook Pro（Spoke）上通过 Tailscale / 局域网直连：
./bin/codex-agy-bridge remote join http://<mac-mini-ip>:7788 --token <上方生成的TOKEN> --name "MacBook Pro"
```

<details>
<summary><b>不想暴露局域网端口？使用加密 SSH 隧道连接</b></summary>

```bash
# 1. Mac mini 仅监听回环地址 127.0.0.1：
./bin/codex-agy-bridge remote init-hub --name "Mac mini" --host 127.0.0.1 --port 7788
./bin/codex-agy-bridge serve --host 127.0.0.1 --port 7788

# 2. MacBook Pro 建立 SSH 端口转发并接入：
./bin/codex-agy-bridge remote tunnel mac-mini --local-port 7788 --remote-port 7788
./bin/codex-agy-bridge remote join http://127.0.0.1:7788 --token <TOKEN> --ssh mac-mini --name "MacBook Pro"
```
</details>

#### 模式 B：共享目录同步（iCloud Drive / Syncthing，零网络配置，可与模式 A 叠加做离线备份）

```bash
# 在 MacBook Pro 与 Mac mini 上分别命名并指向同一个同步目录：
./bin/codex-agy-bridge device set-name "MacBook Pro"   # 另一台设为 "Mac mini"
./bin/codex-agy-bridge remote folder "$HOME/Library/Mobile Documents/com~apple~CloudDocs/codex-agy-bridge"
```

---

## 常用命令速查

```bash
./bin/codex-agy-bridge doctor [--compact]                               # 环境与服务体检（--compact 一键紧缩数据库并清理旧锁）
./bin/codex-agy-bridge harnesses                                        # 查看已注册的内置与第三方自定义 Harness 适配器
./bin/codex-agy-bridge list [--workspace /path/to/repo] [-q 关键词]      # 查看共享与单端会话
./bin/codex-agy-bridge bind --codex <id> --agy <id> [--harness kind:id] # 绑定双端或多 Harness 会话
./bin/codex-agy-bridge timeline --shared-id <shared_id>                 # 查看带来源徽章的合流记录
./bin/codex-agy-bridge lock inspect|release|steal <shared_id>           # 查看/释放/抢占排他写锁
./bin/codex-agy-bridge queue <shared_id> --target codex -m "后续指令"    # 锁定期间安全排队
./bin/codex-agy-bridge auto-sync on|off|status|run                      # 开启/关闭/查看全自动双向同步（也可在界面顶部直接拨动开关）
./bin/codex-agy-bridge projects                                         # 查看自动合并后的共享项目列表（支持同目录异名/同名合并）
./bin/codex-agy-bridge sync-project [项目路径或名称] [--dry-run]          # 一键共享项目并同步旗下会话，自动分入折叠分组并标记 ❖/✦/⇄ 极简符号
./bin/codex-agy-bridge handoff --shared-id <id> --target codex --resume # 一键生成任务接续指令并无缝切换软件继续完成任务
./bin/codex-agy-bridge mirror [--shared-id <shared_id>] [--push-agy]    # 立即触发本地原生会话镜像与时间戳对齐
./bin/codex-agy-bridge mirror --agy-live-push on|off                    # 开关 Antigravity 零 Token 即时内容填充（默认已开启）
./bin/codex-agy-bridge remote status / sync                             # 查看多机状态或立即同步
./bin/codex-agy-bridge serve --open                                     # 打开独立伴生 Web 控制台
./bin/codex-agy-bridge uninstall [--purge]                              # 干净卸载
```

---

## 相关文档与开源协议

- **[架构深度解析](./ARCHITECTURE.md)** · **[多 Harness 扩展开发指南](./EXTENDING_HARNESSES.md)** · **[同步与锁协议规范 v2](./PROTOCOL.md)**
- **[安全策略与威胁模型](../SECURITY.md)** · **[贡献指南](../CONTRIBUTING.md)** · **[行为准则](../CODE_OF_CONDUCT.md)** · **[更新日志](../CHANGELOG.md)** · **[MIT 开源协议](../LICENSE)**

## 设计致谢

本项目为基于 MIT 协议的独立自研实现，设计过程中充分学习了以下开源社区项目的实战经验：
[AaronWong1999/ccx](https://github.com/AaronWong1999/ccx) · [KeeVeeG/multi-agent-bridge](https://github.com/KeeVeeG/multi-agent-bridge) · [hitsmaxft/codex-bridge](https://github.com/hitsmaxft/codex-bridge) · [khusdasz-cmd/antigravity-codex-bridge](https://github.com/khusdasz-cmd/antigravity-codex-bridge) · [pma1999/session-bridge](https://github.com/pma1999/session-bridge)
