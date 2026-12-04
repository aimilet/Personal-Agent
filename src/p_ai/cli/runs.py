"""为新任务和旧会话装配统一配置、私有资源和扩展，核心执行仍交给原 AgentLoop。"""

from pathlib import Path
from uuid import uuid4

from p_ai.app.config import load_config
from p_ai.app.logs import AppLog
from p_ai.app.paths import UserPaths
from p_ai.cli.configuration import absolute, application_metadata, extensions_for_resume, extensions_for_run, limits_for_resume, limits_for_run
from p_ai.context.manager import ContextLimits
from p_ai.context.resources import TaskResources
from p_ai.extensions.runtime import ExtensionRuntime
from p_ai.models.http import create_model
from p_ai.runtime.loop import AgentLoop
from p_ai.runtime.types import Task
from p_ai.cli.interaction import InteractionBroker
from p_ai.runtime.task_types import ToolRuntimeLimits
from p_ai.sessions.journal import SessionError, SessionJournal
from p_ai.sessions.state import SessionStore
from p_ai.tools.coding import make_coding_tools
from p_ai.common.validation import HarnessError
from p_ai.agents.types import AgentLimits
from p_ai.cli.agents import attach_agents
from p_ai.cli.conversation import run_conversation


def coding_tools(workspace, mode, paths, settings, session, resources, protected=(), tool_runtime=None):
    """配置、所有会话和日志属于宿主私有数据；用户 Skill 目录单独按路径权限读取。"""
    try:
        broker = InteractionBroker()
        tools = make_coding_tools(workspace, mode=mode, resources=resources, approve=broker.approve,
            tool_runtime=tool_runtime or settings.tool_runtime,
            protected_paths=(*protected, *settings.protected_paths, *paths.protected(settings.path), session))
        tools.runtime.broker = broker
        return tools
    except (OSError, ValueError) as exc:
        raise HarnessError("invalid_workspace", "coding 工具需要 Linux/WSL 和可访问的工作目录") from exc


def check_session_path(path: Path, config: Path, paths: UserPaths) -> None:
    """在创建文件前拒绝配置、日志和锁文件碰撞，不能为会话污染应用私有格式。"""
    if (path.resolve() in {config.resolve(), paths.config.resolve(), (paths.root / ".init.lock").resolve()}
            or path.resolve().is_relative_to(paths.logs.resolve())):
        raise HarnessError("invalid_session_path", "会话文件不能与配置、运行日志或初始化锁重合")


async def run_new(args, paths: UserPaths, log: AppLog):
    """解析配置与覆盖值后，创建一个私有会话并运行已经注册的真实组件。"""
    workspace = args.workspace.resolve()
    settings = load_config(args.config or paths.config, workspace=workspace, protocol=args.protocol)
    args.config_path = settings.path
    log.configure(settings.logging, settings.secrets)
    config = settings.require_model()
    limits, context_limits = limits_for_run(args, settings)
    task = Task(args.task)
    path = absolute(args.session or paths.sessions / (uuid4().hex + ".jsonl"))
    check_session_path(path, settings.path, paths)
    tools = coding_tools(workspace, args.mode or settings.mode, paths, settings, path, TaskResources(**settings.resource_limits))
    extension_config, roots, selected, disabled = extensions_for_run(args, settings, paths, workspace)
    with SessionJournal(path, create=True, secrets=settings.secrets) as journal:
        args.session_path = log.session_path = path
        async with ExtensionRuntime(tools, extension_config, roots=roots, selected=selected, disabled=disabled,
                                    prompt=args.task, cpu_seconds=int(limits.total_timeout)) as runtime:
            metadata = {"entry": "coding", "model": config.model, "protocol": config.protocol.value,
                        "extensions": runtime.metadata, "application": {
                            "version": 1, "config": str(settings.path), "model_binding": settings.model_binding}}
            async with create_model(config, max_tokens=context_limits.output_reserve) as model:
                loop = AgentLoop(model, runtime.tools, limits=limits, context_limits=context_limits,
                                 session=SessionStore(journal, metadata=metadata), event_sink=log)
                attach_agents(loop, settings.agents, runtime)
                state = await run_conversation(loop, lambda: loop.run(task), args, settings.conversation)
    return state, f"{config.model}（{config.protocol.value}）"


async def resume_existing(args, paths: UserPaths, log: AppLog):
    """配置默认值只影响新任务，恢复工作区、模式、预算和技能选择均来自原检查点。"""
    path = absolute(args.session)
    if args.message is not None and (args.answer is not None or args.question_id is not None or args.acknowledge_unknown):
        raise HarnessError("invalid_followup", "--message 开始新一轮，不能与答复或未知效果确认混用")
    with SessionJournal(path, create=False) as journal:
        args.session_path = log.session_path = path
        store = SessionStore(journal)
        metadata = store.metadata
        if "agent" in metadata:
            raise SessionError("agent_read_only", "子代理会话只允许查看；请恢复主会话，由主代理继续协调")
        if (journal.header is None or metadata.get("entry") != "coding"
                or not {"entry", "model", "protocol"}.issubset(metadata)
                or not set(metadata).issubset({"entry", "model", "protocol", "extensions", "application"})):
            raise SessionError("session_contract", "此会话需要 coding 工具入口及原模型设置")
        app = application_metadata(metadata)
        selected_path = absolute(args.config or (Path(app["config"]) if app else paths.config))
        if app and str(selected_path) != app["config"]:
            raise SessionError("session_contract", "恢复必须使用原统一配置路径")
        check_session_path(path, selected_path, paths)
        saved = journal.header["contract"]
        try:
            workspace = Path(saved["workspace"])
            mode = saved["mode"]
            context_limits = ContextLimits(**saved["context_limits"])
            resources = TaskResources(**saved["resources"])
            tool_runtime = ToolRuntimeLimits(**saved["tool_runtime"])
            agent_limits = AgentLimits(**saved["agents"]["limits"]) if saved.get("agents") else AgentLimits(enabled=False)
            protected = tuple(Path(path) for path in saved["protected_paths"])
            limits = limits_for_resume(args, store.read_snapshot().limits)
        except (ValueError, TypeError, KeyError) as exc:
            raise SessionError("session_corrupt", "会话中的运行配置无效") from exc
        settings = load_config(selected_path, workspace=workspace, protocol=args.protocol or metadata["protocol"])
        args.config_path = settings.path
        log.configure(settings.logging, settings.secrets)
        config = settings.require_model()
        if (metadata["model"] != config.model or metadata["protocol"] != config.protocol.value
                or app and app["model_binding"] != settings.model_binding):
            raise SessionError("session_contract", "当前模型名称、协议或端点与会话不一致")
        journal.secrets = tuple(sorted(set(settings.secrets), key=len, reverse=True))
        tools = coding_tools(workspace, mode, paths, settings, path, resources, protected, tool_runtime)
        extension_config, roots, selected, disabled = extensions_for_resume(settings, metadata, workspace)
        async with ExtensionRuntime(tools, extension_config, roots=roots, selected=selected, disabled=disabled,
                                    cpu_seconds=int(limits.total_timeout)) as runtime:
            async with create_model(config, max_tokens=context_limits.output_reserve) as model:
                loop = AgentLoop(model, runtime.tools, limits=limits, context_limits=context_limits,
                                 session=store, event_sink=log)
                attach_agents(loop, agent_limits, runtime)
                loop.restore()
                if args.command == "compact":
                    args.compaction_result = await loop.compact()
                    return loop.state, f"{config.model}（{config.protocol.value}）"
                first = (lambda: loop.next_turn(Task(args.message))) if args.message is not None else (
                    lambda: loop.resume(args.answer, question_id=args.question_id, acknowledge_unknown=args.acknowledge_unknown))
                state = await run_conversation(loop, first, args, settings.conversation)
    return state, f"{config.model}（{config.protocol.value}）"
