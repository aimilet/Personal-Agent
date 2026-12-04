"""运行有界真实模型任务并保存逐例报告；失败样本保留会话和产物，不反复重试取最好结果。"""

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from p_ai.app.config import load_config
from p_ai.app.storage import directory, publish_json, revision
from p_ai.cli.agents import attach_agents
from p_ai.cli.configuration import absolute
from p_ai.cli.runs import coding_tools
from p_ai.common.validation import HarnessError
from p_ai.context.resources import TaskResources
from p_ai.evaluation.cases import cases, catalog
from p_ai.evaluation.checks import check_artifacts, fingerprints, metrics
from p_ai.extensions.runtime import ExtensionRuntime
from p_ai.models.http import create_model
from p_ai.runtime.loop import AgentLoop
from p_ai.runtime.types import RunStatus, Task
from p_ai.sessions.journal import SessionError, SessionJournal
from p_ai.sessions.state import SessionStore


async def run_case(case, settings, paths, log, folder, limits):
    """每个重复样本从独立工作区开始；连续轮次保留同一 Loop 和 JSONL。"""
    workspace = folder / "workspace"
    with directory(workspace, create=True, private=True):
        for name, content in case.files.items():
            target = workspace / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    baseline = fingerprints(workspace, case.protected_files)
    path = folder / "session.jsonl"
    config = settings.require_model()
    context = replace(settings.context, **case.context)
    result = {"case": case.name, "session": str(path), "workspace": str(workspace), "turns": [],
              "passed": False, "coverage": {}, "error_code": None}
    tools = coding_tools(workspace, "default", paths, settings, path, TaskResources(**settings.resource_limits))
    tools.runtime.broker = None
    # 评测仅使用合成工作区，不自动加载用户技能。MCP 声明保持配置中的原权限范围。
    async with ExtensionRuntime(tools, settings.extensions, roots=(), cpu_seconds=int(limits.total_timeout)) as runtime:
        metadata = {"entry": "coding", "model": config.model, "protocol": config.protocol.value,
            "extensions": runtime.metadata, "application": {"version": 1, "config": str(settings.path),
            "model_binding": settings.model_binding}}
        with SessionJournal(path, create=True, secrets=settings.secrets) as journal:
            async with create_model(config, max_tokens=context.output_reserve) as model:
                loop = AgentLoop(model, runtime.tools, limits=limits, context_limits=context,
                                 session=SessionStore(journal, metadata=metadata), event_sink=log)
                attach_agents(loop, settings.agents, runtime)
                for index, prompt in enumerate(case.tasks):
                    error = None
                    try:
                        await (loop.run(Task(prompt)) if index == 0 else loop.next_turn(Task(prompt)))
                    except SessionError:
                        raise
                    except HarnessError as exc:
                        error = exc.code
                    state = loop.state
                    measured = metrics(loop)
                    checked = await check_artifacts(workspace, case.checks[index], case.expected[index], baseline,
                                                    (*paths.protected(settings.path), path))
                    result["turns"].append({"turn": index + 1, "status": state.status.value,
                        "stop_code": error or state.stop_code, "active_seconds": state.active_seconds,
                        "metrics": measured, "artifacts": checked})
                    if state.status != RunStatus.COMPLETED or not checked["passed"]:
                        result["error_code"] = error or (state.stop_code if state.status != RunStatus.COMPLETED else "artifact_check_failed")
                        break
                values = {name: sum(turn["metrics"].get(name, 0) for turn in result["turns"]) for name in case.coverage}
                values["completed_turns"] = sum(turn["status"] == "completed" for turn in result["turns"])
                result["coverage"] = {name: {"actual": values[name], "required": required,
                    "passed": values[name] == 0 if name == "overlapping_files" else values[name] >= required}
                    for name, required in case.coverage.items()}
                result["passed"] = (result["error_code"] is None and len(result["turns"]) == len(case.tasks)
                                    and all(item["passed"] for item in result["coverage"].values()))
                if not result["passed"] and result["error_code"] is None:
                    result["error_code"] = "coverage_not_reached"
                return journal.clean(result)


async def evaluate(args, paths, log):
    """显式 --live 才使用配置服务；默认只列场景，输出报告不保存端点和凭据。"""
    if not args.live:
        args.evaluation = {"mode": "catalog", "cases": catalog()}
        return None, None
    if not 1 <= args.repeat <= 10:
        raise HarnessError("invalid_evaluation", "评测重复次数必须在 1 至 10 之间")
    settings = load_config(args.config or paths.config, workspace=Path.cwd(), protocol=args.protocol)
    log.configure(settings.logging, settings.secrets)
    config = settings.require_model()
    limits = replace(settings.runtime, max_model_calls=args.max_calls if args.max_calls is not None else settings.runtime.max_model_calls,
                     total_timeout=args.timeout if args.timeout is not None else settings.runtime.total_timeout)
    selected = list(dict.fromkeys(args.case or cases()))
    if "agents" in selected and (not settings.agents.enabled or settings.agents.max_agents < 2):
        raise HarnessError("evaluation_agents_disabled", "agents 案例需要当前配置启用至少两个子代理；可仅选择其他案例")
    root = absolute(args.output) if args.output else paths.root / "evaluations" / uuid4().hex
    if root.exists():
        raise HarnessError("evaluation_output_exists", "评测输出目录必须是新目录，已有报告不会被覆盖")
    with directory(root, create=True, private=True):
        pass
    report = {"version": 1, "mode": "configured_model", "model": config.model, "protocol": config.protocol.value,
        "started_at": datetime.now(timezone.utc).isoformat(), "repeats": args.repeat,
        "limits": {"model_calls_per_turn": limits.max_model_calls, "active_seconds_per_turn": limits.total_timeout},
        "samples": [], "notice": "成功率仅属于这些合成任务样本，不代表通用长任务可靠性；每个样本保留第一次运行的结果。"}
    path, previous = root / "report.json", None
    args.evaluation_path = path

    def save():
        """逐例原子发布，后续崩溃仍可查看已完成样本。"""
        nonlocal previous
        if not publish_json(path, report, expected=previous):
            raise HarnessError("evaluation_report_exists", "评测报告路径发生冲突")
        previous = revision(report)

    save()
    for repeat in range(args.repeat):
        for name in selected:
            folder = root / f"{repeat + 1:02d}-{name}"
            log.session_path = folder / "session.jsonl"
            sample = await run_case(cases()[name], settings, paths, log, folder, limits)
            sample["repeat"] = repeat + 1
            report["samples"].append(sample)
            save()
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["passed"] = sum(sample["passed"] for sample in report["samples"])
    report["total"] = len(report["samples"])
    report["success_rate"] = report["passed"] / report["total"]
    save()
    args.evaluation = report
    return None, None
