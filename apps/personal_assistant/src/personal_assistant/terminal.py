"""终端对话作为宿主客户端；输入、通知与答复等待通过同一 IPC 契约，退出终端不结束后台工作。"""

import asyncio
import json
import sys

from p_ai.common.validation import HarnessError

ACTION_NAMES = {"采纳": "accept", "不喜欢这类": "reject_category", "这次不用": "dismiss",
                "延后": "snooze", "停止此事": "stop_matter", "停止这类": "stop_category", "撤回评价": "retract"}
MANDATE_ACTIONS = {"/pause": "paused", "/resume": "active", "/stop": "cancelled"}
HELP = """个人助理 · 对话 / 收件箱 / 委托 / 记忆
直接输入消息；后台工作期间可以继续输入、暂停或取消。
/suggestions             查看建议
/open 建议ID             打开关联对话
/main                    返回日常对话
/feedback 建议ID 动作 [时间]  采纳、不喜欢这类、这次不用、延后、停止此事、停止这类、撤回评价
/memories                查看记忆及版本
/edit 记忆ID 版本 内容    修订记忆
/forget 记忆ID 版本       遗忘来源及相关本地工作
/import-note 记忆ID       导入笔记正文
/matters                 查看事项
/cancel 事项ID           取消事项
/mandates                查看委托
/pause|/resume|/stop 委托ID  暂停、恢复或取消委托
/jobs                    查看后台工作
/job 工作ID              查看结果与产物
/answer 工作ID 内容       回答当前问题
/notices                 查看工作通知
/status                  查看当前状态
/quit                    关闭终端，宿主继续运行
/shutdown                保存检查点并退出助理宿主
"""


def safe_text(value):
    """移除终端控制字符与双向覆盖，正文不能伪造终端命令或覆盖已显示内容。"""
    return "".join(char for char in str(value) if char in "\n\t" or ord(char) >= 32 and ord(char) != 127
                   and not 0x80 <= ord(char) < 0xA0 and char not in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def emit(value):
    """只输出用户主动查看的内容；程序错误由调用方提供固定安全说明。"""
    print(safe_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)), flush=True)


async def show_suggestions(client, *, automatic=False):
    """真正打印后才登记展示，列表查询和订阅通知本身不增加反馈证据。"""
    values = await client.call("suggestions")
    if not values and not automatic:
        emit("当前没有可用建议。")
    for item in values:
        if automatic and item["shown_at"] is not None:
            continue
        emit(f"\n新建议 {item['id']}\n{item['text']}\n/open {item['id']}")
        if item["delivery_id"]:
            await client.call("shown", {"kind": "suggestion", "id": item["delivery_id"]})


async def show_notices(client):
    """打印未展示通知后记录回执，不把打开或确认通知当作新的工作授权。"""
    for item in await client.call("notices"):
        emit("\n" + item["text"])
        await client.call("shown", {"kind": "notice", "id": item["id"]})


async def wait_event(client, event_id, timeout):
    """只等待这一条输入的结果，不等待其他窗口或后台工作全部结束。"""
    instance, after = client.instance, -1
    async with asyncio.timeout(timeout):
        while True:
            result = await client.call("event", {"event_id": event_id})
            if result["state"] in ("applied", "failed", "excluded") or result["error_code"] == "daily_budget":
                return result
            change = await client.watch(instance, after)
            instance, after = change["instance"], change["revision"]


async def terminal_command(client, text, conversation_id):
    """命令与本地按钮采用相同的固定方法，所有版本及授权仍由宿主复核。"""
    parts, value = text.split(maxsplit=3), None
    command = parts[0]
    if command in MANDATE_ACTIONS and len(parts) == 2:
        await client.call("mandate", {"mandate_id": parts[1], "status": MANDATE_ACTIONS[command]})
        emit("委托状态已更新。")
    elif command == "/answer" and len(parts) >= 3:
        await client.call("answer", {"job_id": parts[1], "text": text.split(maxsplit=2)[2]})
        emit("答复已保存，工作将从原会话继续。")
    elif command == "/job" and len(parts) == 2:
        value = await client.call("job", {"job_id": parts[1]})
    elif command in ("/mandates", "/jobs", "/memories", "/matters", "/status") and len(parts) == 1:
        value = await client.call(command[1:])
    elif command == "/notices":
        value = await client.call("notices", {"history": True})
    elif command == "/help": emit(HELP)
    elif command == "/main":
        emit("已回到日常对话。")
        return "main"
    elif command == "/open" and len(parts) == 2:
        opened = await client.call("open", {"suggestion_id": parts[1]})
        emit(f"已打开：{opened['title']}\n来源：{opened['source']}\n请继续输入具体想聊的内容。")
        return opened["id"]
    elif command == "/feedback" and len(parts) >= 3:
        await client.call("feedback", {"suggestion_id": parts[1], "action": ACTION_NAMES.get(parts[2], parts[2]),
                                       "until": parts[3] if len(parts) == 4 else None})
        emit("反馈已保存。")
    elif command in ("/edit", "/forget") and len(parts) == (4 if command == "/edit" else 3):
        try:
            version = int(parts[2])
        except ValueError:
            raise HarnessError("invalid_version", "记忆版本必须为整数") from None
        args = {"memory_id": parts[1], "version": version}
        if command == "/edit": args["content"] = parts[3]
        await client.call(command[1:], args)
        emit("记忆修订已保存。" if command == "/edit" else "记忆来源及同源派生信息已撤回。")
    elif command == "/cancel" and len(parts) == 2:
        await client.call("cancel", {"matter_id": parts[1]})
        emit("事项已取消。")
    elif command == "/import-note" and len(parts) == 2:
        await client.call("import_note", {"memory_id": parts[1]})
        emit("笔记正文已导入。")
    elif command == "/suggestions": await show_suggestions(client)
    else: raise HarnessError("invalid_command", "命令或参数无效；输入 /help 查看用法")
    if value is not None:
        emit(value)
    return conversation_id


async def read_line(reader):
    """超长行整条丢弃，尾部不能被当作另一项控制命令。"""
    too_long = False
    while True:
        try:
            raw = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError as exc:
            await reader.readexactly(exc.consumed)
            too_long = True
            continue
        except asyncio.IncompleteReadError as exc:
            raw = exc.partial
        if too_long:
            raise HarnessError("text_too_large", "整条输入超过长度限制，未提交")
        return raw


async def chat(client, info):
    """同一终端可持续输入；关闭终端只取消自己的监听和等待，不停止宿主。"""
    emit(HELP)
    reader = asyncio.StreamReader(limit=32768)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    conversation_id, reports = "main", set()

    async def report(event_id):
        """单条答复保留实际失败状态，不能把接收回执当作已经完成。"""
        result = await wait_event(client, event_id, info["model_timeout"] * info["event_attempts"] + 90)
        emit("助理：" + (result["reply"] or "答复已随来源撤回。") if result["state"] == "applied" else result)

    async def notifications():
        """通过提交订阅刷新，空闲时不以高频轮询扫描数据库。"""
        instance, after = info["instance"], -1
        while True:
            await show_suggestions(client, automatic=True)
            await show_notices(client)
            change = await client.watch(instance, after)
            instance, after = change["instance"], change["revision"]
            if change["stopping"]:
                return

    try:
        async with asyncio.TaskGroup() as group:
            notification = group.create_task(notifications())
            try:
                while True:
                    try:
                        raw = await read_line(reader)
                        if not raw: break
                        text = raw.decode("utf-8").strip()
                        if not text: continue
                        if text in ("/quit", "/exit"): break
                        if text == "/shutdown":
                            notification.cancel()
                            for task in reports: task.cancel()
                            await client.call("shutdown")
                            emit("助理宿主已退出。")
                            break
                        if text.startswith("/"):
                            conversation_id = await terminal_command(client, text, conversation_id)
                        else:
                            receipt = await client.call("send", {"text": text, "conversation_id": conversation_id})
                            emit("已接收 " + receipt["event_id"])
                            task = group.create_task(report(receipt["event_id"]))
                            reports.add(task)
                            task.add_done_callback(reports.discard)
                    except UnicodeError: emit("输入必须采用 UTF-8。")
                    except HarnessError as exc: emit(f"{exc.code}：{exc}")
            finally:
                notification.cancel()
                for task in reports: task.cancel()
    finally:
        transport.close()
