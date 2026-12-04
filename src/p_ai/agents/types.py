"""定义代理树配置与持久事实；协程、连接、批准凭证均不进入这些数据结构。"""

from dataclasses import dataclass, field
import math
from typing import Any


AGENT_TOOLS = frozenset({"spawn_agents", "list_agents", "wait_agents", "update_agent", "cancel_agent"})
TERMINAL = frozenset({"completed", "failed", "cancelled", "limit_reached"})
STATUSES = TERMINAL | {"prepared", "running", "waiting_input", "waiting_approval", "interrupted"}


@dataclass(frozen=True)
class AgentLimits:
    """只限制可用能力，不自动创建代理；待审批和中断代理也占活动名额。"""

    enabled: bool = True
    max_agents: int = 5
    progress_interval_seconds: float = 300.0

    def __post_init__(self):
        """并发上限不能超过五个，定时周期使用有限正秒数。"""
        if (type(self.enabled) is not bool or type(self.max_agents) is not int
                or not 1 <= self.max_agents <= 5
                or type(self.progress_interval_seconds) not in (int, float)
                or not math.isfinite(self.progress_interval_seconds)
                or not 1 <= self.progress_interval_seconds <= 86_400):
            raise ValueError("agents 需要布尔开关、1 至 5 个子代理和 1 至 86400 秒的状态周期")


@dataclass
class AgentRecords:
    """主会话保存目录、幂等操作和总调用预算，子会话完整历史单独保存。"""

    children: dict[str, dict[str, Any]] = field(default_factory=dict)
    operations: dict[str, dict[str, Any]] = field(default_factory=dict)
    notifications: dict[str, dict[str, Any]] = field(default_factory=dict)
    model_calls: int = 0
    tool_calls: int = 0


@dataclass
class AgentLink:
    """快照中的代理身份由宿主核验；只有主代理拥有代理树，消息消费记录属于子代理。"""

    id: str = "main"
    applied_updates: list[str] = field(default_factory=list)
    tree: AgentRecords | None = None
    inherited_reference_revision: int = 0
