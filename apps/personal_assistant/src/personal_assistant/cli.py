"""个人助理入口：普通命令连接常驻宿主，原生窗口在主线程运行，初始化与迁移保持显式独占。"""

import argparse
import asyncio
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from p_ai.app.storage import read_json
from p_ai.common.validation import HarnessError
from personal_assistant.application import Application
from personal_assistant.config import checked_path, default_root, initialize, load_settings
from personal_assistant.contracts import FEEDBACK_ACTIONS
from personal_assistant.demo import run_demo
from personal_assistant.host_lifecycle import configured_service, ensure_service
from personal_assistant.ipc import Client
from personal_assistant.cli_remote import execute_remote
from personal_assistant.terminal import emit


def parser() -> argparse.ArgumentParser:
    """保持独立命令空间，避免向 p-ai 原有 CLI 添加个人业务选项。"""
    result = argparse.ArgumentParser(prog="personal-assistant", description="单用户主动助理：终端、原生窗口与常驻宿主")
    result.add_argument("--data-dir", type=checked_path, help="独立应用数据目录")
    sub = result.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="创建私有应用配置")
    init.add_argument("--p-ai-config", type=checked_path)
    sub.add_parser("demo", help="使用临时目录运行固定离线场景")
    sub.add_parser("chat", help="连接宿主持续对话，关闭终端后后台继续")
    sub.add_parser("work", help="执行已排队的后台工作直到没有可运行项")
    serving = sub.add_parser("serve", help="在当前终端运行唯一宿主")
    serving.add_argument("--no-model", action="store_true", help="不启用模型，保留本地查看与管理")
    desktop = sub.add_parser("desktop", help="打开原生窗口，关闭窗口后后台继续")
    desktop.add_argument("--no-model", action="store_true", help="不启用模型，保留本地查看与管理")
    sub.add_parser("shutdown", help="保存检查点并退出宿主")
    search = sub.add_parser("memory-search", help="按图关系与语义查询有来源的记忆")
    search.add_argument("query")
    search.add_argument("--scope", action="append", default=[])
    search.add_argument("--as-of", help="明确的含时区历史时刻")
    indexing = sub.add_parser("memory-index", help="处理已提交的图更新和记忆可读视图")
    indexing.add_argument("--retry", metavar="操作ID", help="使用原身份重试一个失败图更新，保留已消耗预算")
    indexing.add_argument("--retry-views", action="store_true", help="重新检查失败视图，仍保留人工编辑冲突")
    connecting = sub.add_parser("mail-connect", help="导入私有 QQ 授权码并验证邮箱 MCP 连接，须先停止宿主")
    connecting.add_argument("--authorization-file", required=True, type=checked_path)
    connecting.add_argument("--email", required=True)
    connecting.add_argument("--mailbox", default="INBOX")
    connecting.add_argument("--interval", type=int, help="轮询周期（秒）；新连接默认 60，重新导入时沿用原设置")
    connecting.add_argument("--account", help="重新连接原 QQ 账号，保留游标和来源")
    binding = sub.add_parser("mail-bind", help="把 QQ 来源范围绑定到已有持续工作委托")
    binding.add_argument("mandate_id")
    binding.add_argument("--account", required=True)
    binding.add_argument("--sender")
    binding.add_argument("--subject-contains", default="")
    sub.add_parser("sources", help="查看 QQ 连接与同步状态")
    sub.add_parser("source-sync", help="立即检查活跃 QQ 连接的增量邮件，使用已有宿主")
    sub.add_parser("mail-disconnect", help="停止 QQ 连接的新请求").add_argument("account_id")
    forgetting_source = sub.add_parser("source-forget", help="遗忘本地邮件及派生工作，不删除 QQ 远端邮件")
    forgetting_source.add_argument("account_id")
    forgetting_source.add_argument("message_id")
    migration = sub.add_parser("migrate", help="检查旧工作；显式 --apply 才备份并升级数据库及会话")
    migration.add_argument("--apply", action="store_true", help="按已检查的计划执行迁移，未给出要求的旧工作保持阻塞")
    migration.add_argument("--plan", type=checked_path, help="私有 JSON 文件，jobs/mandates 将对象 ID 映射到交付条目")
    send = sub.add_parser("send", help="发送一条消息并等待处理")
    send.add_argument("text")
    send.add_argument("--conversation", default="main")
    send.add_argument("--event-id")
    for name in ("status", "suggestions", "memories", "matters", "mandates", "jobs", "notices"):
        sub.add_parser(name)
    for name in ("pause", "resume", "stop"):
        sub.add_parser(name).add_argument("mandate_id")
    sub.add_parser("job").add_argument("job_id")
    answer = sub.add_parser("answer")
    answer.add_argument("job_id")
    answer.add_argument("text")
    opening = sub.add_parser("open")
    opening.add_argument("suggestion_id")
    feedback = sub.add_parser("feedback")
    feedback.add_argument("suggestion_id")
    feedback.add_argument("action", choices=FEEDBACK_ACTIONS)
    feedback.add_argument("--until")
    edit = sub.add_parser("edit")
    edit.add_argument("memory_id")
    edit.add_argument("version", type=int)
    edit.add_argument("content")
    cancel = sub.add_parser("cancel")
    cancel.add_argument("matter_id")
    forgetting = sub.add_parser("forget")
    forgetting.add_argument("memory_id")
    forgetting.add_argument("version", type=int)
    importing = sub.add_parser("import-note")
    importing.add_argument("memory_id")
    return result


async def execute(args):
    """查询不隐式启动模型；chat/send/work 明确启动或连接宿主，独占维护命令不能抢占运行中的库。"""
    root = args.data_dir or default_root()
    if args.command == "demo":
        if args.data_dir:
            emit(await run_demo(root))
        else:
            with TemporaryDirectory(prefix="personal-assistant-demo-") as temporary:
                emit(await run_demo(Path(temporary) / "assistant"))
        return
    if args.command == "init":
        initialize(root, p_ai_config=args.p_ai_config)
        emit(f"应用配置：{root / 'assistant.json'}\n记忆笔记：{root / 'notes'}")
        return
    if args.command == "serve":
        return await configured_service(root, no_model=args.no_model)
    if args.command == "migrate":
        from personal_assistant.migration import migrate
        report = await migrate(root, load_settings(root), plan=read_json(args.plan) if args.plan else None, apply=args.apply)
        emit(report)
        return 2 if report.get("blocked_jobs") else 0
    if args.command in ("mail-connect", "memory-index"):
        return await maintenance(root, args)
    if args.command in ("chat", "send", "work"):
        client, info = await ensure_service(root)
    else:
        client = Client(root)
        info = await client.connect()
    return await execute_remote(client, info, args)


async def maintenance(root, args):
    """需要停止宿主的显式维护复用原业务入口；不提供第二个常驻写库进程。"""
    async with Application(root, load_settings(root), background=False) as app:
        if args.command == "mail-connect":
            emit(await app.mail.connect(args.email, args.authorization_file, args.mailbox,
                                        account_id=args.account, interval_seconds=args.interval))
            return
        if not app.graph.enabled:
            raise HarnessError("graph_not_configured", "请先配置独立图记忆进程")
        if args.retry:
            await app.graph.retry(args.retry)
        if args.retry_views:
            await app.db.call(lambda c: c.execute("UPDATE memory_view_updates SET state='pending',error_code=NULL WHERE state='failed'"), write=True)
        while await app.views.step() or await app.graph.step() or await app.references.step():
            pass
        emit({**await app.graph.status(), "worker": await app.graph.gateway.request("cli_status", "status", {})})


def main():
    """终端和窗口共用明确启动参数；错误不回显凭据、原始模型响应或用户正文。"""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        args = parser().parse_args()
        if args.command == "desktop":
            from personal_assistant.ui.desktop import run_desktop
            run_desktop(args.data_dir or default_root(), no_model=args.no_model)
            return
        code = asyncio.run(execute(args))
        if code:
            raise SystemExit(code)
    except HarnessError as exc:
        emit(f"{exc.code}：{exc}")
        raise SystemExit(1) from None
    except (OSError, TimeoutError):
        emit("应用 I/O 或等待失败；已经接收的操作保留，请核对宿主状态。")
        raise SystemExit(1) from None
    except BaseExceptionGroup:
        emit("宿主或连接发生异常；已提交状态保留，请查看私有 host.log。")
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        emit("当前入口已关闭；后台宿主请用 shutdown 显式退出。")
