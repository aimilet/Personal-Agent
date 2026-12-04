"""把 Loop、上下文和任务资源保存到同一个 JSONL，会话恢复先验证宿主契约。"""

from collections import OrderedDict
from dataclasses import asdict, dataclass
import hashlib
import json
import re
from typing import Any, TYPE_CHECKING

from p_ai.context.manager import CompactionDraft, ContextTurn
from p_ai.context.resources import SavedOutput
from p_ai.extensions.state import restore_extensions
from p_ai.models.usage import TokenUsage
from p_ai.runtime.continuation import Continuation, ModelCall, ModelRequest, ToolCall, Verification
from p_ai.runtime.types import CheckResult, Message, ModelExchange, Observation, PlanStep, RunLimits, RunState, RunStatus, StepStatus, Task
from p_ai.runtime.task_types import TaskRecords
from p_ai.sessions.tasks import install_tasks, validate_tasks
from p_ai.sessions.agents import validate_agents
from p_ai.agents.types import AgentLink, AgentRecords
from p_ai.runtime.conversation import ConversationState, TurnRecord
from p_ai.sessions.conversation import validate_conversation
from p_ai.runtime.compaction import ManualCompaction
from p_ai.sessions.compaction import validate_manual_compaction
from p_ai.security.policy import AccessKind, PermissionMode, PermissionRequest
from p_ai.sessions.codec import StateCodec
from p_ai.sessions.journal import SessionError, SessionJournal
from p_ai.tools.executor import ToolOutcome
from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.runtime.reference_types import MAX_INPUT_VERSION, ReferenceContext, ReferenceItem

if TYPE_CHECKING:
    from p_ai.runtime.loop import AgentLoop


@dataclass
class ContextSnapshot:
    """保存固定前缀、原始历史和压缩视图，恢复不重新生成系统指令。"""
    prefix: tuple[Message, ...]
    history: list[ContextTurn]
    archive: list[ContextTurn]
    checkpoints: list[dict[str, Any]]
    last_facts: dict[str, Any]
    next_turn: int


@dataclass
class ResourceSnapshot:
    """保存已有输出与登记；进程中的临时预留不跨崩溃恢复。"""
    outputs: list[SavedOutput]
    observations: dict[str, str]
    files: list[dict[str, Any]]
    epoch: int
    evicted_file_records: int


@dataclass
class SessionSnapshot:
    """一个原子检查点覆盖运行事实和下一步位置，防止单独恢复消息造成重复执行。"""
    state: RunState
    continuation: Continuation
    context: ContextSnapshot
    resources: ResourceSnapshot
    event_sequence: int
    limits: RunLimits
    tasks: TaskRecords
    agent: AgentLink


CLASSES = (SessionSnapshot, ContextSnapshot, ResourceSnapshot, RunState, Task, PlanStep, Observation,
           ModelExchange, Message, TokenUsage, CheckResult, ContextTurn, CompactionDraft, SavedOutput,
           Continuation, ModelCall, ModelRequest, ToolCall, Verification, ToolOutcome, PermissionRequest,
           RunStatus, StepStatus, AccessKind, PermissionMode, RunLimits, TaskRecords, AgentLink, AgentRecords,
           ConversationState, TurnRecord, ManualCompaction, ReferenceContext, ReferenceItem)


def contract(loop: 'AgentLoop') -> dict[str, Any]:
    """固定工作区、模式和工具/检查目录；从磁盘读取的声明不能注册新的执行代码。"""
    policy = loop.tools.permissions
    root = policy.root if policy is not None else None
    identity = root.stat() if root is not None else None
    tools = loop.tools.execution_contract()
    digest = hashlib.sha256(json.dumps(tools, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    resources = loop.tools.resources
    counter = loop.token_counter
    counter_name = (f"{getattr(counter, '__module__', type(counter).__module__)}."
                    f"{getattr(counter, '__qualname__', type(counter).__qualname__)}" if counter else
                    "p_ai.context.manager.conservative_tokens")
    extra = {}
    if loop.effect_verifier is not None:
        verifier = loop.effect_verifier
        extra["effect_verifier"] = getattr(verifier, "__module__", type(verifier).__module__) + "." + getattr(verifier, "__qualname__", type(verifier).__qualname__)
    return {**extra, "agents": loop.agents.contract(loop) if loop.agents is not None else None,
            "tool_runtime": asdict(loop.tasks.limits) if loop.tasks is not None else None,
            "workspace": str(root) if root is not None else None,
            "workspace_identity": [identity.st_dev, identity.st_ino] if identity else None,
            "mode": policy.mode.value if policy else None,
            "protected_paths": sorted(str(path) for path in policy.protected) if policy else [],
            "token_counter": counter_name,
            "tools_digest": digest,
            "checks": [{"name": c.name, "description": c.description} for c in loop.checks],
            "limits": asdict(loop.limits), "context_limits": asdict(loop.context_limits),
            "resources": {"max_output_bytes": resources.max_output_bytes,
                          "per_stream_bytes": resources.per_stream_bytes, "max_file_records": resources.max_file_records}}


class SessionStore:
    """日志只追加；只有 checkpoint 完整落盘才成为可恢复位置。"""

    def __init__(self, journal: SessionJournal, *, metadata: dict[str, Any] | None = None) -> None:
        """元信息仅用于 CLI 选择宿主组件，禁止包含认证配置。"""
        self.journal, self.metadata = journal, metadata or {}
        if journal.header is not None:
            self.metadata = journal.header["metadata"]
        self.codec = StateCodec(journal, CLASSES)
        self._loaded: SessionSnapshot | None = None

    def start(self, loop: 'AgentLoop') -> None:
        """一个日志只创建一次头部；后续用户轮次追加检查点，不重新初始化会话。"""
        if self.journal.header is not None:
            raise SessionError("session_exists", "已有会话必须恢复，不能用于另一个新任务")
        self.journal.append("header", {"version": 4, "contract": contract(loop), "metadata": self.metadata})
        self.save(loop, "run.created")

    def save(self, loop: 'AgentLoop', reason: str) -> None:
        """大正文内容去重；在执行开始、结果和状态提交等明确边界同步写入。"""
        context, resources = loop.context, loop.tools.resources
        pending = loop.continuation.tool
        if pending is not None and self.journal.redacted(pending.arguments):
            pending.redacted = True
        if loop.tasks is not None:
            for call in loop.tasks.records.calls.values():
                if self.journal.redacted(call["arguments"]):
                    call["redacted"] = True
        snapshot = SessionSnapshot(loop._current(), loop.continuation,
            ContextSnapshot(context.prefix, context.history, context.archive, context.checkpoints,
                            context._last_facts, context._next_turn),
            ResourceSnapshot(list(resources.outputs.values()), resources.observations, list(resources.files.values()),
                             resources.epoch, resources.evicted_file_records), loop._sequence, loop.limits,
                             loop.tasks.records if loop.tasks is not None else TaskRecords(), loop.agent_link)
        encoded = self.codec.encode(snapshot)
        conversation = self.codec.encode(loop.conversation)
        checkpoint = {"reason": reason, "state": encoded["ref"], "conversation": conversation["ref"]}
        if loop.manual_compaction is not None:
            checkpoint["manual_compaction"] = self.codec.encode(loop.manual_compaction)["ref"]
        if resources.extensions:
            extra = self.journal.put(json_snapshot(resources.extensions, 25_165_824))
            self.journal.append("extensions", {"snapshot": encoded["ref"], "data": extra})
        self.journal.append("checkpoint", checkpoint)
        self._loaded = None

    def read_snapshot(self) -> SessionSnapshot:
        """先读取当前检查点预算供 CLI 组装，扩大过的预算也要跨下一次恢复保留。"""
        if self._loaded is None:
            if self.journal.latest is None:
                raise SessionError("session_incomplete", "会话没有完整检查点")
            if self.journal.header["version"] == 3:
                if not self.journal.readonly:
                    raise SessionError("session_upgrade_required", "版本 3 只允许历史查看或显式迁移")
                from p_ai.sessions.upgrade import read_v3_snapshot
                self._loaded = read_v3_snapshot(self.journal)
                return self._loaded
            self.codec.nodes = 0
            snapshot = self.codec.decode({"ref": self.journal.latest["state"]})
            if not isinstance(snapshot, SessionSnapshot):
                raise SessionError("session_corrupt", "检查点没有完整运行状态")
            self._loaded = snapshot
        return self._loaded

    def restore(self, loop: 'AgentLoop') -> None:
        """先验证当前宿主的工具与权限，再恢复类型和资源额度，任何不匹配都拒绝运行。"""
        header, latest = self.journal.header, self.journal.latest
        if header is None or latest is None:
            raise SessionError("session_incomplete", "会话没有可恢复的完整初始检查点")
        if header["version"] != 4:
            raise SessionError("session_upgrade_required", "旧会话须先显式迁移为版本 4，不能直接执行性恢复")
        expected, current = header["contract"], contract(loop)
        if set(expected) != set(current):
            raise SessionError("session_contract", "会话缺少当前版本必需的宿主契约")
        try:
            RunLimits(**expected["limits"])
        except (ValueError, TypeError) as exc:
            raise SessionError("session_corrupt", "会话头部预算类型或取值无效") from exc
        # 只有宿主显式扩大总次数/活动时间才可变化，其余执行与上下文契约必须一致。
        for key in current:
            if key == "protected_paths" and type(expected[key]) is list and all(path in current[key] for path in expected[key]):
                continue
            if key == "limits":
                old, new = dict(expected[key]), dict(current[key])
                for budget in ("max_model_calls", "total_timeout"):
                    if new.pop(budget) < old.pop(budget):
                        raise SessionError("session_contract", "恢复不能缩小原有累计预算")
                if old == new:
                    continue
            if current[key] != expected.get(key):
                raise SessionError("session_contract", "当前宿主的工作区、权限、工具、检查或配置与会话不一致")
        snapshot = self.read_snapshot()
        value = (self.codec.decode({"ref": latest["conversation"]}) if "conversation" in latest else ConversationState())
        loop.conversation = validate_conversation(value, snapshot.state)
        if (loop.limits.max_model_calls < snapshot.limits.max_model_calls
                or loop.limits.total_timeout < snapshot.limits.total_timeout):
            raise SessionError("session_contract", "恢复不能缩小最近一次检查点已保存的累计预算")
        self._validate(snapshot, loop)
        manual = self.codec.decode({"ref": latest["manual_compaction"]}) if "manual_compaction" in latest else None
        loop.manual_compaction = validate_manual_compaction(manual, snapshot, loop)
        extra = self.journal.latest_extensions
        saved, resources = snapshot.resources, loop.tools.resources
        extensions, document_bytes = restore_extensions(self.journal.get(extra) if extra else {}, resources.max_output_bytes)
        used = document_bytes + sum(len(item.stdout) + len(item.stderr) + 512 for item in saved.outputs)
        if used > resources.max_output_bytes:
            raise SessionError("session_corrupt", "恢复的输出总量超过任务额度")
        loop.state, loop.continuation = snapshot.state, snapshot.continuation
        loop._sequence = max(snapshot.event_sequence, self.journal.event_sequence)
        view = snapshot.context
        context = loop.context
        context.prefix, context.history, context.archive = view.prefix, view.history, view.archive
        context.reference_context = snapshot.state.reference_context
        if snapshot.state.pending_reference is not None:
            loop._reference_wake.set()
        context.checkpoints, context._last_facts, context._next_turn = view.checkpoints, view.last_facts, view.next_turn
        resources.reset()
        resources.extensions = extensions
        resources.outputs = {item.id: item for item in saved.outputs}
        resources.observations = saved.observations
        resources.files = OrderedDict(((item["path"], item["revision"], item["offset"], item["end_offset"]), item)
                                      for item in saved.files)
        resources.epoch, resources.evicted_file_records = saved.epoch, saved.evicted_file_records
        resources._used = used
        if loop.tasks is not None:
            install_tasks(snapshot.tasks, loop.tasks)
        loop.agent_link = snapshot.agent
        if loop.agents is not None and loop.agent_link.id == "main":
            loop.agents.records = loop.agent_link.tree

    @staticmethod
    def _validate(snapshot: SessionSnapshot, loop: 'AgentLoop') -> None:
        """检查跨字段关系；无法确认的旧执行位置不能转换成可执行的新操作。"""
        state, pending, resources = snapshot.state, snapshot.continuation, snapshot.resources
        try:
            reports = validate_agents(snapshot.agent, loop, snapshot.tasks, state)
            validate_tasks(snapshot.tasks, loop, resources.outputs, reports, input_version=state.input_version)
        except SessionError:
            raise
        except HarnessError as exc:
            raise SessionError("session_corrupt", "工具任务快照校验失败") from exc
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise SessionError("session_corrupt", "会话任务或代理快照结构无效") from exc
        ids = [item.call_id for item in state.observations]
        valid = (re.fullmatch(r"[0-9a-f]{32}", state.id) is not None
                 and type(state.input_version) is int and 0 <= state.input_version <= MAX_INPUT_VERSION
                 and (state.pending_reference is None or state.reference_context is None
                      or state.pending_reference.revision > state.reference_context.revision)
                 and 0 <= state.model_calls == len(state.messages) <= loop.limits.max_model_calls
                 and 0 <= state.active_seconds <= 86_400 * 2
                 and state.phase in {"planning", "deciding", "authorizing", "executing", "verifying"}
                 and ids == [loop.call_id(i + 1) for i in range(len(ids))]
                 and len(set(step.id for step in state.plan)) == len(state.plan)
                 and len(state.plan) <= 32 and len(state.user_answers) <= 16
                 and snapshot.event_sequence >= 0 and snapshot.context.next_turn >= 1
                 and len(resources.files) <= loop.tools.resources.max_file_records
                 and sum(len(o.stdout) + len(o.stderr) + 512 for o in resources.outputs) <= loop.tools.resources.max_output_bytes)
        if not valid:
            raise SessionError("session_corrupt", "运行状态超出预算或包含不一致的标识")
        if pending.tool is not None:
            tool = pending.tool
            if (tool.call_id != loop.call_id(len(ids) + 1) or tool.step_id not in {s.id for s in state.plan}
                    or not 0 <= tool.input_version <= state.input_version
                    or (tool.stage == "result") != (tool.outcome is not None)):
                raise SessionError("session_corrupt", "待执行工具与已有观测不一致")
            if tool.redacted and tool.stage not in ("started", "result"):
                raise SessionError("session_redacted_arguments", "待执行参数含已脱敏凭据，不能用替代文本自动恢复执行")
            if tool.stage in ("started", "result"):
                loop.tools.is_inspection(tool.name)
            else:
                loop.tools.prepare(tool.name, tool.arguments)
        if pending.request is not None and pending.request.call is not None:
            call = pending.request.call
            if (not 0 <= pending.request.input_version <= state.input_version
                    or call.attempts < 0 or call.attempts > loop.limits.model_retries + 1
                    or (call.exchange_index is not None and not 0 <= call.exchange_index < len(state.messages))):
                raise SessionError("session_corrupt", "模型续跑位置无效")
        if pending.verification is not None and len(pending.verification.results) > len(loop.checks):
            raise SessionError("session_corrupt", "核验续跑位置超出必需检查列表")
        for item in resources.files:
            if (set(item) != {"path", "revision", "offset", "end_offset", "reference_id", "epoch"}
                    or any(type(item[k]) is not str for k in ("path", "revision", "reference_id"))
                    or any(type(item[k]) is not int for k in ("offset", "end_offset", "epoch"))):
                raise SessionError("session_corrupt", "文件加载登记格式无效")
