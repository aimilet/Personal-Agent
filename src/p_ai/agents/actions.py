"""实现代理工具的幂等控制操作；原调用 ID 关联创建、更新和取消，恢复不重复派发。"""

import asyncio
from copy import deepcopy
import json
import time
from uuid import uuid4

from p_ai.agents.types import TERMINAL
from p_ai.common.validation import json_snapshot
from p_ai.runtime.control import StopRun
from p_ai.runtime.types import RunStatus
from p_ai.tools.executor import ToolError


def get(supervisor, identifier):
    """只解析当前代理树的宿主句柄，不接受 OS PID、路径或其他会话的 ID。"""
    record = supervisor.records.children.get(identifier)
    if record is None:
        raise ToolError("agent_not_found", "当前主会话没有这个子代理")
    return record


def public_record(record):
    """分离模型可见状态和宿主恢复位置，原始提示、日志路径及历史不回填主上下文。"""
    return {key: deepcopy(record[key]) for key in ("id", "name", "status", "phase", "progress", "last_activity",
        "model_calls", "tool_calls", "questions", "report_id", "report")}


def page(supervisor, identifiers, offset=0):
    """按 UTF-8 JSON 大小分页，五份中文报告也不会挤破单工具输出上限。"""
    if offset > len(identifiers):
        raise ToolError("invalid_offset", "代理列表偏移超过记录数量")
    items = []
    for identifier in identifiers[offset:offset + 5]:
        candidate = public_record(get(supervisor, identifier))
        if len(json.dumps([*items, candidate], ensure_ascii=False).encode()) > 12_000:
            break
        items.append(candidate)
    end = offset + len(items)
    return {"agents": items, "next_offset": end if end < len(identifiers) else None,
            "total": len(identifiers), "tree_model_calls": supervisor.records.model_calls,
            "tree_tool_calls": supervisor.records.tool_calls}


async def spawn(supervisor, arguments, call_id):
    """整个批次先验证和持久登记，再初始化分支文件，最后才启动子循环。"""
    from p_ai.agents.lifecycle import open_child, launch
    operation = supervisor.records.operations.get(call_id)
    if operation is None:
        specs = arguments["agents"]
        names = [item["name"] for item in specs]
        existing = supervisor.records.children
        if len(set(names)) != len(names) or set(names) & {item["name"] for item in existing.values()}:
            raise ToolError("duplicate_agent_name", "代理名称必须在当前主会话中唯一")
        if sum(item["status"] not in TERMINAL for item in existing.values()) + len(specs) > supervisor.limits.max_agents:
            raise ToolError("agent_limit", "活动子代理含待审批、中断代理，最多五个且不能超过配置")
        if len(existing) + len(specs) > supervisor.root.tasks.limits.max_jobs:
            raise ToolError("agent_record_limit", "当前会话的累计代理记录已达到上限")
        journal = supervisor.root.session.journal
        if journal.redacted(arguments):
            raise ToolError("agent_secret_prompt", "分派参数包含已知凭据，不能把凭据作为子任务提示保存")
        fork = journal.latest["state"]
        extension = journal.put(supervisor.root.tools.resources.extensions)
        identifiers = []
        for spec in specs:
            identifier = "a_" + uuid4().hex
            identifiers.append(identifier)
            existing[identifier] = {"id": identifier, **deepcopy(spec), "parent_id": supervisor.root.state.id,
                "fork_checkpoint": fork, "extensions_ref": extension, "status": "prepared", "phase": "planning",
                "step_id": supervisor.root.tasks.current[1], "last_activity": time.time(),
                "model_calls": 0, "tool_calls": 0, "questions": [], "cancel_requested": False,
                "progress": {"completed": 0, "total": 0, "current": None},
                "report_id": "e_" + uuid4().hex, "report": None, "published": False, "seen": False}
        operation = {"name": "spawn_agents", "arguments": deepcopy(arguments), "agent_ids": identifiers, "done": False}
        supervisor.records.operations[call_id] = operation
        supervisor.save("agents.reserved")
    for identifier in operation["agent_ids"]:
        await open_child(supervisor, get(supervisor, identifier))
    operation["done"] = True
    supervisor.save("agents.spawned")
    for identifier in operation["agent_ids"]:
        record = get(supervisor, identifier)
        if record["status"] not in TERMINAL:
            launch(supervisor, record)
    return {"agents": [{"id": key, "name": get(supervisor, key)["name"], "status": get(supervisor, key)["status"]}
                       for key in operation["agent_ids"]]}


async def update(supervisor, arguments, call_id):
    """原始消息保存于主操作账本，子代理按消息 ID 恰好应用一次；批准不在此通道。"""
    from p_ai.agents.lifecycle import launch
    record = get(supervisor, arguments["agent_id"])
    existing = supervisor.records.operations.get(call_id)
    if existing is None:
        if record["status"] in TERMINAL:
            raise ToolError("agent_finished", "子代理已经结束，需要新任务时请重新分派")
        if supervisor.root.session.journal.redacted(arguments):
            raise ToolError("agent_secret_prompt", "后续要求包含已知凭据，不能作为子代理指令保存")
        updates = [item for item in supervisor.records.operations.values()
                   if item["name"] == "update_agent" and record["id"] in item["agent_ids"]]
        if len(updates) >= 16:
            raise ToolError("agent_update_limit", "单个子代理最多接收十六次后续更新")
        if "question_id" in arguments:
            question = supervisor.loops[record["id"]].tasks.records.questions.get(arguments["question_id"])
            if question is None or question["status"] != "pending":
                raise ToolError("question_not_pending", "子代理没有这个待答问题")
        supervisor.records.operations[call_id] = {"name": "update_agent", "arguments": deepcopy(arguments),
                                                 "agent_ids": [record["id"]], "done": False}
        supervisor.save("agents.update_queued")
    child = supervisor.loops[record["id"]]
    child.tasks.wake.set()
    if record["status"] not in TERMINAL:
        supervisor.sync(child)
        launch(supervisor, record)
    return {"agent_id": record["id"], "message_id": call_id, "status": "accepted"}


async def cancel(supervisor, arguments, call_id):
    """取消请求先保存，恢复能完成尚未收敛的取消，而不会复活这个代理。"""
    from p_ai.agents.lifecycle import stop_child, settle
    record = get(supervisor, arguments["agent_id"])
    if call_id not in supervisor.records.operations:
        supervisor.records.operations[call_id] = {"name": "cancel_agent", "arguments": deepcopy(arguments),
                                                 "agent_ids": [record["id"]], "done": False}
        if record["status"] not in TERMINAL:
            record["cancel_requested"] = True
        supervisor.save("agents.cancel_requested")
    if record["cancel_requested"] and record["status"] not in TERMINAL:
        await stop_child(supervisor, record["id"])
        child = supervisor.loops[record["id"]]
        if child.state.status.value not in TERMINAL:
            child._finish(RunStatus.CANCELLED, "agent_cancelled", "主代理取消了子任务")
            child._checkpoint("agent.cancelled")
        settle(supervisor, record, child)
    supervisor.records.operations[call_id]["done"] = True
    supervisor.save("agents.cancel_applied")
    return public_record(record)


async def wait(supervisor, arguments):
    """等待状态变化，真正等待人类时沿用根预算暂停与非交互持久等待语义。"""
    identifiers = arguments["agent_ids"]
    records = [get(supervisor, key) for key in identifiers]
    if all(record["status"] in TERMINAL for record in records):
        return page(supervisor, identifiers)
    milliseconds = arguments.get("timeout_ms", 1000)
    if milliseconds:
        runtime = supervisor.root.tasks
        runtime.foreground_wait = True
        try:
            supervisor.changed.clear()
            if not supervisor.working and (runtime.broker is None or not runtime.broker.connected):
                status = RunStatus.WAITING_APPROVAL if any(record["status"] == "waiting_approval" for record in records) else RunStatus.WAITING_INPUT
                raise StopRun(status, "agents_waiting", "子代理等待用户批准或主代理补充信息；恢复后继续原任务")
            try:
                async with asyncio.timeout(milliseconds / 1000):
                    await supervisor.changed.wait()
            except TimeoutError:
                pass  # 等待截止只返回最新状态，不取消子任务或推断成功。
        finally:
            runtime.foreground_wait = False
    return page(supervisor, identifiers)


async def invoke(supervisor, name, arguments, call_id):
    """恢复同一控制调用时校验原参数，读取工具不产生新的代理执行。"""
    arguments = json_snapshot(arguments, 16_384)
    previous = supervisor.records.operations.get(call_id)
    if previous is not None and (previous["name"] != name or previous["arguments"] != arguments):
        raise ToolError("agent_operation_changed", "同一代理控制调用不能更换工具或参数")
    if name == "list_agents":
        return page(supervisor, list(supervisor.records.children), arguments.get("offset", 0))
    if name == "wait_agents":
        return await wait(supervisor, arguments)
    return await {"spawn_agents": spawn, "update_agent": update, "cancel_agent": cancel}[name](supervisor, arguments, call_id)
