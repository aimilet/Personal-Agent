"""应用入口：初始化用户目录、读取统一配置并展示结果；任务装配交给 cli.runs。"""

import argparse
import asyncio
import json
from pathlib import Path
import sys

from p_ai.app.config import load_config
from p_ai.app.initialize import initialize
from p_ai.app.logs import AppLog
from p_ai.app.paths import UserPaths
from p_ai.cli.options import build_parser
from p_ai.cli.configuration import absolute, limits_for_run
from p_ai.cli.runs import check_session_path, resume_existing, run_new
from p_ai.examples.demo import run_demo
from p_ai.models.http import create_model
from p_ai.runtime.types import RunState, RunStatus
from p_ai.common.validation import HarnessError


async def execute(args: argparse.Namespace) -> tuple[RunState | None, str | None]:
    """首次实际命令初始化用户目录，--help 和导入模块本身不产生用户数据。"""
    if args.command == "migrate-session":
        from p_ai.sessions.upgrade import upgrade_session
        args.migration_result = await asyncio.to_thread(upgrade_session, args.source, args.target)
        return None, None
    if args.command == "demo" and not args.live and args.protocol is not None:
        raise HarnessError("invalid_protocol_mode", "选择协议需要使用 demo --live 或 run")
    paths = UserPaths.discover()
    args.app_home = paths.root
    args.config_path = absolute(args.config or paths.config)
    if getattr(args, "session", None) is not None:
        check_session_path(absolute(args.session), args.config_path, paths)
    paths.initialize()
    with AppLog(paths.logs) as log:
        try:
            if args.command == "init":
                args.config_created = initialize(paths, target=args.config_path, model_source=args.import_config,
                    extension_source=args.import_extensions, workspace=args.workspace)
                settings = load_config(args.config_path, workspace=args.workspace.resolve())
                log.configure(settings.logging, settings.secrets)
                log.record("app.initialized", {"created": args.config_created})
                args.model_ready = settings.model is not None
                return None, None
            initialize(paths)
            if args.command == "run":
                return await run_new(args, paths, log)
            if args.command in ("resume", "compact"):
                return await resume_existing(args, paths, log)
            if args.command == "eval":
                from p_ai.evaluation.runner import evaluate
                return await evaluate(args, paths, log)
            settings = load_config(args.config_path, workspace=Path.cwd(), protocol=args.protocol)
            log.configure(settings.logging, settings.secrets)
            limits, context_limits = limits_for_run(args, settings)
            if not args.live:
                return await run_demo(limits=limits, context_limits=context_limits, event_sink=log), None
            config = settings.require_model()
            async with create_model(config, max_tokens=context_limits.output_reserve) as model:
                state = await run_demo(model=model, limits=limits, context_limits=context_limits, event_sink=log)
            return state, f"{config.model}（{config.protocol.value}）"
        except HarnessError as exc:
            if not log.failed:
                log.record("cli.failed", {"code": exc.code}, level="ERROR")
            raise


def display_state(state: RunState) -> None:
    """显示结果和真实统计覆盖，不把估算或未知用量当作服务端已确认数字。"""
    print(f"状态：{state.status.value}；模型接口调用：{state.model_calls} 次；工具观测：{len(state.observations)} 条。")
    if "agents" in state.tool_tasks:
        tree = state.tool_tasks["agents"]
        print(f"代理树累计：模型 {tree['model_calls']} 次，工具 {tree['tool_calls']} 次；以下用量统计属于主代理。")
    print(f"计划版本：{state.plan_revision}；工具状态：{' → '.join(item.status for item in state.observations)}。")
    usage = state.usage
    known_input = str(usage["input_tokens"]) if usage["input_tokens"] is not None else "未知"
    known_output = str(usage["output_tokens"]) if usage["output_tokens"] is not None else "未知"
    hit_rate = f"{usage['cache_read_ratio']:.1%}" if usage["cache_read_ratio"] is not None else "未知"
    print(f"上下文压缩：{state.context_compactions} 次；已报告输入/输出：{known_input}/{known_output} tokens；"
          f"输入统计覆盖：{usage['input_tokens_reported_calls']}/{state.model_calls} 次调用。")
    print(f"缓存读取命中率：{hit_rate}；统计覆盖：{usage['cache_ratio_reported_calls']}/{state.model_calls} 次调用。")
    print(state.final_answer or state.pending_question or state.stop_reason)


def main() -> int:
    """错误只显示安全说明；中断后也给出会话路径供继续检查和恢复。"""
    args = build_parser().parse_args()
    try:
        state, model_name = asyncio.run(execute(args))
    except HarnessError as exc:
        print(f"运行失败 [{exc.code}]：{exc}", file=sys.stderr)
        if getattr(args, "config_path", None) is not None:
            print(f"配置：{args.config_path}", file=sys.stderr)
        return 1
    except ValueError:
        print("运行参数无效：请核对恢复状态、预算和用户答复参数。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("运行已取消。", file=sys.stderr)
        return 130
    finally:
        if getattr(args, "session_path", None) is not None:
            print(f"会话：{args.session_path}", file=sys.stderr)
    if state is None:
        if args.command == "migrate-session":
            print(json.dumps(args.migration_result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "eval":
            if args.evaluation["mode"] == "catalog":
                print(json.dumps(args.evaluation, ensure_ascii=False, indent=2))
                print("使用 p-ai eval --live 实际运行，模型和预算取自统一配置。")
                return 0
            print(f"评测完成：{args.evaluation['passed']}/{args.evaluation['total']} 个样本通过。")
            print(f"报告：{args.evaluation_path}")
            return 0 if args.evaluation["passed"] == args.evaluation["total"] else 1
        print("用户目录初始化完成。" if args.config_created else "用户目录已就绪，已有配置已保留。")
        print(f"配置：{args.config_path}\n会话：{args.app_home / 'sessions'}\n日志：{args.app_home / 'logs' / 'p-ai.log'}\nSkill：{args.app_home / 'skills'}")
        if not args.model_ready:
            print("模型尚未配置；可编辑 config.json 的 model 区块，或使用 init --import-config 导入已有配置。")
        return 0
    if args.command == "compact":
        print(json.dumps(args.compaction_result, ensure_ascii=False, indent=2))
        return 0
    if getattr(args, "state_displayed", False):
        return 0 if state.status == RunStatus.COMPLETED else 1
    if model_name is None:
        print("离线演示：模型响应由脚本提供，文件读取和 CSV 求和实际执行。")
    else:
        print(f"真实模型：{model_name}；文件工具和命令操作同一真实工作区。")
    display_state(state)
    return 0 if state.status == RunStatus.COMPLETED else 1
