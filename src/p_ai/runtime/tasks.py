"""协调会话工具任务及持久事实；所有状态提交在同一事件循环的同步边界完成。"""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from uuid import uuid4

from p_ai.common.validation import json_snapshot
from p_ai.runtime.task_types import TaskRecords
from p_ai.runtime.task_gate import ExecutionGate
from p_ai.runtime.types import Observation, RunStatus
from p_ai.security.policy import AccessKind
from p_ai.security.process_session import ProcessManager
from p_ai.tools.executor import ToolError
from p_ai.agents.types import AGENT_TOOLS


class ToolTaskRuntime:
    """保持一个模型决策者，进程和子调用可以持续运行；Loop 负责最终状态。"""

    def __init__(self, sandbox, limits):
        """运行时仅属于一个执行器资源域，不共享跨任务句柄。"""
        self.limits, self.resources = limits, sandbox.resources
        self.processes = ProcessManager(sandbox, limits)
        self.processes.runtime = self
        self.records = TaskRecords()
        self.processes.records = self.records.jobs
        self.loop = self.executor = self.broker = self.cells = None
        self.scope = ContextVar("p_ai_tool_call", default=None)
        self.wake = asyncio.Event()
        self.semaphore = asyncio.Semaphore(limits.max_parallel)
        self.exclusive = asyncio.Lock()
        self.gate = ExecutionGate()
        self.error = None
        self.waiting = False
        self.approval_waiters = 0
        self.foreground_wait = False
        self.supervisor = None

    @property
    def current(self):
        """调用上下文由宿主设置，模型不能选择父调用或所属计划步骤。"""
        return self.scope.get() or ("direct", "")

    @property
    def input_version(self):
        """输入版本归运行状态所有；未绑定 Loop 的纯工具调用按已有答复数判定。"""
        return (self.loop.state.input_version if self.loop is not None and self.loop.state is not None
                else sum(item["status"] == "answered" for item in self.records.questions.values()))

    @contextmanager
    def call_scope(self, call_id, step_id):
        """ContextVar 让并行子调用各自持有冻结的调用身份。"""
        token = self.scope.set((call_id, step_id))
        try:
            yield
        finally:
            self.scope.reset(token)

    def bind(self, loop):
        """扩展组合完成后绑定最终工具目录，所有脚本/MCP 子调用沿用它。"""
        self.loop, self.executor = loop, loop.tools

    def reset(self):
        """新任务清空句柄和调用账本，不能把旧进程交给新任务。"""
        if self.active:
            raise RuntimeError("仍有活动工具任务，不能重置")
        self.records = TaskRecords()
        self.processes.records = self.records.jobs
        self.processes.live.clear()
        if self.cells is not None:
            self.cells.live.clear()
        self.error, self.waiting = None, False
        self.wake.clear()

    @property
    def active(self):
        """实际后台工作计入预算，单独等待人类时才暂停活动计时。"""
        return any(record["status"] == "running" for record in self.records.jobs.values())

    @property
    def human_idle(self):
        """并行的人类等待只暂停一次预算；只要还有后台或子调用工作就继续计时。"""
        return self.local_human_idle and not (self.supervisor is not None
            and self.loop is self.supervisor.root and self.supervisor.working)

    @property
    def local_human_idle(self):
        """单个循环是否纯等人，供根调度器聚合而不递归调用 human_idle。"""
        return ((self.foreground_wait or self.approval_waiters > 0) and not self.active
                and not any(call["parent"] and call["stage"] == "started" for call in self.records.calls.values()))

    def facts(self):
        """模型只收到有界状态，完整子调用和原始输出保存在会话资源中。"""
        result = {"jobs": [{"id": key, **{field: value.get(field) for field in
                    ("kind", "status", "step_id", "exit_code", "result_id", "output_id")}}
                         for key, value in self.records.jobs.items()],
                "questions": [{"id": key, **value} for key, value in self.records.questions.items()],
                "child_results": [item.call_id for item in self.records.observations[-16:]]}
        if self.supervisor is not None and self.loop is self.supervisor.root:
            from p_ai.agents.types import TERMINAL
            records = self.supervisor.records
            result["agents"] = {"active": [{key: item[key] for key in ("id", "name", "status", "phase")}
                for item in records.children.values() if item["status"] not in TERMINAL],
                "model_calls": records.model_calls, "tool_calls": records.tool_calls,
                "reports": [item["report_id"] for item in records.children.values() if item["published"]][-5:]}
        elif self.supervisor is not None and self.loop is not None and self.loop.state is not None:
            result["delegated_task"] = {"agent_id": self.loop.agent_link.id, "task": asdict(self.loop.state.task)}
        return result

    def checkpoint(self, reason):
        """无 await 的状态提交保证子调用不会交叉写半份快照；存储失败立即向上传播。"""
        if self.loop is not None and self.loop.state is not None:
            self.loop.state.tool_tasks = self.facts()
            self.loop._checkpoint(reason)

    def fail(self, exc):
        """后台存储错误唤醒主循环，停止后续派发。"""
        self.error = exc
        self.wake.set()

    def job_started(self, identifier):
        """效果发生前保存所属调用和步骤。"""
        record = self.records.jobs[identifier]
        record.update(call_id=self.current[0], step_id=self.current[1], seen=False, input_version=self.input_version)
        if self.supervisor is not None:
            self.supervisor.process_started()
        self.checkpoint("task.started")

    def job_changed(self, identifier):
        """终态先保存，模型边界随后消费；后台不能自行把整个任务设为 completed。"""
        try:
            self.checkpoint("task.result")
        except Exception as exc:
            self.fail(exc)
        self.wake.set()

    def observe(self, observation, *, publish=True):
        """完整结果有稳定引用，脚本中间数据只留账本而不重复塞入上下文。"""
        if any(item.call_id == observation.call_id for item in self.records.observations):
            return
        self.records.observations.append(observation)
        self.resources.record_observation(asdict(observation))
        if publish and self.loop is not None:
            self.loop.context.record_task_event({"type": "task_observation", "observation": asdict(observation)}, observation.call_id)
        if observation.status == "unknown" and self.loop is not None:
            continuation = self.loop.continuation
            continuation.unknown_calls.append(observation.call_id)
            continuation.inspected = False
            continuation.unknown_external |= self.external_effect(observation.call_id)
        elif self.loop is not None and observation.status == "success" and self.executor.is_inspection(observation.tool):
            self.loop.continuation.inspected = True
        if observation.tool == "apply_patch":
            self.patch_unsettled(observation.call_id)
        self.checkpoint("task.observed")

    def external_scope(self, request):
        """按实际路径判断范围外访问，补丁列出工作区内文件不会误触发外部确认。"""
        from pathlib import Path
        root = self.processes.sandbox.workspace.root
        paths = (*request.read_paths, *request.write_paths)
        if request.resolved_path and request.kind != AccessKind.LOCAL:
            paths = (*paths, request.resolved_path)
        return request.network or any(not Path(path).is_relative_to(root) for path in paths)

    def patch_unsettled(self, call_id):
        """已取得部分补丁结果仍可能存在未知文件效果，必须先检查现场再继续。"""
        if self.loop is None or not any(item["status"] in {"started", "unknown"}
                                       for item in self.records.patches.get(call_id, [])):
            return
        continuation = self.loop.continuation
        if call_id not in continuation.unknown_calls:
            continuation.unknown_calls.append(call_id)
        continuation.inspected = False
        continuation.unknown_external |= self.external_effect(call_id)

    def external_effect(self, call_id):
        """网络和范围外效果无法只靠工作区检查解除。"""
        from pathlib import Path
        root = self.processes.sandbox.workspace.root
        for record in self.records.jobs.values():
            if record.get("call_id") != call_id and record.get("result_id") != call_id:
                continue
            scope = record.get("scope", {})
            if scope.get("network") or any(not Path(path).is_relative_to(root)
                                           for path in (*scope.get("read_paths", ()), *scope.get("write_paths", ()))):
                return True
        child = self.records.calls.get(call_id)
        return bool(child and child.get("external"))

    def sync_events(self):
        """在模型/动作边界合并异步答复与未读终态，不改写早先的启动观测。"""
        if self.error is not None:
            raise self.error
        if self.broker is not None:
            self.broker.deliver(self)
        if self.supervisor is not None:
            self.supervisor.sync(self.loop)
        for identifier, record in list(self.records.jobs.items()):
            if record["status"] == "running" or record.get("consumed"):
                continue
            if record["kind"] == "process":
                output = self.processes.reply(identifier, {"max_output_tokens": 1200})
            else:
                output = self.cells.reply(identifier, {"max_output_tokens": 1200})
            evidence = record.setdefault("result_id", "e_" + uuid4().hex)
            status = ("unknown" if record["kind"] == "process" and record["status"] == "unknown" else
                      "error" if record["status"] in ("interrupted", "failed") else "success")
            self.observe(Observation(evidence, record.get("step_id", ""),
                "exec_command" if record["kind"] == "process" else "exec_script", {"handle": identifier}, status, output))

    def mark_seen(self):
        """只有即将发送的控制信息中出现过终态，完成核验才接受它。"""
        for record in self.records.jobs.values():
            if record["status"] != "running" and record.get("consumed"):
                record["seen"] = True
        if self.supervisor is not None and self.loop is self.supervisor.root:
            self.supervisor.mark_seen()

    def guard(self, prepared):
        """工具不能绕过待答依赖或与尚未结束的工作区写者交错。"""
        if self.error is not None:
            raise self.error
        step = self.current[1]
        controls = {"write_stdin", "read_output", "read_observation", "read_reference", "list_loaded_context", "wait_script",
                    "request_user_input_async", "parallel_tools", "exec_script", *AGENT_TOOLS}
        query = prepared.tool.name == "write_stdin" and not prepared.arguments.get("chars") and not prepared.arguments.get("close_stdin")
        dependency_controls = controls - {"write_stdin"}
        if any(q["status"] == "pending" and step in q["blocks"] for q in self.records.questions.values()) and prepared.tool.name not in dependency_controls and not query:
            raise ToolError("input_required", "当前计划步骤仍依赖待答问题，请先推进其他步骤或等待答复")
        if prepared.tool.name not in controls and any(record["kind"] == "process" and record["status"] == "running"
                                                     for record in self.records.jobs.values()):
            raise ToolError("workspace_busy", "仍有命令可能修改工作区，请先补读或终止该命令")
        if prepared.tool.name not in controls and self.supervisor is not None and self.supervisor.command_running():
            raise ToolError("workspace_busy", "另一个代理的命令仍在操作共享工作区，请等待命令结束")
        if self.supervisor is not None and self.loop is not self.supervisor.root:
            from p_ai.runtime.tool_step import recovery_blocked
            if recovery_blocked(self.supervisor.root) and prepared.tool.access not in (AccessKind.READ, AccessKind.LOCAL) and not query:
                raise ToolError("recovery_inspection_required", "主会话仍有待核对的未知效果，子代理不能绕过恢复检查")
        if self.loop is not None and self.loop.continuation.unknown_calls:
            from p_ai.runtime.tool_step import recovery_blocked
            if recovery_blocked(self.loop) and prepared.tool.access not in (AccessKind.READ, AccessKind.LOCAL) and not query:
                raise ToolError("recovery_inspection_required", "先检查未知调用的现场，不能自动继续修改")
        record = self.records.calls.get(self.current[0])
        if record is not None and record["input_version"] != self.input_version and not query:
            raise ToolError("input_changed", "用户信息已更新，旧工具请求未执行，请重新决策")

    def charge(self, identifier, name, arguments, step_id, *, parent=None, index=0):
        """根调用和子调用都计入真实工具预算；恢复原调用不重复收费。"""
        if identifier not in self.records.calls:
            if self.records.call_count >= self.limits.max_calls:
                raise ToolError("tool_call_limit", "工具调用累计额度已达到上限")
            if self.supervisor is not None:
                self.supervisor.charge_tool()
            self.records.call_count += 1
            source = self.records.calls.get(parent) or self.records.jobs.get(parent)
            version = source["input_version"] if source is not None else self.input_version
            self.records.calls[identifier] = {"name": name, "arguments": json_snapshot(arguments, 16_384),
                "step_id": step_id, "parent": parent, "index": index, "stage": "prepared",
                "outcome": None, "external": False, "input_version": version, "redacted": False}

    @asynccontextmanager
    async def execution(self, prepared):
        """所有入口共享同一读写门；控制进程或等待脚本不能占着其子工具所需的锁。"""
        orchestration = {"parallel_tools", "exec_script", "wait_script", "request_user_input_async", "write_stdin", *AGENT_TOOLS}
        identifier, step = self.current
        if identifier == "direct":
            identifier = "d_" + uuid4().hex
        with self.call_scope(identifier, step):
            self.charge(identifier, prepared.tool.name, prepared.arguments, step)
            if prepared.tool.name in orchestration:
                self.guard(prepared)
                yield
            else:
                async with self.gate.acquire(prepared.tool.parallel_safe):
                    self.guard(prepared)
                    yield

    def finish_blocked(self):
        """必要答复、未读终态与活动子调用都属于完成门槛。"""
        return (any(job["status"] == "running" or not job.get("seen") for job in self.records.jobs.values())
                or any(q["required"] and q["status"] == "pending" for q in self.records.questions.values())
                or any(call["parent"] and call["stage"] not in ("result", "cancelled") for call in self.records.calls.values())
                or self.supervisor is not None and self.loop is self.supervisor.root and self.supervisor.finish_blocked())

    async def child(self, name, arguments, index, *, publish=True):
        """子调用实现单独分文件，避免调度器与执行阶段再次耦合。"""
        from p_ai.runtime.child_calls import execute_child
        return await execute_child(self, name, arguments, index, publish=publish)

    async def authorize(self, prepared, *, force_approval=False):
        """统一审批活动时间，主 RPC 和多个子等待不能分别重复延长总预算。"""
        _, decision = self.executor.permission(prepared)
        waiting = force_approval or decision.action == "ask"
        if waiting:
            self.approval_waiters += 1
            self.checkpoint("approval.waiting")
            self.wake.set()
        try:
            operation = lambda: self.executor.authorize(prepared, force_approval=force_approval)
            if self.loop is None:
                return await operation()
            return await self.loop._await_operation(operation, self.loop.limits.total_timeout, "approval")
        finally:
            if waiting:
                self.approval_waiters -= 1
                self.checkpoint("approval.resolved")
                self.wake.set()

    async def resume_children(self):
        """脚本堆无法恢复，但已有子结果保留，明确待批准的子调用仍按原参数继续。"""
        from p_ai.runtime.child_calls import finish
        from p_ai.runtime.tool_step import recovery_blocked
        from p_ai.tools.executor import ToolOutcome
        for identifier, record in list(self.records.calls.items()):
            parent = record["parent"]
            job = self.records.jobs.get(parent)
            if job is None or job["kind"] != "cell" or job["status"] == "running":
                continue
            if record["stage"] == "started":
                finish(self, identifier, record, ToolOutcome("unknown", error_code="execution_unsettled",
                       message="脚本中断前子调用已开始，必须先检查实际效果"), True)
            elif record["stage"] in ("prepared", "approval", "authorized"):
                if recovery_blocked(self.loop):
                    continue
                with self.call_scope(parent, record["step_id"]):
                    await self.child(record["name"], record["arguments"], record["index"])

    async def wait_for_change(self):
        """没有独立工作时真正等待事件；非交互环境持久暂停，避免模型空转。"""
        background = self.active or self.supervisor is not None and self.loop is self.supervisor.root and self.supervisor.working
        if not background and (self.broker is None or not self.broker.connected):
            self.loop._finish(RunStatus.WAITING_INPUT, "input_required", "等待已登记问题的用户答复")
            return
        self.wake.clear()
        if background:
            await self.loop._await_operation(self.wake.wait, self.loop.limits.total_timeout, "task")
        else:
            self.foreground_wait = True
            self.checkpoint("questions.waiting")
            try:
                await self.loop._await_operation(self.wake.wait, self.loop.limits.total_timeout, "input")
            finally:
                self.foreground_wait = False
                self.checkpoint("questions.resumed")
        self.waiting = False

    async def close(self):
        """先结束脚本 RPC，再回收命令；已经保存的结果不受关闭影响。"""
        if self.cells is not None:
            await self.cells.close()
        await self.processes.close()
