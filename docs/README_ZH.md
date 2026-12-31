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
| **切换丢失记忆** | 额度用尽或换模型时，需要手动复制上下文重新解释背景 | **零 Token 共享模型记忆**：Antigravity 对话原生投影进 Codex 历史气泡与模型上下文，Antigravity 内联渲染完整同步卡片并写入模型轨迹记忆 |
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

- **一键「Auto-Sync 自动同步」开关（零手动干预）**：
  - 在控制台顶栏一键打开 **`Auto-Sync`** 开关（或执行 `./bin/codex-agy-bridge auto-sync on` / MCP `bridge_auto_sync`），后台守护进程会每隔 20 秒（可调）自动发现并双向同步两边所有活跃项目与会话：零 LLM Token、严格幂等、不抢占正在运行的 Codex 写锁，全程无需再手动点同步！
- **跨端共享项目自动合并 + Codex / Antigravity 定制矢量小图标**：
  - **智能项目合并**：自动读取 Codex（`projects`/`project_roots` + 官方 `project/create`）与 Antigravity（`project_id` + 工作区目录），按**相同文件夹**、**相同 Git 仓库**或**相同项目名称**自动合并为共享项目（并支持跨 MBP ⇄ Mac mini 同步）：
    - **同目录不同名称**：合并为一个共享项目，并用各自小图标**分别展示两款软件中的不同名字**；
    - **同名称（即使路径不同）**：自动合并为同一个共享项目，**直接展示那一个相同的名称**并关联全部目录。
  - **清爽缩略图标（告别粗糙圆球）**：Session Bridge 控制台内全部采用精致的定制 **Codex** 与 **Antigravity** 矢量小图标（SVG），双端均有编辑或合并时自动并排展示**双图标**；原生软件侧边栏标题采用极简清爽的 `[Codex]`、`[AGY]` 微标，一旦双端都有编辑记录即自动联动升级为 **`[Codex·AGY]`**！
- **原生会话窗口直接同步（`v0.2.0`）**：
  - **同步到 Codex 原生会话（默认开启 · 零 Token）**：当 Antigravity（或另一台 Mac 上的 Codex）完成一轮回复且本机配对的 Codex 线程空闲时，Bridge 按 Codex 官方 rollout 格式追加标准轮次记录并调用 `codex app-server` 的 `thread/resume`，由 **Codex 自己的投影器** 自动生成 `thread_history_1.sqlite` 索引。你在 Codex Desktop/CLI 中打开该会话即可**直接看到带 `[Antigravity · @MacBook Pro · #短ID]` 徽章的原生聊天气泡**，并且模型已自带完整记忆，可直接接着往下聊（不改写 Codex SQLite、无回环重复、无重复注入；若 Codex 正在运行持有写锁，则安全延后并在下一次发消息时通过 `UserPromptSubmit` 自动注入上下文）。
  - **同步到 Antigravity 原生会话（内联完整卡片 + 可选零 Token 实时推送）**：严格不篡改 Antigravity 私有 Protobuf `.db`；`SessionStart` 与 `PreInvocation` 会通过 `systemMessage.metadata.user_markdown` 在 Antigravity 聊天画布内联渲染完整的 `` `Codex` `` 同步对话卡片（包含完整用户提问、Codex 回复、修改文件与设备/Git 标识），同时将 `<peer_session_sync>` 持久化到模型上下文中。支持可选开启即时推送（`codex-agy-bridge mirror --agy-live-push on`）：通过 Sidecar `agentapi send-message --as-user` 触发 `PreInvocation` 零 Token 短路（`terminationBehavior: "terminate"`），空闲时实时把 Codex 新消息推入 Antigravity 聊天流。
- **零运行时依赖**：核心引擎 100% 基于 Python 3.9+ 标准库（`/usr/bin/python3`），前端控制台已预编译为单文件 `ui/app.html`，用户安装使用无需 `pip install` 或 Node.js，在受限 GUI/Sidecar `PATH` 环境下依然稳健运行。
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
./bin/codex-agy-bridge doctor                                           # 环境与服务体检
./bin/codex-agy-bridge list [--workspace /path/to/repo] [-q 关键词]      # 查看共享与单端会话
./bin/codex-agy-bridge bind --codex <thread_id> --agy <conv_id>         # 绑定双端会话
./bin/codex-agy-bridge timeline --shared-id <shared_id>                 # 查看带来源徽章的合流记录
./bin/codex-agy-bridge lock inspect|release|steal <shared_id>           # 查看/释放/抢占排他写锁
./bin/codex-agy-bridge queue <shared_id> --target codex -m "后续指令"    # 锁定期间安全排队
./bin/codex-agy-bridge auto-sync on|off|status|run                      # 开启/关闭/查看全自动双向同步（也可在界面顶部直接拨动开关）
./bin/codex-agy-bridge projects                                         # 查看自动合并后的共享项目列表（支持同目录异名/同名合并）
./bin/codex-agy-bridge sync-project [项目路径或名称] [--dry-run]          # 一键共享项目并同步旗下会话，自动分入折叠分组并标记 ❖/✦/⇄ 极简符号
./bin/codex-agy-bridge handoff --shared-id <shared_id> --target codex   # 切换并原生镜像对话气泡到对端
./bin/codex-agy-bridge mirror [--shared-id <shared_id>] [--push-agy]    # 立即触发本地原生会话镜像与时间戳对齐
./bin/codex-agy-bridge mirror --agy-live-push on|off                    # 开关 Antigravity 零 Token 即时内容填充（默认已开启）
./bin/codex-agy-bridge remote status / sync                             # 查看多机状态或立即同步
./bin/codex-agy-bridge serve --open                                     # 打开独立伴生 Web 控制台
./bin/codex-agy-bridge uninstall [--purge]                              # 干净卸载
```

---

## 相关文档与开源协议

- **[架构深度解析](./ARCHITECTURE.md)** · **[同步与锁协议规范 v2](./PROTOCOL.md)**
- **[安全策略与威胁模型](../SECURITY.md)** · **[贡献指南](../CONTRIBUTING.md)** · **[行为准则](../CODE_OF_CONDUCT.md)** · **[更新日志](../CHANGELOG.md)** · **[MIT 开源协议](../LICENSE)**

## 设计致谢

本项目为基于 MIT 协议的独立自研实现，设计过程中充分学习了以下开源社区项目的实战经验：
[AaronWong1999/ccx](https://github.com/AaronWong1999/ccx) · [KeeVeeG/multi-agent-bridge](https://github.com/KeeVeeG/multi-agent-bridge) · [hitsmaxft/codex-bridge](https://github.com/hitsmaxft/codex-bridge) · [khusdasz-cmd/antigravity-codex-bridge](https://github.com/khusdasz-cmd/antigravity-codex-bridge) · [pma1999/session-bridge](https://github.com/pma1999/session-bridge)
