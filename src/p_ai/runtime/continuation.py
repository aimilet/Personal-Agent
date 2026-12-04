"""定义可持久化的阶段续跑位置；只有执行器能写入工具开始与结果状态。"""

from dataclasses import dataclass, field
from typing import Any, Literal

from p_ai.context.manager import CompactionDraft
from p_ai.runtime.types import CheckResult, Message
from p_ai.security.policy import PermissionRequest
from p_ai.tools.executor import ToolOutcome


@dataclass
class ModelCall:
    """相同请求当前自动周期的有限尝试，已保存响应直接复用，总计数另存 RunState。"""
    phase: Literal["planning", "deciding", "compacting", "verifying"]
    messages: tuple[Message, ...]
    attempts: int = 0
    exchange_index: int | None = None
    response: str | None = None
    retry_code: str | None = None


@dataclass
class ModelRequest:
    """压缩和实际决策分两段保存，避免恢复时把摘要或核验当作行动。"""
    phase: Literal["planning", "deciding", "verifying"]
    control: Message
    messages: tuple[Message, ...]
    draft: CompactionDraft | None = None
    call: ModelCall | None = None
    input_version: int = 0


@dataclass
class ToolCall:
    """结果落盘先于观测消费；started 且无 outcome 时永远不能自动重放。"""
    call_id: str
    step_id: str
    name: str
    arguments: dict[str, Any]
    stage: Literal["prepared", "approval", "authorized", "started", "result"] = "prepared"
    outcome: ToolOutcome | None = None
    approved_request: PermissionRequest | None = None
    explicit_approval: bool = False
    redacted: bool = False
    input_version: int = 0


@dataclass
class Verification:
    """保存候选答案、已完成的纯检查和模型核验结果，恢复不重复已提交阶段。"""
    candidate: dict[str, Any]
    results: list[CheckResult] = field(default_factory=list)
    verdict: dict[str, Any] | None = None


@dataclass
class Continuation:
    """串行循环至多有一个行动；未知效果通过新现场观测或用户确认解除阻塞。"""
    decision: dict[str, Any] | None = None
    request: ModelRequest | None = None
    tool: ToolCall | None = None
    verification: Verification | None = None
    unknown_calls: list[str] = field(default_factory=list)
    unknown_external: bool = False
    inspected: bool = False
