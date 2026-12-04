"""协调 Plan/ReAct、预算与取消；阶段执行和会话编码分别委托独立模块。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict
import time
from typing import Any

from p_ai.context.manager import ContextLimits, ContextManager
from p_ai.models.base import ModelClient, ModelResponse, ModelRejectedResponse, ModelTransientError
from p_ai.runtime.continuation import Continuation
from p_ai.runtime.control import StopRun
from p_ai.runtime.decisions import dispatch
from p_ai.runtime.events import Event, EventSink, MemoryEventSink
from p_ai.runtime.model_step import request
from p_ai.runtime.policy import PlanReActPolicy
from p_ai.runtime.tool_step import advance_tool, record_unknown
from p_ai.runtime.types import CompletionCheck, Message, RunLimits, RunState, RunStatus, Task
from p_ai.runtime.verification import verify
from p_ai.sessions.journal import SessionError
from p_ai.sessions.state import SessionStore
from p_ai.tools.executor import ToolExecutor
from p_ai.common.validation import HarnessError, bounded_text, json_snapshot
from p_ai.agents.types import AgentLink
from p_ai.runtime.conversation import ConversationState, begin_turn
from p_ai.runtime.reference_types import ReferenceContext, copy_reference
from p_ai.runtime.references import InputSuperseded, advance_input, apply_reference, discard_request, queue_reference


class AgentLoop:
    """每轮串行运行器；完成后可显式追加用户轮次，磁盘恢复使用相同宿主契约。"""

    def __init__(self, model: ModelClient, tools: ToolExecutor, *,
                 policy: PlanReActPolicy | None = None, limits: RunLimits | None = None,
                 checks: tuple[CompletionCheck, ...] = (), event_sink: EventSink | None = None,
                 context_limits: ContextLimits | None = None,
                 token_counter: Callable[[tuple[Message, ...]], int] | None = None,
                 session: SessionStore | None = None, effect_verifier=None) -> None:
        """注入可信组件，必需检查和工具权限不能由模型或会话内容重新注册。"""
        if len(checks) > 16 or len({check.name for check in checks}) != len(checks):
            raise ValueError("必需检查最多 16 个且名称不能重复")
        self.model, self.tools = model, tools
        self.tasks = tools.runtime
        self.policy = policy if policy is not None else PlanReActPolicy()
        self.limits = limits if limits is not None else RunLimits()
        self.checks = tuple(checks)
        self.event_sink = event_sink if event_sink is not None else MemoryEventSink()
        self.context_limits = context_limits if context_limits is not None else ContextLimits()
        output_limit = getattr(model, "max_output_tokens", None)
        if output_limit is not None and (type(output_limit) is not int or output_limit > self.context_limits.output_reserve):
            raise ValueError("上下文输出预留不能小于模型客户端配置的输出上限")
        self.token_counter, self.session = token_counter, session
        if effect_verifier is not None and not callable(effect_verifier):
            raise ValueError("效果核验器必须由宿主注册为可调用对象")
        self.effect_verifier = effect_verifier
        self.context = self._new_context()
        self.state: RunState | None = None
        self.continuation = Continuation()
        self._active = False
        self._storage_failed = False
        self._cancel = asyncio.Event()
        self._reference_wake = asyncio.Event()
        self._deadline = self._accounted_at = 0.0
        self._budget_paused = False
        self._sequence = 0
        self._resource_owner = object()
        self._resource_generation = None
        self.agents = None
        self.agent_link = AgentLink()
        self.conversation = ConversationState()
        self.manual_compaction = None
        self._recap_active = False

    def _new_context(self) -> ContextManager:
        """新任务单独建立上下文；恢复时由会话重新填入已有视图。"""
        return ContextManager(self.context_limits, self.tools.resources,
                              max_bytes=self.limits.max_context_bytes, token_counter=self.token_counter)

    async def run(self, task: Task, *, reference_context: ReferenceContext | None = None) -> RunState:
        """创建任务，并在首个模型或工具动作前提交初始会话。"""
        self.initialize(task, reference_context=reference_context)
        return await self._drive()

    async def next_turn(self, task: Task, *, reference_context: ReferenceContext | None = None) -> RunState:
        """保留同一会话的上下文和资源，按新用户请求建立独立计划与本轮预算。"""
        begin_turn(self, task, reference_context=reference_context)
        return await self._drive()

    def update_reference(self, reference_context: ReferenceContext) -> bool:
        """宿主在同一事件循环提交新资料；先持久排队和推进输入版本，不清空预算或原始执行事实。"""
        return queue_reference(self, reference_context)

    async def reconcile_effects(self) -> int:
        """通过注册的宿主只读核验器解除对应 unknown 门槛，保留历史事实和原预算。"""
        from p_ai.runtime.effects import reconcile
        return await reconcile(self)

    @property
    def reference_context(self) -> ReferenceContext | None:
        """当前已应用快照，用于宿主准入及显式参考补读；排队资料不伪装成已消费。"""
        return self.state.reference_context if self.state is not None else None

    async def recap(self, limit: int = 3) -> dict:
        """用独立模型请求回顾近期工作；回顾输入和结果均不加入主会话上下文。"""
        from p_ai.runtime.recap import recap
        return await recap(self, limit)

    async def compact(self) -> dict:
        """宿主主动压缩空闲会话；不创建用户轮次、不执行工具或改变已完成的任务结果。"""
        from p_ai.runtime.compaction import compact
        return await compact(self)

    def initialize(self, task: Task, *, persist: bool = True, reference_context: ReferenceContext | None = None) -> None:
        """初始化与驱动分离，分支可以先安装上下文快照再保存完整初态。"""
        if self._active:
            raise RuntimeError("同一个 AgentLoop 不能并发运行任务")
        if not isinstance(task, Task):
            raise TypeError("run 需要经过校验的 Task")
        reference_context = copy_reference(reference_context)
        self.tools.resources.acquire(self._resource_owner)
        try:
            if self.tasks is not None:
                self.tasks.bind(self)
            self.state = RunState(task, reference_context=reference_context)
            self.conversation = ConversationState()
            self.manual_compaction = None
            self.tools.resources.reset()
            if self.tasks is not None:
                self.tasks.reset()
            self._resource_generation = self.tools.resources.generation
            self.context, self.continuation = self._new_context(), Continuation()
            self.context.reference_context = reference_context
            self._reference_wake.clear()
            self._sequence = 0
            if self.session is not None and persist:
                self.session.start(self)
        except BaseException:
            self.tools.resources.release(self._resource_owner)
            raise

    def call_id(self, index: int) -> str:
        """子代理调用使用自己的命名空间，继承的父观测引用保持原文且不会被覆盖。"""
        if self.agent_link.id != "main":
            return f"{self.agent_link.id}_c{index}"
        prefix = "" if self.conversation.number == 1 else f"t{self.conversation.number}_"
        return f"{prefix}c{index}"

    def restore(self) -> RunState:
        """只加载检查点，不调用模型、不执行工具，也不将待审批改成允许。"""
        if self._active or self.state is not None or self.session is None:
            raise RuntimeError("restore 需要带会话存储的全新 Loop")
        self.tools.resources.acquire(self._resource_owner)
        try:
            if self.tasks is not None:
                self.tasks.bind(self)
            self.session.restore(self)
            self._resource_generation = self.tools.resources.generation
        except BaseException:
            self.tools.resources.release(self._resource_owner)
            raise
        if self.state.status == RunStatus.COMPLETED:
            self.tools.resources.release(self._resource_owner)
        return self.state

    async def resume(self, answer: str | None = None, *, question_id: str | None = None, acknowledge_unknown: bool = False) -> RunState:
        """继续同一任务，保留总预算；未知副作用只有真实检查或明确用户确认能解除。"""
        if self._active or self.state is None:
            raise RuntimeError("没有可恢复的空闲任务")
        state = self.state
        if state.status == RunStatus.COMPLETED:
            if answer is not None or acknowledge_unknown:
                raise RuntimeError("已完成任务不能继续添加动作")
            return state
        if type(acknowledge_unknown) is not bool:
            raise ValueError("未知效果确认必须是布尔值")
        questions = [key for key, value in self.tasks.records.questions.items() if value["status"] == "pending"] if self.tasks else []
        if question_id is not None and (answer is None or question_id not in questions):
            raise ValueError("question_id 必须关联一个待答问题，并同时提供 answer")
        if answer is not None and state.status != RunStatus.WAITING_INPUT and not questions:
            raise ValueError("只有等待用户输入的会话接受答复；待审批操作请通过批准通道回答")
        if state.status == RunStatus.WAITING_INPUT and answer is None and not acknowledge_unknown:
            if self.tasks is None or not self.tasks.records.questions or any(
                    question["status"] == "pending" for question in self.tasks.records.questions.values()):
                return state
        if self.tools.resources.generation is not self._resource_generation:
            raise RuntimeError("工具资源已被另一个任务重置，请用新实例从会话文件恢复")
        self.tools.resources.acquire(self._resource_owner)
        if self.tasks is not None:
            self.tasks.bind(self)
        if answer is not None:
            bounded_text(answer, "用户补充信息", 16_384)
            if len(state.user_answers) >= 16:
                raise ValueError("用户补充信息次数已达到上限")
            if questions:
                from p_ai.tools.interaction import answer_question
                if question_id is None and len(questions) != 1:
                    raise ValueError("存在多个待答问题，请指定 question_id 或 CLI --question-id")
                answer_question(self.tasks, question_id or questions[0], answer)
            else:
                state.user_answers.append(answer)
                advance_input(self)
                if self.tasks is not None:
                    self.context.record_task_event({}, user_text=answer)
        if self.continuation.tool is not None and self.continuation.tool.stage == "started":
            record_unknown(self)
        if (state.stop_code in {"summary_too_large", "compaction_no_reduction", "compaction_target_missed"}
                and self.continuation.request is not None and self.continuation.request.draft is not None):
            # 用户显式恢复被拒的压缩时重新选择来源；旧响应仍在完整历史中，工具不重放。
            self.continuation.request = None
        pending = self.continuation.request.call if self.continuation.request else None
        if (pending is not None and pending.response is None and pending.attempts > self.limits.model_retries
                and not (pending.retry_code or "").startswith("fatal:")):
            # 显式 resume 可开始新的有限尝试周期，全部旧请求及总调用计数继续保留。
            pending.attempts, pending.exchange_index = 0, None
        if acknowledge_unknown:
            if not self.continuation.unknown_calls:
                raise ValueError("当前没有需要确认的未知操作")
            self.continuation.inspected, self.continuation.unknown_external = True, False
            state.feedback = "用户已明确确认未知操作的现场，允许依据当前事实继续；原始 unknown 观测不改写为成功。"
        state.pending_question = None
        self.manual_compaction = None
        state.status, state.stop_code, state.stop_reason = RunStatus.RUNNING, None, None
        self._checkpoint("run.resumed")
        return await self._drive()

    def cancel(self) -> None:
        """取消只作用于活动运行，空闲时不会影响未来任务。"""
        if self._active:
            self._cancel.set()
            self._reference_wake.set()

    def _current(self) -> RunState:
        """内部方法只在运行状态创建后使用。"""
        if self.state is None:
            raise RuntimeError("尚未创建运行状态")
        return self.state

    async def _drive(self) -> RunState:
        """按保存的续跑位置推进；离线时间、等待输入和审批不计活动预算。"""
        state = self._current()
        self._active = True
        self._cancel.clear()
        if state.pending_reference is None:
            self._reference_wake.clear()
        self._accounted_at = time.monotonic()
        self._budget_paused = False
        self._deadline = self._accounted_at + self.limits.total_timeout - state.active_seconds
        storage_failed = False
        try:
            self._guard()
            if self.tasks is not None and self.tasks.broker is not None:
                self.tasks.broker.start(self.tasks)
            if self.agents is not None and self.agent_link.id == "main":
                await self.agents.start()
            self._emit("run.started", {"model_calls": state.model_calls})
            while state.status == RunStatus.RUNNING:
                try:
                    self._guard()
                    if self.tasks is not None:
                        self.tasks.sync_events()
                        await self.tasks.resume_children()
                        if self.tasks.waiting:
                            await self.tasks.wait_for_change()
                            continue
                    if self.continuation.tool is not None:
                        await advance_tool(self)
                    elif self.continuation.verification is not None:
                        await verify(self)
                    else:
                        decision = self.continuation.decision
                        if decision is None:
                            decision = await request(self, "deciding" if state.plan else "planning")
                        self._guard()
                        if decision is not None and decision is self.continuation.decision:
                            dispatch(self, decision)
                except InputSuperseded:
                    discard_request(self)
        except StopRun as exc:
            self._finish(exc.status, exc.code, str(exc))
        except asyncio.CancelledError:
            self._finish(RunStatus.CANCELLED, "caller_cancelled", "调用方取消了运行")
            raise
        except SessionError as exc:
            storage_failed = True
            self._finish(RunStatus.FAILED, exc.code, str(exc), emit=False)
            raise
        except HarnessError as exc:
            self._finish(RunStatus.FAILED, exc.code, str(exc), emit=exc.code != "event_sink_error")
            raise
        except Exception as exc:
            self._finish(RunStatus.FAILED, "runtime_error", "组件发生未处理的运行错误")
            raise HarnessError("runtime_error", "组件发生未处理的运行错误") from exc
        finally:
            if self.tasks is not None:
                try:
                    if self.agents is not None and self.agent_link.id == "main":
                        await self.agents.close()
                    await self.tasks.close()
                    if not storage_failed and not self._storage_failed:
                        self.tasks.sync_events()
                finally:
                    if self.tasks.broker is not None:
                        self.tasks.broker.close()
            self._account_time()
            self._active = False
            try:
                if not storage_failed and not self._storage_failed:
                    self._checkpoint("run.suspended")
            finally:
                if state.status not in (RunStatus.WAITING_INPUT, RunStatus.WAITING_APPROVAL):
                    self.tools.resources.release(self._resource_owner)
        return state

    def _account_time(self) -> None:
        """把当前活动片段记入状态；每个检查点都结算，不等待正常退出才保存耗时。"""
        if self._active:
            now = time.monotonic()
            elapsed = max(0.0, now - self._accounted_at)
            if self._budget_paused:
                self._deadline += elapsed
            else:
                self._current().active_seconds += elapsed
            self._accounted_at = now
            self._budget_paused = bool(self.tasks and self.tasks.human_idle)

    def _guard(self) -> None:
        """模型不能关闭宿主预算和取消检查。"""
        self._account_time()
        apply_reference(self)
        if self.agents is not None:
            self.agents.guard(self)
        if self._cancel.is_set():
            raise StopRun(RunStatus.CANCELLED, "user_cancelled", "运行已被显式取消")
        if self.tasks is not None and self.tasks.error is not None:
            raise self.tasks.error
        if time.monotonic() >= self._deadline:
            raise StopRun(RunStatus.LIMIT_REACHED, "run_timeout", "活动运行时间已达到上限")

    async def _await_operation(self, factory: Callable[[], Awaitable[Any]], timeout: float, kind: str,
                               *, input_version: int | None = None) -> Any:
        """传播取消并等待协作清理，绝不留下未回收的异步工具。"""
        self._guard()

        async def invoke() -> Any:
            """只有预算检查通过才构造真实操作。"""
            apply_reference(self)
            if input_version is not None and input_version != self._current().input_version:
                raise InputSuperseded()
            return await factory()

        operation = asyncio.create_task(invoke())
        cancellation = asyncio.create_task(self._reference_wake.wait())
        notification = None
        try:
            remaining = timeout
            while True:
                self._account_time()
                accounted = self._current().active_seconds
                duration = None if self._budget_paused else min(remaining, max(0.0, self._deadline - time.monotonic()))
                notification = asyncio.create_task(self.tasks.wake.wait()) if self.tasks is not None else None
                children = (operation, cancellation, notification) if notification else (operation, cancellation)
                done, _ = await asyncio.wait(children, timeout=duration, return_when=asyncio.FIRST_COMPLETED)
                self._account_time()
                remaining -= self._current().active_seconds - accounted
                if notification is not None:
                    if notification in done:
                        self.tasks.wake.clear()
                        self.tasks.sync_events()
                    else:
                        notification.cancel()
                    await asyncio.gather(notification, return_exceptions=True)
                    notification = None
                changed = cancellation in done
                self._guard()
                if changed:
                    self._reference_wake.clear()
                    if kind in ("model", "retry", "context", "check", "approval"):
                        operation.cancel()
                        result = (await asyncio.gather(operation, return_exceptions=True))[0]
                        # 客户端取消后仍可能返回；保留真实响应及用量，随后按输入版本丢弃旧行动。
                        if kind == "model" and isinstance(result, ModelResponse):
                            return result
                        if kind == "model" and isinstance(result, ModelRejectedResponse):
                            return result.response
                        if isinstance(result, BaseException) and not isinstance(result, (asyncio.CancelledError, InputSuperseded, ModelTransientError)):
                            raise result
                        raise InputSuperseded()
                    cancellation = asyncio.create_task(self._reference_wake.wait())
                if operation in done:
                    return operation.result()
                if remaining <= 0:
                    raise StopRun(RunStatus.LIMIT_REACHED, f"{kind}_timeout", "当前操作超过时间限制")
        finally:
            children = (operation, cancellation, notification) if notification else (operation, cancellation)
            for child in children:
                if not child.done():
                    child.cancel()
            await asyncio.gather(*children, return_exceptions=True)

    def _checkpoint(self, reason: str) -> None:
        """持久化属于执行语义，失败时必须向上抛出并停止。"""
        self._account_time()
        if self.tasks is not None and self.state is not None:
            self.state.tool_tasks = self.tasks.facts()
            pending = self.continuation.tool
            if pending is not None and pending.call_id in self.tasks.records.calls:
                record = self.tasks.records.calls[pending.call_id]
                record["stage"] = pending.stage
                record["outcome"] = asdict(pending.outcome) if pending.outcome is not None else None
                if pending.approved_request is not None:
                    record["external"] = self.tasks.external_scope(pending.approved_request)
        if self.session is not None:
            try:
                self.session.save(self, reason)
            except SessionError:
                self._storage_failed = True
                raise
        if self.agents is not None:
            self.agents.on_checkpoint(self, reason)

    def _finish(self, status: RunStatus, code: str, reason: str, *, emit: bool = True) -> None:
        """只有 completed 可以携带正式交付，等待或失败保留后续恢复位置。"""
        state = self._current()
        state.status, state.stop_code, state.stop_reason = status, code, reason
        if status != RunStatus.COMPLETED:
            state.final_answer = None
        if emit:
            self._emit("run.stopped", {"status": status.value, "code": code})

    def _emit(self, kind: str, data: dict[str, Any]) -> None:
        """普通事件只含安全元数据，完整消息由会话正文块保存。"""
        self._sequence += 1
        event = Event(self._current().id, self._sequence, kind, json_snapshot(data, 4096))
        if self.session is not None:
            try:
                self.session.journal.append("event", asdict(event))
            except SessionError:
                self._storage_failed = True
                raise
        try:
            self.event_sink.emit(event)
        except Exception as exc:
            raise HarnessError("event_sink_error", "运行事件记录失败") from exc

    def answer_question(self, question_id: str, answer: str) -> None:
        """宿主按问题 ID 注入真实用户答复，可用于活动运行或恢复多个待答问题。"""
        if self.tasks is None or self.state is None or self.state.status == RunStatus.COMPLETED:
            raise RuntimeError("当前运行不接受异步问题答复")
        from p_ai.tools.interaction import answer_question
        answer_question(self.tasks, question_id, answer)
