# p-ai

使用 Python 实现的 Agent Harness：先形成粗计划，再以 ReAct 决策执行工具，根据真实结果更新进度、修订计划，最后核验交付。面向 Linux/WSL，主 coding、副通用任务。

项目同时包含独立的[个人主动助理应用](apps/personal_assistant/README.md)和可选的[独立图记忆工作进程](apps/personal_assistant/memory_worker/README.md)。

## 核心能力

- **计划与 ReAct 循环**：先规划再执行，支持步骤返工与纠错；不符合阶段 schema、步骤状态冲突、未注册工具名或参数 schema 错误会作为决策反馈在原预算内纠正，完成交付须经过可重复核验。
- **统一模型接口**：支持 `chat`（Chat Completions）、`responses`（Responses API）和 `anthropic`（Messages API）三种非流式 HTTP 协议，统计真实 token 与缓存用量，支持可选 `reasoning_effort`。
- **持续多轮会话与恢复**：每个代理使用独立 JSONL 日志与原子检查点，支持 `resume` 恢复未完成任务、主动/自动上下文压缩、按需原文补读及独立会话回顾（`/recap`）。
- **工具运行时与安全隔离**：内置文件读写/搜索、补丁编辑、Git 检查、受控并行、持续命令会话（PTY）、异步提问与可选 JavaScript 编排；`review`/`default` 模式基于 `bubblewrap` 隔离文件系统与网络边界。
- **Skill 与 MCP 扩展**：支持标准 `SKILL.md` 渐进式加载，内置官方 MCP Python SDK 客户端（支持 stdio 与 Streamable HTTP JSON/SSE），服务端注解不自动授予宿主权限。
- **多代理协作**：模型可通过 `spawn_agents` 分派受控子代理并共享总预算，支持只读子视图切换与集中审批。
- **个人主动助理**：独立单用户应用，复用 p-ai Harness 作为后台执行引擎，提供持久记忆与版本修订、短建议反馈闭环、明确委托后台工作、只读 QQ 邮箱 MCP、应用内提醒、常驻宿主、原生桌面窗口及可选 Graphiti + Neo4j 图记忆。

## 环境要求

- Linux / WSL2
- Python 3.12（`>=3.12,<3.13`）与 `uv`
- 受限模式命令隔离需要 `bubblewrap`；可选 JavaScript 编排需要 Node.js
- 原生桌面窗口需要系统 `tkinter` 支持

直接运行依赖为 `httpx`、`jsonschema`、`mcp` 与 `pyyaml`，解析版本固定在 `uv.lock`。

## 快速开始

### 1. p-ai Harness CLI

```bash
# 使用示例配置初始化 ~/.p-ai/config.json（或导入你自己的本地 config.json）
uv run p-ai init --import-config ./config.example.json

# 运行离线演示（临时 CSV 场景，不调用云端模型、不写入持久会话）
uv run p-ai demo

# 使用已配置模型运行在线演示
uv run p-ai demo --live --protocol chat
uv run p-ai demo --live --protocol responses
uv run p-ai demo --live --protocol anthropic

# 在目标工作区运行任务
uv run p-ai run "检查并修复项目" --workspace . --mode default
```

首次运行自动初始化 `~/.p-ai/`，统一配置默认位于 `~/.p-ai/config.json`（参考 [config.example.json](config.example.json)）。请勿将包含 API Key、邮箱授权码或个人数据的配置文件提交到版本库（`.gitignore` 默认忽略 `config.json`、`*.txt`、`.env*`、`.p-ai/` 与运行期日志）。

### 2. 个人主动助理

```bash
uv run --project apps/personal_assistant personal-assistant demo
uv run --project apps/personal_assistant personal-assistant init
uv run --project apps/personal_assistant personal-assistant chat
uv run --project apps/personal_assistant personal-assistant desktop
```

完整交互命令、委托与提醒机制、数据目录结构及图记忆配置见 [apps/personal_assistant/README.md](apps/personal_assistant/README.md) 与 [apps/personal_assistant/memory_worker/README.md](apps/personal_assistant/memory_worker/README.md)。

## 会话运行与恢复

`run` 默认在 `~/.p-ai/sessions/` 创建 JSONL 会话，也可用 `--session` 指定路径、`--config` 指定配置文件、`--protocol` 覆盖模型协议：

```bash
uv run p-ai run "检查并修复项目" --workspace . --session ~/.p-ai/sessions/fix.jsonl
uv run p-ai resume ~/.p-ai/sessions/fix.jsonl
uv run p-ai resume ~/.p-ai/sessions/fix.jsonl --answer "使用 CSV 格式"
uv run p-ai resume ~/.p-ai/sessions/fix.jsonl --max-calls 48 --timeout 600
uv run p-ai compact ~/.p-ai/sessions/fix.jsonl
```

交互终端中 `run` 和 `resume` 默认保持多轮对话：

- `/recap`：独立调用模型生成当前进度回顾（不写入主模型上下文），默认空闲 300 秒自动触发一次。
- `/compact`：主动压缩上下文，运行中提交会在当前轮暂停或结束后执行。
- `/answer <id> <内容>`：回答异步问题；`/approve <id> yes|no`：响应待审批操作。
- `/agents`、`/agent <名称>`、`/agent main`：查看或切换子代理只读视图；`/message <内容>` 仅发给主代理。
- `/exit` 或 `/quit`：退出交互会话；脚本调用可使用 `--once` 或 `resume <文件> --message "新要求" --once`。

当前会话格式为 version 4，version 3 可使用 `p-ai migrate-session SOURCE TARGET` 显式复制升级。

## Skill 与 MCP

Skill 采用标准 `SKILL.md` 格式，默认发现项目 `.agents/skills`、用户 `~/.p-ai/skills` 和配置中的附加目录（仓库内置示例见 [examples/skills/mcp-check/SKILL.md](examples/skills/mcp-check/SKILL.md)）。MCP 认证凭据从配置指定的环境变量读取，不写入配置明文。

```bash
uv run p-ai init --import-config ./config.example.json
uv run p-ai run '使用 $mcp-check 调用 demo 计算 20+22，生成并校验 result.json' --workspace .
uv run p-ai run '按指定技能处理任务' --skills-dir /path/to/skills --skill my-skill
uv run p-ai run '检查项目' --no-skills
```

## 权限与工作区

| 操作 | `review` 逐步审核 | `default` 默认审核 | `full` 完全放开 |
|---|---|---|---|
| 工作区内读取、列目录、搜索 | 自动允许 | 自动允许 | 自动允许 |
| 工作区内新建、编辑文件 | 确认 | 自动允许 | 自动允许 |
| 执行命令 | 逐次确认 | 沙箱范围内自动执行 | 自动执行 |
| 工具联网、访问工作区外 | 确认 | 确认 | 自动允许 |

默认使用 `default`。受限模式始终保护统一配置、用户会话、运行日志与导入源配置；`cd` 不扩大授权，沙箱不可用时直接失败。`full` 关闭审批与沙箱限制，仍受 OS 权限和运行预算约束。

## 上下文预算

固定指令、工具定义和原始任务组成稳定前缀，达到压力阈值后将完整旧回合压缩为结构化摘要，原始记录保留在 JSONL 中：

```bash
uv run p-ai run "完成开发任务并验证" --workspace . \
  --context-window 65536 --max-output-tokens 4096 \
  --compact-trigger 0.8 --compact-target 0.5 --keep-recent-turns 2
```

默认输入预算为 `65536 - 4096 - 1024 = 60416`（80% 触发、50% 为目标）。压缩后重新统计整份待发送输入，必须实际缩减 token 并达标，否则明确报告不可达。

## 代码组织

```text
src/p_ai/
  app/         # 统一配置、用户目录、显式导入、私有文件与运行日志
  runtime/     # 用户轮次、Loop、计划决策、模型/工具步骤、完成核验与运行事实
  agents/      # 工具触发的代理树、上下文分支、报告和共享预算
  evaluation/  # 独立编码场景、沙箱产物检查和模型评测报告
  models/      # 统一模型接口、三协议 HTTP、配置、真实用量与离线脚本
  context/     # 稳定前缀、压缩目标、历史视图、输出和文件登记
  tools/       # 注册与执行器、coding/数据工具、文件服务、Git 检查
  security/    # 权限、终端审批、路径别名、挂载、进程与资源限制
  sessions/    # JSONL 日志、有类型内容编码、原子检查点与恢复校验
  skills/      # SKILL.md 安全解析、发现、渐进加载与配套文本
  mcp/         # 官方 SDK 客户端、传输边界、目录、结果与固定适配工具
  extensions/  # 扩展配置、组件组合与持久状态校验
  cli/         # 参数、配置覆盖、init/run/resume/demo 与结果展示
  common/      # 公共输入校验与错误
  examples/    # 离线 CSV 示例与本地 MCP 示例服务

apps/personal_assistant/
  src/personal_assistant/  # 个人主动助理应用源码（存储、记忆、委托、连接器、宿主、原生 UI）
  memory_worker/           # 独立 Graphiti + Neo4j 图记忆工作进程
```

核心入口：[AgentLoop](src/p_ai/runtime/loop.py)、[ContextManager](src/p_ai/context/manager.py)、[PermissionPolicy](src/p_ai/security/policy.py)、[SessionStore](src/p_ai/sessions/state.py)。

## 宿主 API

```python
# 宿主自行注入 ModelClient；恢复会话时必须保持一致的工具与检查契约。
from pathlib import Path
from p_ai import AgentLoop, SessionJournal, SessionStore, Task
from p_ai.cli.interaction import InteractionBroker
from p_ai.tools.coding import make_coding_tools

async def run_task(model, workspace: Path, config_path: Path,
                   session_path: Path, task: str, api_key: str):
    """认证凭据仅用于会话脱敏，不放入任务或模型消息。"""
    broker = InteractionBroker()
    tools = make_coding_tools(
        workspace, mode="default", approve=broker.approve,
        protected_paths=(config_path, session_path),
    )
    tools.runtime.broker = broker
    with SessionJournal(session_path, create=True, secrets=(api_key,)) as journal:
        loop = AgentLoop(model, tools, session=SessionStore(journal))
        return await loop.run(Task(task))
```

常用停止状态包括 `completed`、`waiting_input`、`waiting_approval`、`failed`、`cancelled`、`limit_reached`，仅经过完成核验的状态产生正式交付。自定义 `Tool` 按 `prepare → authorize → execute` 顺序执行，单次授权绑定具体参数。

## 构建与边界

```bash
uv build
uv run p-ai eval
uv run p-ai eval --live --max-calls 60 --timeout 900
```

- `eval` 默认仅列出评测场景，显式传入 `--live` 才调用已配置模型运行编码场景并产出独立产物与报告。
- 当前模型接口采用非流式文本/JSON 决策，不含原生多模态或服务端托管会话；文件版本校验不提供外部并发写入事务，失败命令不自动回滚。
- `exec_script` / `wait_script` 默认关闭，需在统一配置中设置 `tool_runtime.script_enabled=true` 并提供可用的 Node.js 与 `bubblewrap`。
- 原生 Windows 沙箱、完整 cgroup 配额及不合作 Python handler 的强隔离不在当前范围内。

参考：[Python asyncio](https://docs.python.org/3.12/library/asyncio-task.html)、[uv 构建](https://docs.astral.sh/uv/concepts/build-backend/)。
