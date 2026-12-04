"""打开、运行和回收子代理；子日志是执行事实来源，主目录保存可重建的状态与报告。"""

import asyncio
import time

from p_ai.agents.branch import initialize_branch, validate_branch_file
from p_ai.agents.types import TERMINAL
from p_ai.app.storage import directory
from p_ai.common.validation import HarnessError
from p_ai.runtime.types import RunStatus
from p_ai.sessions.journal import SessionError, SessionJournal
from p_ai.sessions.state import SessionStore, contract


async def open_child(supervisor, record):
    """初始化缺失的未开始分支，或读取原子检查点；绝不从 PID 猜测和重连进程。"""
    identifier = record["id"]
    previous = supervisor.loops.get(identifier)
    if previous is not None and previous.session.journal.fd >= 0:
        return previous
    if previous is not None:
        supervisor.pool.members.remove(previous.tools.resources)
        del supervisor.loops[identifier]
    with directory(supervisor.directory, create=True, private=True):
        path = supervisor.directory / (identifier + ".jsonl")
        journal = supervisor.stack.enter_context(SessionJournal(path, create=not path.exists(),
                                                secrets=supervisor.root.session.journal.secrets))
    metadata = {**supervisor.root.session.metadata, "agent": {"id": identifier,
        "parent_session": str(supervisor.root.session.journal.path), "parent_id": record["parent_id"],
        "fork_checkpoint": record["fork_checkpoint"]}}
    child = await supervisor.stack.enter_async_context(supervisor.factory(record, SessionStore(journal, metadata=metadata)))
    supervisor.attach(child, identifier)
    if journal.header is None or journal.latest is None:
        if record["status"] != "prepared":
            raise SessionError("agent_session_missing", "已经开始的子代理缺少可恢复初态")
        if journal.header is not None and (journal.header["contract"] != contract(child)
                or journal.header["metadata"] != metadata or journal.event_sequence):
            raise SessionError("agent_session_incomplete", "子日志初态不完整且宿主契约不匹配")
        initialize_branch(supervisor, child, record)
    else:
        child.restore()
        validate_branch_file(child, record, supervisor.root.session.journal.path)
        if child.state.status == RunStatus.COMPLETED or record["cancel_requested"]:
            if record["cancel_requested"] and child.state.status != RunStatus.COMPLETED:
                child.state.status = RunStatus.CANCELLED
            settle(supervisor, record, child)
        elif record["status"] not in TERMINAL:
            record["status"] = child.state.status.value if child.state.status in (
                RunStatus.WAITING_INPUT, RunStatus.WAITING_APPROVAL) else "interrupted"
    return child


def launch(supervisor, record):
    """每个代理同时只运行一个循环，状态等待和更新复用同一个实例。"""
    identifier = record["id"]
    previous = supervisor.running.get(identifier)
    if supervisor.closing or record["status"] in TERMINAL or previous is not None and not previous.done():
        return
    record["status"] = "running"
    supervisor.running[identifier] = asyncio.create_task(run_child(supervisor, record))


async def run_child(supervisor, record):
    """业务或模型失败成为子报告，持久化和宿主错误会停止整棵树。"""
    child = supervisor.loops[record["id"]]
    try:
        supervisor.sync(child)
        await child.resume()
    except asyncio.CancelledError:
        if not supervisor.closing and not record["cancel_requested"]:
            record["status"] = "interrupted"
        raise
    except SessionError as exc:
        supervisor.error = exc
        supervisor.root.tasks.wake.set()
    except HarnessError:
        # Loop 已保存安全错误代码；原始异常、请求正文和认证不进入父报告。
        if child.state.status != RunStatus.FAILED:
            child._finish(RunStatus.FAILED, "agent_failed", "子代理发生运行错误")
    except Exception as exc:
        supervisor.error = HarnessError("agent_runtime_error", "子代理宿主组件发生未处理错误")
        supervisor.error.__cause__ = exc
        supervisor.root.tasks.wake.set()
    finally:
        if supervisor.error is None:
            if supervisor.closing and not record["cancel_requested"] and child.state.status != RunStatus.COMPLETED:
                record["status"] = "interrupted" if child.state.status not in (
                    RunStatus.WAITING_INPUT, RunStatus.WAITING_APPROVAL) else child.state.status.value
                supervisor.save("agents.interrupted")
            else:
                settle(supervisor, record, child)
        supervisor.changed.set()
        supervisor.root.tasks.wake.set()


def short(text, limit=1000):
    """报告以 UTF-8 字节计量，截短正文仍能通过子日志查看完整内容。"""
    return (text or "").encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def completion_report(child):
    """摘要来自最终交付，文件和命令证据来自宿主观测，失败时也保留阶段产物。"""
    observations = [*child.state.observations, *child.tasks.records.observations]
    artifacts, commands = [], []
    for item in observations:
        output = item.output if isinstance(item.output, dict) else {}
        if item.tool in {"write_file", "edit_file", "apply_patch"}:
            if output.get("path"):
                artifacts.append({"path": short(str(output["path"]), 200), "call_id": item.call_id})
            for change in child.tasks.records.patches.get(item.call_id, []):
                if change["status"] == "applied":
                    artifacts.append({"path": short(change["path"], 200), "call_id": item.call_id})
        if item.tool in {"exec_command", "write_stdin"} and output.get("exit_code") is not None:
            commands.append({"call_id": item.call_id, "exit_code": output["exit_code"]})
    return {"summary": short(child.state.final_answer or child.state.stop_reason),
        "artifacts": artifacts[-6:], "verification": {"completed": child.state.status == RunStatus.COMPLETED,
        "commands": commands[-6:]}, "remaining": [short(step.description, 160) for step in child.state.plan
            if step.status.value != "completed"][:4], "stop_code": child.state.stop_code,
        "unknown_effects": bool(child.continuation.unknown_calls and (
            not child.continuation.inspected or child.continuation.unknown_external))}


def settle(supervisor, record, child):
    """终态先存在子检查点，再写主报告；固定 report_id 使跨文件恢复投递幂等。"""
    if record["published"]:
        if record["status"] != child.state.status.value:
            raise SessionError("agent_result_changed", "子文件终态与已经送达的报告不一致")
        return
    previous = record["status"]
    record.update(status=child.state.status.value, phase=child.state.phase, last_activity=time.time(),
                  model_calls=child.state.model_calls, tool_calls=child.tasks.records.call_count)
    if record["status"] in TERMINAL:
        record["report"] = completion_report(child)
    if previous != record["status"] or not record["published"]:
        supervisor.records.notifications[record["id"]] = {"kind": "status"}
        supervisor.save("agents.settled")
        supervisor.changed.set()
        supervisor.root.tasks.wake.set()


async def stop_child(supervisor, identifier):
    """先协作取消，未及时收敛再取消任务；Loop 会回收自己的进程，兄弟不受影响。"""
    child, running = supervisor.loops[identifier], supervisor.running.get(identifier)
    child.cancel()
    if running is not None and not running.done():
        done, _ = await asyncio.wait({running}, timeout=1)
        if not done:
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    await child.tasks.close()


async def monitor(supervisor):
    """固定周期采集已知状态，不调用模型猜测进度，也不因一段时间无输出判为失败。"""
    try:
        while True:
            await asyncio.sleep(supervisor.limits.progress_interval_seconds)
            live = [record for record in supervisor.records.children.values() if record["status"] not in TERMINAL]
            if live:
                for record in live:
                    supervisor.records.notifications[record["id"]] = {"kind": "periodic"}
                supervisor.save("agents.progress")
                supervisor.changed.set()
                supervisor.root.tasks.wake.set()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        supervisor.error = exc
        supervisor.root.tasks.wake.set()


async def close_tree(supervisor):
    """根暂停或取消时收敛所有活动子代理，保留可恢复的中断状态和已完成报告。"""
    supervisor.closing = True
    if supervisor.timer is not None:
        supervisor.timer.cancel()
        await asyncio.gather(supervisor.timer, return_exceptions=True)
    for identifier, child in supervisor.loops.items():
        if identifier != "main":
            child.cancel()
    pending = [task for task in supervisor.running.values() if not task.done()]
    if pending:
        _, unfinished = await asyncio.wait(pending, timeout=1)
        for task in unfinished:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    await supervisor.stack.aclose()
    supervisor.started = False
