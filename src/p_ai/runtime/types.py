"""定义任务、计划、观测和运行状态；Loop 是这些运行状态的写入者。"""

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from enum import StrEnum
import math
import re
from typing import Any
from uuid import uuid4

from p_ai.models.usage import TokenUsage, summarize_usage
from p_ai.common.validation import ProtocolError, bounded_text
from p_ai.runtime.reference_types import ReferenceContext


class RunStatus(StrEnum):
    """运行生命周期；达到限制或等待输入不能冒充成功。"""

    RUNNING = "running"
    WAITING_INPUT = "waiting_input"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LIMIT_REACHED = "limit_reached"


class StepStatus(StrEnum):
    """单个计划项的进度，与整个运行的生命周期分离。"""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class Task:
    """由调用者提供的原始任务，模型不能通过重规划修改它。"""

    prompt: str
    constraints: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """在运行开始前校验任务边界，并冻结调用者传入的序列。"""
        bounded_text(self.prompt, "任务", 32_768)
        for name in ("constraints", "acceptance_criteria"):
            values = getattr(self, name)
            if type(values) not in (tuple, list) or len(values) > 16:
                raise ProtocolError("invalid_task", "任务约束或完成条件列表无效")
            for value in values:
                bounded_text(value, "任务条件", 2048)
            object.__setattr__(self, name, tuple(values))


@dataclass(frozen=True)
class RunLimits:
    """调用数统计全部模型阶段；总耗时只计算活动时间，等待用户不计入。"""

    max_model_calls: int = 24
    total_timeout: float = 300.0
    model_timeout: float = 60.0
    tool_timeout: float = 15.0
    max_context_bytes: int = 262_144
    model_retries: int = 2

    def __post_init__(self) -> None:
        """拒绝无界、非有限或错误类型的运行配置。"""
        if type(self.max_model_calls) is not int or not 1 <= self.max_model_calls <= 1000:
            raise ValueError("max_model_calls 必须是 1 到 1000 的整数")
        if type(self.model_retries) is not int or not 0 <= self.model_retries <= 5:
            raise ValueError("model_retries 必须是 0 到 5 的整数")
        for name in ("total_timeout", "model_timeout", "tool_timeout"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 86_400:
                raise ValueError(f"{name} 必须是有限的正秒数，且不超过一天")
        if type(self.max_context_bytes) is not int or not 1024 <= self.max_context_bytes <= 4_194_304:
            raise ValueError("max_context_bytes 必须在 1024 到 4194304 之间")


@dataclass(frozen=True)
class PlanStep:
    """保留稳定标识和观测引用的计划项。"""

    id: str
    description: str
    status: StepStatus = StepStatus.PENDING
    evidence_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Observation:
    """真实工具执行产生的观测；unknown 表示无法保证外部效果未发生。"""

    call_id: str
    step_id: str
    tool: str
    arguments: dict[str, Any]
    status: str
    output: Any = None
    error_code: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class Message:
    """模型适配层使用的纯文本消息。"""

    role: str
    content: str


@dataclass(frozen=True)
class ModelExchange:
    """一次实际模型请求与响应；会话以去重内容块保存消息正文。"""

    phase: str
    messages: tuple[Message, ...]
    response: str | None
    usage: TokenUsage = field(default_factory=TokenUsage)


@dataclass(frozen=True)
class CheckResult:
    """可信程序检查的结果，不能由模型响应伪造。"""

    passed: bool
    detail: str

    def __post_init__(self) -> None:
        """限制检查结果的类型和可进入上下文的说明长度。"""
        if type(self.passed) is not bool:
            raise ValueError("检查结果 passed 必须是布尔值")
        bounded_text(self.detail, "检查说明", 4096)


@dataclass(frozen=True)
class CompletionCheck:
    """调用者注册的必需检查；evaluate 获取快照，不能直接修改运行状态。"""

    name: str
    description: str
    evaluate: Callable[[dict[str, Any], dict[str, Any]], Awaitable[CheckResult]]

    def __post_init__(self) -> None:
        """检查名称和契约在启动时生效，模型无权移除此注册。"""
        if type(self.name) is not str or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.name) is None:
            raise ValueError("检查名称格式无效")
        bounded_text(self.description, "检查描述", 2048)
        if not callable(self.evaluate):
            raise ValueError("检查必须提供异步 evaluate 函数")


@dataclass
class RunState:
    """一次任务的运行事实；sessions 模块连同续跑位置保存为检查点。"""

    task: Task
    id: str = field(default_factory=lambda: uuid4().hex)
    status: RunStatus = RunStatus.RUNNING
    phase: str = "planning"
    criteria: tuple[str, ...] = ()
    plan: list[PlanStep] = field(default_factory=list)
    retired_steps: list[PlanStep] = field(default_factory=list)
    observations: list[Observation] = field(default_factory=list)
    messages: list[ModelExchange] = field(default_factory=list)
    user_answers: list[str] = field(default_factory=list)
    model_calls: int = 0
    active_seconds: float = 0.0
    feedback: str | None = None
    pending_question: str | None = None
    final_answer: str | None = None
    stop_code: str | None = None
    stop_reason: str | None = None
    plan_revision: int = 0
    context_compactions: int = 0
    tool_tasks: dict[str, Any] = field(default_factory=dict)
    input_version: int = 0
    reference_context: ReferenceContext | None = None
    pending_reference: ReferenceContext | None = None

    @property
    def usage(self) -> dict[str, Any]:
        """包括压缩调用和未完成请求的统计，未知值以覆盖次数明确呈现。"""
        return summarize_usage(exchange.usage for exchange in self.messages)

    def snapshot(self) -> dict[str, Any]:
        """复制已在边界验证的宿主事实；不套用模型窗口或单个 JSON 消息的节点上限。"""
        # asdict 会复制观测的嵌套结果，检查回调不能通过此快照改写真实状态。
        return {
            "task": {"prompt": self.task.prompt, "constraints": list(self.task.constraints),
                     "acceptance_criteria": list(self.task.acceptance_criteria)},
            "criteria": list(self.criteria),
            "plan": [dict(asdict(step), status=step.status.value, evidence_ids=list(step.evidence_ids))
                     for step in self.plan],
            "retired_steps": [dict(asdict(step), status=step.status.value, evidence_ids=list(step.evidence_ids))
                              for step in self.retired_steps],
            "observations": [asdict(item) for item in self.observations],
            "user_answers": list(self.user_answers),
            "feedback": self.feedback,
            "model_calls": self.model_calls,
            "tool_tasks": deepcopy(self.tool_tasks),
            "input_version": self.input_version,
            "reference_revision": self.reference_context.revision if self.reference_context else None,
        }
