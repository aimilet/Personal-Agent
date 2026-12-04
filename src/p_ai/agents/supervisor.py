"""管理单层代理树与共享预算；分派操作、子生命周期和事件投递分别由同目录模块实现。"""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict
import time

from p_ai.agents.resources import ResourcePool
from p_ai.agents.types import AgentLimits, AgentLink, AgentRecords, TERMINAL
from p_ai.runtime.control import StopRun
from p_ai.runtime.types import RunStatus
from p_ai.tools.executor import ToolError


class AgentSupervisor:
    """只接受模型工具显式分派；同一事件循环内提交目录和预算，不自动拆任务。"""

    def __init__(self, root, factory, limits=None):
        """factory 提供独立工具与扩展实例；模型配置和权限必须继承根会话。"""
        self.limits = limits or AgentLimits()
        if root.tasks is None or root.session is None or not self.limits.enabled:
            raise ValueError("多代理需要工具运行时、持久会话和启用的 agents 配置")
        self.root, self.factory = root, factory
        self.directory = root.session.journal.path.with_suffix(".agents")
        self.records = AgentRecords()
        self.loops, self.running = {}, {}
        self.stack = AsyncExitStack()
        self.changed = asyncio.Event()
        self.timer = None
        self.closing = False
        self.started = False
        self.error = None
        self.mutations = asyncio.Lock()
        self.gate = root.tasks.gate
        self.pool = ResourcePool(root.tools.resources.max_output_bytes)
        self.attach(root, "main")

    def attach(self, loop, identifier):
        """工具表一致以保留公共前缀，代理管理工具仍由宿主身份检查限制为 main。"""
        from p_ai.tools.agents import agent_tools
        if loop.tasks is None or loop.session is None:
            raise ValueError("子代理必须有独立的工具运行时与会话")
        parent, policy = self.root.tools.permissions, loop.tools.permissions
        if parent is not None:
            if policy is None or policy.root != parent.root or policy.mode != parent.mode:
                raise ValueError("子代理不能改变父级工作区或权限模式")
            policy.protected = tuple(dict.fromkeys((*policy.protected, *parent.protected, self.directory.resolve())))
        loop.agents, loop.agent_link = self, AgentLink(identifier, tree=self.records if identifier == "main" else None)
        loop.tasks.supervisor = self
        loop.tasks.gate = self.gate
        self.pool.add(loop.tools.resources)
        loop.tools = loop.tools.with_tools(agent_tools(self, loop.tasks))
        self.loops[identifier] = loop

    def contract(self, loop):
        """会话绑定代理角色和宿主配置，子记录不能经恢复变成主代理。"""
        return {"id": loop.agent_link.id, "limits": asdict(self.limits)}

    def save(self, reason):
        """根目录与总预算先落盘；失败后唤醒所有运行，禁止继续产生外部效果。"""
        try:
            self.root._checkpoint(reason)
        except Exception as exc:
            self.error = exc
            for loop in self.loops.values():
                loop.tasks.wake.set()
            raise

    def charge_model(self, loop):
        """每次实际请求都消耗根预算，重试和压缩也不能另开额度。"""
        if self.records.model_calls >= self.root.limits.max_model_calls:
            raise StopRun(RunStatus.LIMIT_REACHED, "model_call_limit", "整棵代理树的模型调用额度已用尽")
        self.records.model_calls += 1
        self.save("agents.model_charged")

    def charge_tool(self):
        """父子根调用与脚本子调用统一计费，轮询和代理管理也包含在内。"""
        if self.records.tool_calls >= self.root.tasks.limits.max_calls:
            raise ToolError("tool_call_limit", "整棵代理树的工具调用额度已用尽")
        self.records.tool_calls += 1
        self.save("agents.tool_charged")

    def guard(self, loop):
        """根取消与总期限覆盖所有子代理；子代理自身取消不会影响兄弟。"""
        if self.error is not None:
            raise self.error
        if loop is not self.root:
            self.root._account_time()
            if self.root._cancel.is_set() or self.closing:
                raise StopRun(RunStatus.CANCELLED, "parent_cancelled", "父运行正在结束")
            if self.root._active and time.monotonic() >= self.root._deadline:
                raise StopRun(RunStatus.LIMIT_REACHED, "run_timeout", "整棵代理树的活动时间已达到上限")

    def process_started(self):
        """命令与解释器共享进程及累计任务额度，检查发生在启动进程之前。"""
        records = [job for loop in self.loops.values() for job in loop.tasks.records.jobs.values()]
        if sum(job["status"] == "running" for job in records) > self.root.tasks.limits.max_processes:
            raise ToolError("process_limit", "整棵代理树的后台进程数量已达到上限")
        if len(records) > self.root.tasks.limits.max_jobs:
            raise ToolError("job_limit", "整棵代理树的后台任务记录已达到上限")

    @property
    def working(self):
        """等待人类的代理不算活动工作，但仍占代理名额。"""
        return any(not task.done() and (not self.loops[key].tasks.local_human_idle)
                   for key, task in self.running.items())

    def command_running(self):
        """长命令跨 yield 仍占工作区写者位置，所有代理均需等待或查询。"""
        return any(job["kind"] == "process" and job["status"] == "running"
                   for loop in self.loops.values() for job in loop.tasks.records.jobs.values())

    def finish_blocked(self):
        """主代理必须收敛全部子代理并在一次实际模型请求中接收终态。"""
        return any(record["status"] not in TERMINAL or not record["seen"]
                   for record in self.records.children.values())

    def mark_seen(self):
        """报告被加入模型请求之后才算已读；查询 UI 不会满足主模型的完成门槛。"""
        for record in self.records.children.values():
            if record["published"] and record["status"] in TERMINAL:
                record["seen"] = True

    def sync(self, loop):
        """在模型或工具边界投递消息，异步任务不直接改写另一个代理的行动。"""
        from p_ai.agents.events import deliver
        if loop is not self.root:
            self.sync_reference(loop)
        deliver(self, loop)

    def sync_reference(self, child):
        """新打开或恢复的子代理在行动前追上主代理资料；历史终态保持只读。"""
        if child.state is None or child.state.status.value in TERMINAL:
            return
        reference = self.root.state.pending_reference or self.root.reference_context
        current = child.state.pending_reference or child.reference_context
        if reference is not None and (current is None or reference.revision > current.revision):
            child.update_reference(reference)

    def queue_reference_children(self, reference):
        """根更新持久化后立即使活跃子代理输入失效，不等它们再次主动查询主状态。"""
        for identifier, child in tuple(self.loops.items()):
            if identifier != "main":
                self.sync_reference(child)

    def on_checkpoint(self, loop, reason):
        """子状态先写自身 JSONL，再更新主目录；不复制工具正文进入主会话。"""
        from p_ai.agents.events import update_record
        update_record(self, loop, reason)

    async def start(self):
        """恢复目录中的已分派代理，未出现分派调用时不会创建任何子代理。"""
        from p_ai.agents.lifecycle import open_child, launch, monitor
        if self.started:
            return
        self.started, self.closing = True, False
        self.records = self.root.agent_link.tree
        for record in list(self.records.children.values()):
            await open_child(self, record)
        for record in self.records.children.values():
            if record["status"] not in TERMINAL and record["status"] != "waiting_input":
                launch(self, record)
        self.timer = asyncio.create_task(monitor(self))

    async def close(self):
        """退出先取消子循环并回收所属进程，最后释放子日志和扩展连接。"""
        from p_ai.agents.lifecycle import close_tree
        await close_tree(self)

    def next_turn(self):
        """上一轮全部收敛后新建代理目录视图；旧子文件保留，旧代理不自动重新启动。"""
        if self.started or any(not task.done() for task in self.running.values()):
            raise ToolError("agents_running", "子代理尚未收敛，不能开始新一轮")
        self.records = AgentRecords()
        self.root.agent_link.tree = self.records
        self.loops, self.running = {"main": self.root}, {}
        self.stack = AsyncExitStack()
        self.pool = ResourcePool(self.root.tools.resources.max_output_bytes)
        self.pool.add(self.root.tools.resources)
        self.error, self.closing, self.timer = None, False, None
        self.changed.clear()

    async def invoke(self, runtime, name, arguments):
        """只有绑定 main 的运行时能管理代理；模型、脚本、MCP 均不能伪造此身份。"""
        if runtime is not self.root.tasks:
            raise ToolError("agent_control_denied", "只有主代理可以分派、查询或控制子代理")
        if self.closing or not self.root._active:
            raise ToolError("agent_runtime_closed", "主运行已经结束，不能从已完成会话创建或控制代理")
        from p_ai.agents.actions import invoke
        if name in {"list_agents", "wait_agents"}:
            return await invoke(self, name, arguments, runtime.current[0])
        async with self.mutations:
            if self.closing or not self.root._active:
                raise ToolError("agent_runtime_closed", "主运行已经结束，代理控制操作未开始")
            return await invoke(self, name, arguments, runtime.current[0])
