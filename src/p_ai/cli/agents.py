"""在 CLI 装配独立子代理工具和扩展；共享模型配置、根审批入口及宿主预算。"""

from contextlib import asynccontextmanager

from p_ai.agents.supervisor import AgentSupervisor
from p_ai.cli.agent_view import AgentBroker
from p_ai.context.resources import TaskResources
from p_ai.extensions.runtime import ExtensionRuntime
from p_ai.runtime.loop import AgentLoop
from p_ai.tools.coding import make_coding_tools


def attach_agents(loop, limits, extensions):
    """主配置关闭功能时不注册代理工具；开启后也只在模型分派时创建子实例。"""
    if not limits.enabled:
        return None

    @asynccontextmanager
    async def factory(record, store):
        """连接和工具资源各自独立，HTTP 模型客户端只提供无会话状态的并发传输。"""
        policy, resources = loop.tools.permissions, loop.tools.resources
        broker = AgentBroker(loop.tasks.broker, record["id"])
        tools = make_coding_tools(policy.root, mode=policy.mode, protected_paths=policy.protected,
            approve=broker.approve, tool_runtime=loop.tasks.limits,
            resources=TaskResources(max_output_bytes=resources.max_output_bytes,
                per_stream_bytes=resources.per_stream_bytes, max_file_records=resources.max_file_records))
        tools.runtime.broker = broker
        async with ExtensionRuntime(tools, extensions.config, roots=extensions.skills.roots,
            selected=extensions.selected, cpu_seconds=int(loop.limits.total_timeout)) as runtime:
            child = AgentLoop(loop.model, runtime.tools, limits=loop.limits, context_limits=loop.context_limits,
                              token_counter=loop.token_counter, session=store, event_sink=loop.event_sink)
            yield child

    return AgentSupervisor(loop, factory, limits)
