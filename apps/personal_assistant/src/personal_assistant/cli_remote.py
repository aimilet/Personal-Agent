"""单次终端命令到宿主 API 的映射；查询不启动宿主，显式工作入口可启动并连接唯一实例。"""

from datetime import datetime, timezone

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import parse_time
from personal_assistant.terminal import chat, emit, show_notices, show_suggestions, wait_event


async def wait_jobs(client):
    """等待当前可运行工作结束；暂停、待答复和未来预约不使终端一直等待。"""
    await client.call("drain", timeout=3600)
    instance, after = client.instance, -1
    while True:
        jobs = await client.call("jobs")
        now = datetime.now(timezone.utc)
        if not any(item["state"] == "running" or item["state"] == "queued" and
                   (item["not_before"] is None or parse_time(item["not_before"]) <= now) for item in jobs):
            return jobs
        value = await client.watch(instance, after)
        instance, after = value["instance"], value["revision"]


async def execute_remote(client, info, args):
    """CLI 不再直接操作业务库；与窗口共用同一份当前状态、版本门和明确授权。"""
    name = args.command
    if name == "chat":
        return await chat(client, info)
    if name == "send":
        receipt = await client.call("send", {"text": args.text, "conversation_id": args.conversation}, identity=args.event_id)
        result = await wait_event(client, receipt["event_id"], info["model_timeout"] * info["event_attempts"] + 90)
        emit(result)
        await show_suggestions(client)
        return 0 if result["state"] in ("applied", "excluded") else 2 if result["error_code"] == "daily_budget" else 1
    if name == "shutdown":
        await client.call("shutdown")
        emit("助理宿主已退出，检查点已保存。")
        return
    if name == "work":
        if not info["jobs_enabled"]:
            raise HarnessError("host_model_disabled", "当前宿主未启用后台模型，请先退出并用正常模式启动宿主")
        result = await wait_jobs(client)
        await show_notices(client)
        emit(result)
        return
    if name in ("status", "memories", "matters", "mandates", "jobs", "sources"):
        emit(await client.call(name))
        return
    if name == "suggestions":
        await show_suggestions(client)
        return
    if name == "notices":
        await show_notices(client)
        return
    if name == "memory-search":
        emit(await client.call("memory_search", {"query": args.query, "scopes": args.scope, "as_of": args.as_of}))
        return
    if name == "job":
        emit(await client.call("job", {"job_id": args.job_id}))
        return
    if name == "open":
        emit(await client.call("open", {"suggestion_id": args.suggestion_id}))
        return
    method, params, message = None, {}, "操作已保存。"
    if name == "feedback":
        method, params, message = "feedback", {"suggestion_id": args.suggestion_id, "action": args.action, "until": args.until}, "反馈已保存。"
    elif name in ("edit", "forget"):
        method, params = name, {"memory_id": args.memory_id, "version": args.version}
        if name == "edit": params["content"] = args.content
        message = "记忆修订已保存。" if name == "edit" else "记忆来源已撤回。"
    elif name == "cancel":
        method, params, message = "cancel", {"matter_id": args.matter_id}, "事项已取消。"
    elif name == "import-note":
        method, params, message = "import_note", {"memory_id": args.memory_id}, "笔记修改已导入。"
    elif name in ("pause", "resume", "stop"):
        method, params = "mandate", {"mandate_id": args.mandate_id, "status": {"pause": "paused", "resume": "active", "stop": "cancelled"}[name]}
        message = "委托状态已更新。"
    elif name == "answer":
        method, params, message = "answer", {"job_id": args.job_id, "text": args.text}, "答复已保存，宿主将继续原工作。"
    elif name == "mail-bind":
        method, params = "mail_bind", {"mandate_id": args.mandate_id, "account_id": args.account, "scope": {
            "sender": args.sender, "subject_contains": args.subject_contains, "operations": ["mail_read_message"]}}
        message = "QQ 来源与持续委托已绑定。"
    elif name == "mail-disconnect":
        method, params, message = "mail_disable", {"account_id": args.account_id}, "QQ 连接已停止。"
    elif name == "source-forget":
        method, params = "source_forget", {"account_id": args.account_id, "message_id": args.message_id}
        message = "本地邮件及派生工作已撤回，远端邮件保持原样。"
    elif name == "source-sync":
        emit(await client.call("source_sync", {}))
        return
    if method is None:
        raise HarnessError("invalid_command", "命令未接入宿主")
    await client.call(method, params)
    emit(message)
