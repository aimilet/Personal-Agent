"""管理同一会话的用户轮次和本地统计；模型回顾由 runtime.recap 独立生成。"""

from dataclasses import asdict, dataclass, field
import math

from p_ai.common.validation import HarnessError
from p_ai.runtime.types import RunState, RunStatus, Task
from p_ai.runtime.reference_types import copy_reference


@dataclass(frozen=True)
class ConversationSettings:
    """空闲时调用模型回顾近期工作，展示结果不改变主会话上下文。"""

    auto_recap: bool = True
    recap_idle_seconds: float = 300.0
    recap_turns: int = 3

    def __post_init__(self):
        """限制展示范围和空闲周期，禁止无限或错误类型的配置。"""
        if (type(self.auto_recap) is not bool or type(self.recap_turns) is not int
                or not 1 <= self.recap_turns <= 10
                or type(self.recap_idle_seconds) not in (int, float)
                or not math.isfinite(self.recap_idle_seconds)
                or not 1 <= self.recap_idle_seconds <= 86_400):
            raise ValueError("conversation 需要布尔开关、1 至 10 轮回顾和 1 至 86400 秒空闲周期")


@dataclass(frozen=True)
class TurnRecord:
    """已完成用户轮次的简要事实；完整模型和工具记录仍在原 JSONL 检查点中。"""

    id: str
    task: Task
    answer: str
    model_calls: int
    tool_calls: int
    compactions: int
    active_seconds: float
    agents: tuple[str, ...]


@dataclass
class ConversationState:
    """会话历史独立于当前轮的计划与执行位置；只有用户新输入能开始下一轮。"""

    history: list[TurnRecord] = field(default_factory=list)

    @property
    def number(self):
        """用户轮次与上下文内部模型交互回合使用不同编号。"""
        return len(self.history) + 1


def turn_record(loop) -> TurnRecord:
    """聚合本轮主子代理真实调用数，避免仅统计主代理而低估工作量。"""
    state = loop._current()
    tree = loop.agent_link.tree
    return TurnRecord(state.id, state.task, state.final_answer or "",
        tree.model_calls if tree else state.model_calls,
        tree.tool_calls if tree else loop.tasks.records.call_count if loop.tasks else len(state.observations),
        state.context_compactions, state.active_seconds, tuple(tree.children) if tree else ())


def begin_turn(loop, task: Task, *, reference_context=None) -> None:
    """只从已收敛的完成轮次追加任务，保留上下文与输出，清除本轮专属执行账本。"""
    if not isinstance(task, Task):
        raise TypeError("next_turn 需要经过校验的 Task")
    reference_context = copy_reference(reference_context)
    if loop._active or loop.state is None or loop.agent_link.id != "main":
        raise HarnessError("turn_unavailable", "只有空闲主会话可以接收新一轮任务")
    if loop._storage_failed:
        raise HarnessError("session_io", "会话写入曾失败，请用新实例从最后的完整检查点恢复")
    if loop.state.status != RunStatus.COMPLETED:
        raise HarnessError("turn_unfinished", "当前轮尚未完成；请先恢复、答复或处理待审批操作")
    if loop.conversation.number >= 10_000:
        raise HarnessError("conversation_limit", "会话轮数达到上限，请创建新会话")
    from p_ai.runtime.continuation import Continuation
    from p_ai.runtime.tool_step import recovery_blocked
    if (loop.continuation.tool is not None or recovery_blocked(loop)
            or loop.tasks is not None and (loop.tasks.active or loop.tasks.finish_blocked())):
        raise HarnessError("turn_unsettled", "仍有未收敛或未知效果，不能用新一轮清除执行状态")
    if loop.tools.resources.generation is not loop._resource_generation:
        raise HarnessError("turn_resources_changed", "会话资源已被重置，请从原会话文件恢复")
    loop.tools.resources.acquire(loop._resource_owner)
    try:
        previous = turn_record(loop)
        if loop.tasks is not None:
            loop.tasks.reset()
        if loop.agents is not None:
            loop.agents.next_turn()
        loop.conversation.history.append(previous)
        loop.manual_compaction = None
        loop.state, loop.continuation = RunState(task, reference_context=reference_context), Continuation()
        loop.context.reference_context = reference_context
        loop._reference_wake.clear()
        loop.context.record_task_event({"type": "task_turn", "turn": loop.conversation.number,
            "task": asdict(task), "notice": "用户开始了新一轮任务；历史只作背景，以本轮请求和最新控制状态为准。"})
        loop.context._last_facts = {}
        loop._checkpoint("turn.created")
    except BaseException:
        loop.tools.resources.release(loop._resource_owner)
        raise


def conversation_facts(loop, limit: int = 3) -> dict:
    """提供轮次展示和模型回顾所需的本地事实，读取统计本身不触发推理。"""
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("回顾轮数必须在 1 至 10 之间")
    state = loop._current()
    records = [*loop.conversation.history, turn_record(loop)]
    start = max(0, len(records) - limit)
    return {"turn": loop.conversation.number, "status": state.status.value,
        "recent": [{"turn": index + 1, "task": item.task.prompt[:1200],
                    "answer": item.answer[:2400], "agents": list(item.agents)}
                   for index, item in enumerate(records) if index >= start],
        "pending": state.pending_question or state.stop_reason if state.status != RunStatus.COMPLETED else None,
        "remaining": [item.description for item in state.plan if item.status.value != "completed"],
        "totals": {"model_calls": sum(item.model_calls for item in records),
                   "tool_calls": sum(item.tool_calls for item in records),
                   "compactions": sum(item.compactions for item in records)},
        "notice": "长任务和交付显示节选，完整记录保留在会话文件；执行统计不含独立回顾调用，压缩次数按主代理统计。"}
