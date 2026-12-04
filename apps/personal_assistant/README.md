# 个人主动助理

独立于 p-ai Harness 的单用户 Python 应用，运行于 Linux/WSL。应用复用 p-ai 的模型接口、HTTP 协议、输入校验与后台任务执行能力，使用 Python 标准库与 SQLite 实现本地持久化、调度和文件发布。

## 核心功能

- **建议闭环**：用户聊天 → 持久事件 → 版本化记忆与暂定意向 → 短建议 → 打开关联对话 → 反馈与纠正。无明确委托时不自动执行任务、不生成完整产物。
- **明确委托与后台工作**：仅在用户消息明确要求时建立一次性或持续委托，在独立的 p-ai 会话和私有工作目录中运行后台任务，支持提问、产物交付验收、暂停、恢复、取消与遗忘撤回。
- **常驻宿主与原生窗口**：终端与原生 Tk 桌面窗口通过私有 Unix socket 共用唯一宿主，关闭窗口后后台继续运行，显式退出才保存进度并停止。
- **统一设置页**：原生窗口支持管理模型与接口、MCP 服务、Skill、运行预算、时区和建议静默时段，并支持连接测试、后台授权与保留草稿重启宿主。
- **只读 QQ 邮箱 MCP 与应用内提醒**：通过独立 stdio MCP 服务以 TLS 只读方式访问授权范围，支持增量轮询、匹配持续委托与发布后动态提醒。
- **可选图记忆**：通过独立的 [memory_worker](memory_worker/README.md)（Graphiti 0.31.2 + Neo4j）提供来源可追溯的混合检索、更正、历史与遗忘；未配置时自动使用本地关键词检索，不启动额外服务。

## 运行方式

从仓库根目录运行：

```bash
uv run --project apps/personal_assistant personal-assistant demo
uv run --project apps/personal_assistant personal-assistant init
uv run --project apps/personal_assistant personal-assistant chat
uv run --project apps/personal_assistant personal-assistant desktop
```

- `demo`：使用临时目录与固定离线场景运行完整闭环（SQLite、笔记发布、建议、反馈、一次性委托后台工作及重开），不调用云端模型。
- `init`：创建 `~/.local/share/personal_assistant/assistant.json`，默认引用现有 p-ai 用户配置，不会覆盖已存在配置。

也可通过 `--data-dir` 或环境变量 `PERSONAL_ASSISTANT_HOME` 指定独立应用目录（要求当前用户所有、权限 `0700`、非符号链接）：

```bash
uv run --project apps/personal_assistant personal-assistant \
  --data-dir /绝对路径/assistant init --p-ai-config /绝对路径/p-ai/config.json
uv run --project apps/personal_assistant personal-assistant \
  --data-dir /绝对路径/assistant chat
```

在已有仓库虚拟环境下也可直接运行源码：

```bash
PYTHONPATH=apps/personal_assistant/src .venv/bin/python -m personal_assistant demo
```

初始化、数据库迁移（`migrate`）、`mail-connect` 与手动图维护前需先执行 `shutdown` 停止常驻宿主。

## 终端交互命令

```text
/open suggestion_...                 打开建议关联话题，等待继续表达
/feedback suggestion_... 采纳         记录认可反馈
/feedback suggestion_... 这次不用     关闭当前建议，不降低类别偏好
/feedback suggestion_... 延后 <时间>  延后提醒（ISO-8601 带时区格式）
/feedback suggestion_... 停止这类     禁止同范围、同帮助类型的后续建议
/main                                返回日常对话
/memories                            查看当前记忆及版本
/edit memory_... <版本> <新正文>      按版本修订记忆
/import-note memory_...               导入人工修改的 Markdown 笔记正文
/forget memory_... <版本>             遗忘记忆、原始消息及同源派生信息
/matters                             查看事项
/cancel matter_...                    取消本地事项及相关后续建议
/suggestions                         查看已有建议
/mandates                            查看委托及关联工作数
/pause mandate_...                   暂停委托，运行中的工作在检查点停下
/resume mandate_...                  恢复委托并从原会话继续
/stop mandate_...                    取消委托、未完成工作与待发提醒
/jobs                                查看后台工作状态与调用数
/job job_...                         查看结果、产物路径、交付契约与真实用量
/answer job_... <内容>                回答后台工作提出的问题
/notices                             查看工作结果、提问、失败与提醒通知
/status                              查看失败状态、配额等待与笔记冲突
/quit                                断开当前终端，后台继续运行
/shutdown                            保存进度并停止整个助理宿主
```

单次命令行子命令支持 `send`、`open`、`feedback`、`edit`、`forget`、`cancel`、`import-note`、`status`、`suggestions`、`memories`、`matters`、`mandates`、`jobs`、`notices`、`pause`、`resume`、`stop`、`job`、`answer`、`work`、`migrate` 与 `shutdown`。`send` 返回码：`0` 表示成功应用或复用已排除事件，`1` 表示处理失败，`2` 表示触发每日预算等待。

## 委托与后台工作边界

- 委托仅来自用户消息中的明确要求，提案引文须逐字出自该条消息；暂定意向、打开建议和认可反馈不会建立委托。
- 每项工作绑定单一委托，在独立 p-ai 会话和私有工作目录内串行执行；访问工作目录外路径与未授权联网会被拒绝，应用数据库、会话、笔记和配置受保护。
- 每次工具执行前在 SQLite 内核对工作与委托状态并记录准入；暂停、取消或遗忘提交后的工具调用不再执行。
- 交付要求在排队时冻结为 `text` / `file` / `reminder` 条目，须经程序检查、模型语义复核与发布前复核后才写回原对话并发出通知。
- `forget` 被工作引用过的来源时，会撤回关联工作并清理其会话文件与私有工作目录。

## 数据目录与配置约束

```text
personal_assistant/
  assistant.json
  state/
    assistant.sqlite3       事件、提案、记忆版本、事项、建议、反馈、额度、outbox、委托、工作、提醒与通知
    application.lock        宿主排他锁
    host.sock               终端与桌面窗口共用的私有 IPC 端点
    host-launch.lock        客户端并发启动协调锁
    host.log                安全元信息日志（按容量轮转）
    migrations/<id>/        显式迁移前的私有备份与清单
  notes/
    memory_<id>.md          已提交记忆版本的可读 Markdown 视图
    entities/<id>.md        只读实体及来源视图
    episodes/<event_id>.md  只读来源依据
    references/<job_id>.md  工作参考快照
    sessions/<job_id>.md    工作回顾与参考链接
  sessions/
    <job_id>.jsonl          后台工作的 p-ai 会话日志
  workspaces/
    <job_id>/               后台工作可读写的私有目录与产物位置
```

- **事务与恢复**：事件按 `received → analyzing → ready_to_apply → applied` 推进，事实提交与 outbox 在显式 SQLite 事务内完成；启用 SQLite [`secure_delete`](https://www.sqlite.org/pragma.html#pragma_secure_delete) 清理被撤回记录释放的空间（不替代文件系统快照或存储介质级擦除）。
- **默认配额**：消息分析默认每日上限 40 次调用、单事件最多 3 次尝试、单次超时 60 秒、默认 `analysis_reasoning_effort: "low"`；每日最多 3 次建议投递（间隔至少 1 小时，22:00–08:00 静默）；后台工作默认每日上限 80 次调用、单工作 24 次调用 / 900 秒活动时间 / 单次工具 120 秒。均可在 `assistant.json` 中调整。
- **版本与迁移**：当前应用数据库 schema 为 v8，会话 JSONL 为 v4。旧库不自动升级，须先退出宿主并执行 `personal-assistant --data-dir <目录> migrate` 检查，确认后以 `--apply` 显式迁移。

## 构建

```bash
uv build --project apps/personal_assistant
```

参考：[Python 3.12 SQLite 事务控制](https://docs.python.org/3.12/library/sqlite3.html#transaction-control)、[asyncio TaskGroup](https://docs.python.org/3.12/library/asyncio-task.html#task-groups)、[uv path 依赖](https://docs.astral.sh/uv/concepts/projects/dependencies/#path)。
