"""管理稳定前缀、追加历史和有界结构化压缩；RunState 保留事实，本模块只改变模型视图。"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import json
import math
from typing import Any

from p_ai.context.resources import TaskResources
from p_ai.context.references import assemble
from p_ai.runtime.reference_types import ReferenceContext
from p_ai.runtime.types import Message, Observation, RunState
from p_ai.common.validation import HarnessError, ProtocolError, json_snapshot


class ContextLimit(HarnessError):
    """无法在保留任务依据与完整交互的前提下装入上下文，交给 Loop 明确停止。"""


@dataclass(frozen=True)
class ContextLimits:
    """token 窗口是宿主配置预算，不从模型名称猜测；输出与安全余量不能用于输入。"""

    window_tokens: int = 65_536
    output_reserve: int = 4096
    safety_reserve: int = 1024
    trigger_ratio: float = 0.8
    target_ratio: float = 0.5
    keep_recent_turns: int = 2
    summary_max_bytes: int = 8192
    max_messages: int = 120

    def __post_init__(self) -> None:
        """拒绝无效窗口、过小摘要额度和超出适配层消息上限的配置。"""
        for value, lower, upper in ((self.window_tokens, 4096, 1_048_576),
                                    (self.output_reserve, 256, 16_384),
                                    (self.safety_reserve, 0, 65_536),
                                    (self.keep_recent_turns, 1, 16),
                                    (self.summary_max_bytes, 512, 16_384),
                                    (self.max_messages, 12, 120)):
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError("上下文配置不在允许范围内")
        if self.input_budget < 2048:
            raise ValueError("预留输出与安全余量后，输入预算至少需要 2048 tokens")
        if (any(type(value) not in (int, float) or not math.isfinite(value)
                for value in (self.trigger_ratio, self.target_ratio))
                or not 0.05 <= self.target_ratio < self.trigger_ratio <= 0.95):
            raise ValueError("压缩目标必须小于触发阈值，且比例位于 0.05 到 0.95 之间")

    @property
    def input_budget(self) -> int:
        """只把扣除预留量后的部分分配给实际请求输入。"""
        return self.window_tokens - self.output_reserve - self.safety_reserve

    @property
    def target_tokens(self) -> int:
        """目标以整份待发送输入计量，不只统计摘要本身。"""
        return int(self.input_budget * self.target_ratio)


def conservative_tokens(messages: tuple[Message, ...]) -> int:
    """无新增 tokenizer 依赖时按 UTF-8 字节保守估算，并计入消息封装开销。"""
    return 16 + sum(len(message.content.encode("utf-8")) + 16 for message in messages)


def data_message(value: dict[str, Any]) -> Message:
    """所有动态信息以 user 角色的数据消息追加，摘要或工具正文不能升格为系统指令。"""
    # 摘要从结构化检查点重建；固定字段顺序，避免 JSONL 的规范化排序改变恢复后的模型输入。
    return Message("user", json.dumps(value, ensure_ascii=False, allow_nan=False,
                                     sort_keys=value.get("type") == "checkpoint", separators=(",", ":")))


@dataclass
class ContextTurn:
    """一轮模型请求、回复及其工具结果或明确拒绝；只有完整回合可以进入摘要区域。"""

    number: int
    messages: list[Message]
    closed: bool
    evidence_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CompactionDraft:
    """摘要调用固定来源边界，只有校验成功后才能替换当前模型视图。"""

    drop_count: int
    through_turn: int
    messages: tuple[Message, ...]
    allowed_evidence: frozenset[str]
    max_summary_bytes: int
    before_tokens: int


class ContextManager:
    """每个 AgentLoop 一个上下文视图；原始完整消息仍在归档与 RunState.messages 中。"""

    def __init__(self, limits: ContextLimits, resources: TaskResources, *, max_bytes: int = 262_144,
                 token_counter: Callable[[tuple[Message, ...]], int] | None = None) -> None:
        """允许宿主注入与实际模型匹配的计数器，默认估算不冒充服务端 usage。"""
        self.limits, self.resources, self.max_bytes = limits, resources, max_bytes
        self.token_counter = token_counter or conservative_tokens
        self.prefix: tuple[Message, ...] = ()
        self.history: list[ContextTurn] = []
        self.archive: list[ContextTurn] = []
        self.checkpoints: list[dict[str, Any]] = []
        self._last_facts: dict[str, Any] = {}
        self._next_turn = 1
        self.reference_context: ReferenceContext | None = None

    def start(self, prefix: tuple[Message, ...]) -> None:
        """固定指令、工具、原始任务和最小项目入口，只在新任务创建一次。"""
        if self.prefix:
            raise RuntimeError("上下文前缀已经初始化")
        self.prefix = prefix
        self.ensure_fits(prefix)

    @staticmethod
    def facts(state: RunState) -> dict[str, Any]:
        """从宿主复制当前控制事实，工具大正文留在独立历史消息中。"""
        return json_snapshot({"task": {"prompt": state.task.prompt, "constraints": list(state.task.constraints),
                                      "acceptance_criteria": list(state.task.acceptance_criteria)}, "criteria": list(state.criteria),
                              "plan": [dict(asdict(step), status=step.status.value, evidence_ids=list(step.evidence_ids)) for step in state.plan],
                              "retired_steps": [dict(asdict(step), status=step.status.value, evidence_ids=list(step.evidence_ids)) for step in state.retired_steps],
                              "user_answers": list(state.user_answers), "feedback": state.feedback,
                              "plan_revision": state.plan_revision})

    def control(self, phase: str, state: RunState, *, candidate: dict[str, Any] | None = None,
                check_results: list[dict[str, Any]] | None = None, full: bool = False) -> Message:
        """只追加变化的宿主字段；压缩之后发一份当前事实，防止旧回合覆盖新状态。"""
        facts = self.facts(state)
        if state.reference_context is not None:
            facts["reference_revision"] = state.reference_context.revision
            facts["input_version"] = state.input_version
        if state.tool_tasks:
            facts["tool_tasks"] = state.tool_tasks
        active = self.resources.extensions.get("skills", {})
        if active:
            facts["active_skills"] = [{"name": name, "revision": value["revision"], "fully_loaded": value["complete"],
                                       "path": value["path"]} for name, value in sorted(active.items())]
        updates = facts if full else {key: value for key, value in facts.items() if self._last_facts.get(key) != value}
        return data_message({"type": "control", "phase": phase, "state_update": updates,
                             "candidate": candidate, "check_results": check_results})

    def messages(self, control: Message) -> tuple[Message, ...]:
        """保留已有消息原文与顺序，最新控制信息永远位于末尾。"""
        checkpoint = (data_message(self.checkpoints[-1]),) if self.checkpoints else ()
        core = (*self.prefix, *checkpoint, *(message for turn in self.history for message in turn.messages), control)
        return self.with_reference(core)

    def with_reference(self, core: tuple[Message, ...], *, limit: int | None = None, metadata_only: bool = False):
        """原始任务、控制及完整近期回合先占预算，参考包不再单独拥有一份窗口。"""
        if self.reference_context is None:
            return core
        # target_tokens 是压缩完成时的目标；当前历史高于目标但尚未触发压缩时，仍有可用输入空间。
        # 参考包止于软阈值，避免资料本身每一轮都把输入推入压缩，也不压缩成固定 1024 tokens。
        ceiling = limit if limit is not None else int(self.limits.input_budget * self.limits.trigger_ratio) - 1
        def accepts(value):
            """同时检查 token、传输字节和消息数量，不仅依据正文字符数估计。"""
            candidate = (*core[:-1], data_message(value), core[-1])
            try:
                self.ensure_fits(candidate)
            except ContextLimit:
                return False
            return (self.estimate(candidate) <= ceiling
                    and sum(len(message.content.encode("utf-8")) for message in candidate) < self.max_bytes * self.limits.trigger_ratio)
        reference = assemble(self.reference_context, accepts, metadata_only=metadata_only)
        return (*core[:-1], data_message(reference), core[-1])

    def estimate(self, messages: tuple[Message, ...]) -> int:
        """校验宿主计数器的输出，避免负数或错误类型关闭预算控制。"""
        value = self.token_counter(messages)
        if type(value) is not int or value < 0:
            raise HarnessError("invalid_token_counter", "上下文计数器必须返回非负整数")
        return value

    def ensure_fits(self, messages: tuple[Message, ...]) -> None:
        """输入 token、JSON 传输字节和消息数量分别受限，缓存命中不减少窗口占用。"""
        wire = json.dumps([asdict(message) for message in messages], ensure_ascii=False, separators=(",", ":"))
        if (self.estimate(messages) > self.limits.input_budget or len(wire.encode("utf-8")) > self.max_bytes
                or len(messages) > self.limits.max_messages):
            raise ContextLimit("context_limit", "上下文超过预算，当前任务依据与近期完整交互无法继续压缩")

    def needs_compaction(self, messages: tuple[Message, ...]) -> bool:
        """到达软阈值时优先摘要，预留下一次模型输出和工具结果的空间。"""
        return (self.estimate(messages) >= self.limits.input_budget * self.limits.trigger_ratio
                or sum(len(message.content.encode("utf-8")) for message in messages) >= self.max_bytes * self.limits.trigger_ratio
                or len(messages) >= self.limits.max_messages - 6)

    def record_response(self, control: Message, response: str, decision: dict[str, Any], state: RunState) -> None:
        """记录真实模型回复，工具调用先保持未闭合，待真实结果或宿主明确拒绝后才允许压缩。"""
        self.history.append(ContextTurn(self._next_turn, [control, Message("assistant", response)],
                                        decision.get("action") != "call_tool"))
        self._next_turn += 1
        # 恢复时可能收到新的用户补充；只能把实际请求中发送的字段标为已知。
        self._last_facts.update(json.loads(control.content)["state_update"])

    def record_decision_error(self, feedback: dict[str, Any]) -> None:
        """被拒绝的动作以宿主反馈闭合，不伪造工具结果或 call_id；原模型回复仍留在历史中。"""
        if not self.history:
            raise HarnessError("context_order_error", "决策拒绝没有对应的模型历史")
        message = data_message(json_snapshot(feedback))
        self.history[-1].messages.append(message)
        self.history[-1].closed = True

    def record_observation(self, observation: Observation) -> None:
        """将实际结果与发起调用的模型回合绑定，不拆开工具请求与对应结果。"""
        if not self.history or self.history[-1].closed:
            raise HarnessError("context_order_error", "工具结果没有对应的未完成模型调用")
        data = json_snapshot(asdict(observation))
        self.resources.record_observation(data)
        turn = self.history[-1]
        turn.messages.append(data_message({"type": "observation", "observation": data}))
        turn.evidence_ids.append(observation.call_id)
        turn.closed = True

    def record_task_event(self, data: dict[str, Any], evidence_id: str | None = None, *, user_text: str | None = None) -> None:
        """异步事件追加到当前回合或独立完整回合，不提前关闭尚待结果的根工具调用。"""
        message = Message("user", user_text) if user_text is not None else data_message(data)
        if self.history and not self.history[-1].closed:
            turn = self.history[-1]
        else:
            turn = ContextTurn(self._next_turn, [], True)
            self._next_turn += 1
            self.history.append(turn)
        turn.messages.append(message)
        if evidence_id is not None:
            turn.evidence_ids.append(evidence_id)

    def draft_compaction(self, control: Message, before: tuple[Message, ...]) -> CompactionDraft | None:
        """按目标选择可保留回合；必要约束常驻，旧工具内容可经原始观测再次加载。"""
        fixed = self.estimate(self.with_reference((*self.prefix, control), metadata_only=True))
        target = self.limits.target_tokens
        if fixed + 384 >= target:
            raise ContextLimit("compaction_target_unreachable",
                               f"固定指令、工具、任务与必要状态约 {fixed} tokens，压缩目标为 {target}，没有足够摘要空间")
        keep = min(self.limits.keep_recent_turns, max(0, len(self.history) - 1))
        if any(not turn.closed for turn in self.history):
            raise HarnessError("context_order_error", "工具交互尚未完成，不能压缩历史")
        while True:
            count = len(self.history) - keep
            if count <= 0:
                return None
            selected = self.history[:count]
            allowed = {identifier for turn in selected for identifier in turn.evidence_ids}
            if self.checkpoints:
                allowed.update(item["call_id"] for item in self.checkpoints[-1]["evidence"])
            retained = tuple(message for turn in self.history[count:] for message in turn.messages)
            # 用真实检查点封装和可引用证据预留空间，不再假设固定几百 token 足够。
            empty = {"facts": [], "decisions": [], "open_work": [], "uncertainties": []}
            envelope = self._checkpoint(selected[-1].number, empty, allowed)
            base = self.estimate(self.with_reference((*self.prefix, data_message(envelope), *retained, control), metadata_only=True))
            remaining = target - base
            if remaining >= 512:
                break
            if keep == 0:
                raise ContextLimit("compaction_target_unreachable",
                    f"固定指令、必要状态和可引用证据约 {base} tokens，目标 {target} 无法再容纳摘要")
            keep -= 1
        source = (data_message(self.checkpoints[-1]),) if self.checkpoints else ()
        original_bytes = sum(len(message.content.encode("utf-8")) for message in source)
        original_bytes += sum(len(message.content.encode("utf-8")) for turn in selected for message in turn.messages)
        source = (*source, *(self._summary_source(message) for turn in selected for message in turn.messages))
        if original_bytes < 1024 and self.estimate(before) <= self.limits.input_budget:
            return None
        # 缩减额度依据将被替换的原文；工具预览已缩短，不能再拿预览长度扣减摘要额度。
        maximum = min(self.limits.summary_max_bytes, remaining, max(256, original_bytes // 2))
        summary_control = data_message({"type": "control", "phase": "compacting", "through_turn": selected[-1].number,
                                "summary_max_bytes": maximum, "allowed_evidence_ids": sorted(allowed),
                                "target_input_tokens": target,
                                "suggested_max_items": max(1, min(6, maximum // 300)),
                                "suggested_text_characters": max(24, (maximum - 256) // 6),
                                "instruction": "只归纳给定旧历史，输出紧凑 JSON。summary_max_bytes 是整个 JSON 的 UTF-8 字节数，不是 token 或字符数；"
                                    "中文通常每字 3 字节，键名和 evidence_ids 也占额度。facts 与 decisions 合计尽量不超过 suggested_max_items 条，"
                                    "所有说明文字合计尽量不超过 suggested_text_characters 字符，每项只保留最必要的观测引用。"
                                    "不要抄写 revision 哈希、原始输出、逐步调用经过，宿主另存这些事实。保留用户约束、未完成工作和不确定性；"
                                    "无内容的字段用空数组，不能重新定义任务、授权、计划状态或验证结果。"})
        messages = (*self.prefix, *source, summary_control)
        self.ensure_fits(messages)
        return CompactionDraft(count, selected[-1].number, messages, frozenset(allowed), maximum, self.estimate(before))

    @staticmethod
    def _summary_source(message: Message) -> Message:
        """摘要请求中将大工具正文替换为短预览和原始 call_id，原始历史不变。"""
        if message.role != "user":
            return message
        try:
            value = json.loads(message.content)
        except json.JSONDecodeError:
            return message
        if not isinstance(value, dict):
            return message
        if value.get("type") == "observation":
            observation = value["observation"]
            output = observation.get("output")
            encoded = json.dumps(output, ensure_ascii=False)
            if len(encoded.encode("utf-8")) > 1600:
                metadata = {key: output[key] for key in ("path", "revision", "output_id", "exit_code", "timed_out")
                            if isinstance(output, dict) and key in output}
                observation["output"] = {**metadata, "preview": encoded[:400],
                                         "source_call_id": observation["call_id"], "detail_omitted": True}
            arguments = observation.get("arguments", {})
            if len(json.dumps(arguments, ensure_ascii=False)) > 1600:
                observation["arguments"] = {"detail_omitted": True}
            return data_message(value)
        return message

    def _checkpoint(self, through: int, summary: dict[str, Any], referenced: set[str]) -> dict[str, Any]:
        """预算阶段和提交阶段使用同一份封装，证据状态与元数据均来自原始观测。"""
        evidence = []
        for identifier in sorted(referenced):
            raw = json.loads(self.resources.observation(identifier))
            item = {key: raw[key] for key in ("call_id", "tool", "status", "error_code")}
            output = raw.get("output")
            if isinstance(output, dict):
                item["result"] = {key: output[key] for key in (
                    "path", "revision", "reference_id", "output_id", "exit_code", "timed_out", "retention_truncated"
                ) if key in output}
            evidence.append(item)
        result = {"type": "checkpoint", "through_turn": through, "summary": summary, "evidence": evidence,
                  "notice": "摘要是归纳资料，证据状态由宿主复制；当前任务与最新 control 中的事实优先。"}
        if self.reference_context is not None:
            result.update(reference_revision=self.reference_context.revision,
                          reference_withdrawn=list(self.reference_context.withdrawn))
        return result

    def apply_compaction(self, draft: CompactionDraft, summary: dict[str, Any], control: Message) -> None:
        """校验来源、尺寸与实际缩减后原子替换视图，任何失败都保留原始历史。"""
        try:
            summary = json_snapshot(summary, draft.max_summary_bytes)
        except ProtocolError as exc:
            if exc.code == "text_too_large":
                raise ContextLimit("summary_too_large", f"模型摘要超过 {draft.max_summary_bytes} 字节额度，原始历史已保留") from exc
            raise
        referenced = {identifier for name in ("facts", "decisions") for item in summary[name]
                      for identifier in item["evidence_ids"]}
        if not referenced.issubset(draft.allowed_evidence):
            raise ProtocolError("summary_unknown_evidence", "摘要引用了不在来源历史中的观测")
        checkpoint = self._checkpoint(draft.through_turn, summary, referenced)
        retained = self.history[draft.drop_count:]
        proposed = self.with_reference((*self.prefix, data_message(checkpoint),
            *(message for turn in retained for message in turn.messages), control), limit=self.limits.target_tokens)
        self.ensure_fits(proposed)
        after_tokens = self.estimate(proposed)
        if after_tokens >= draft.before_tokens:
            raise ContextLimit("compaction_no_reduction", "压缩后的整份输入 token 没有减少，原始历史已保留")
        if after_tokens > self.limits.target_tokens:
            raise ContextLimit("compaction_target_missed",
                               f"压缩后整份输入约 {after_tokens} tokens，仍超过目标 {self.limits.target_tokens}；原始历史已保留")
        visible = set()
        for message in proposed:
            if message.role != "user":
                continue
            try:
                data = json.loads(message.content)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("type") == "task":
                project = data.get("project", {})
                for selected in project.get("skills", {}).get("selected", []):
                    if "reference_id" in selected and "text" in selected:
                        visible.add(selected["reference_id"])
                content = project.get("project_instructions")
            elif data.get("type") == "observation" and data["observation"]["tool"] in ("read_file", "load_skill", "read_skill_file"):
                content = data["observation"].get("output")
            else:
                continue
            if isinstance(content, dict) and "reference_id" in content and "text" in content:
                visible.add(content["reference_id"])
        self.archive.extend(self.history[:draft.drop_count])
        self.history = retained
        self.checkpoints.append(checkpoint)
        self._last_facts = {}
        self.resources.after_compaction(frozenset(visible))
