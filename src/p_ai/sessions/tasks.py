"""校验工具任务快照及跨记录关系，恢复只安装事实，不从磁盘启动进程或执行脚本。"""

import re

from p_ai.common.validation import json_snapshot
from p_ai.runtime.task_types import TaskRecords
from p_ai.sessions.journal import SessionError


def require(valid):
    """统一返回不包含原始参数和凭据的损坏错误。"""
    if not valid:
        raise SessionError("session_corrupt", "工具任务记录的类型、状态或关联无效")


def validate_tasks(records, loop, outputs, agent_reports=(), *, input_version=0):
    """对数量、阶段、结果引用和输入版本进行独立校验，拒绝伪造或无主任务。"""
    require(isinstance(records, TaskRecords))
    if loop.tasks is None:
        require(not records.jobs and not records.calls and not records.questions and not records.observations and not records.patches)
        return
    limits = loop.tasks.limits
    require(0 <= records.call_count == len(records.calls) <= limits.max_calls
            and len(records.jobs) <= limits.max_jobs
            and len(records.questions) <= 16 and len(records.observations) <= limits.max_calls + limits.max_jobs)
    fields = {"name", "arguments", "step_id", "parent", "index", "stage", "outcome", "external", "input_version", "redacted"}
    for identifier, call in records.calls.items():
        require(re.fullmatch(r"(?:t[0-9]{1,5}_)?c[0-9]{1,4}|[sd]_[0-9a-f]{32}|a_[0-9a-f]{32}_c[0-9]{1,4}", identifier) is not None
                and type(call) is dict and set(call) == fields)
        require(type(call["name"]) is str and type(call["arguments"]) is dict and type(call["step_id"]) is str
                and (call["parent"] is None or type(call["parent"]) is str)
                and type(call["index"]) is int and 0 <= call["index"] <= limits.max_calls
                and type(call["external"]) is bool and type(call["redacted"]) is bool
                and type(call["input_version"]) is int and 0 <= call["input_version"] <= input_version
                and call["stage"] in {"prepared", "approval", "authorized", "started", "result", "cancelled"})
        if call["parent"] is not None:
            require(call["parent"] in records.calls or call["parent"] in records.jobs)
        if call["stage"] == "result":
            outcome = call["outcome"]
            require(type(outcome) is dict and set(outcome) == {"status", "output", "error_code", "message"}
                    and outcome["status"] in {"success", "error", "unknown"})
        else:
            require(call["outcome"] is None)
        if call["redacted"] and call["stage"] in {"prepared", "approval", "authorized"}:
            raise SessionError("session_redacted_arguments", "待执行子调用参数已脱敏，不能自动恢复")
        loop.tools.is_inspection(call["name"])
        json_snapshot(call["arguments"], 16_384)
    known_outputs = {output.id: output for output in outputs}
    positions = [(call["parent"], call["index"]) for call in records.calls.values() if call["parent"] is not None]
    require(len(positions) == len(set(positions)))
    for identifier, job in records.jobs.items():
        require(type(job) is dict and job.get("kind") in {"process", "cell"}
                and re.fullmatch(r"[pk]_[0-9a-f]{32}", identifier) is not None
                and job.get("status") in {"running", "completed", "failed", "cancelled", "unknown", "interrupted", "waiting_approval"}
                and job.get("call_id") in records.calls and type(job.get("step_id")) is str
                and type(job.get("consumed")) is bool and type(job.get("seen")) is bool
                and type(job.get("input_version")) is int and 0 <= job["input_version"] <= input_version)
        if job["kind"] == "process":
            require(identifier.startswith("p_") and type(job.get("scope")) is dict and type(job.get("tty")) is bool
                    and type(job.get("cursor")) is dict and set(job["cursor"]) == {"stdout", "stderr"}
                    and all(type(value) is int and 0 <= value < 2 ** 53 for value in job["cursor"].values())
                    and type(job.get("timeout_ms")) is int and 100 <= job["timeout_ms"] <= limits.command_timeout_ms
                    and type(job.get("head_limit")) is int and 512 <= job["head_limit"] <= loop.tools.resources.per_stream_bytes)
            if job.get("output_id") is not None:
                require(job["output_id"] in known_outputs and job["exit_code"] == known_outputs[job["output_id"]].exit_code)
            else:
                require(job.get("exit_code") is None)
            require(job["status"] not in {"completed", "cancelled"} or job.get("output_id") is not None)
        else:
            require(identifier.startswith("k_") and type(job.get("source")) is str and len(job["source"].encode()) <= 12_288
                    and type(job.get("cursor")) is dict and set(job["cursor"]) == {"stdout", "stderr"}
                    and all(type(value) is int and 0 <= value < 2 ** 53 for value in job["cursor"].values())
                    and type(job.get("head_limit")) is int and 512 <= job["head_limit"] <= loop.tools.resources.per_stream_bytes
                    and type(job.get("timeout_ms")) is int and 100 <= job["timeout_ms"] <= limits.command_timeout_ms)
            if job.get("output_id") is not None:
                require(job["output_id"] in known_outputs and job["exit_code"] == known_outputs[job["output_id"]].exit_code)
            else:
                require(job.get("exit_code") is None)
            require(job["status"] not in {"completed", "cancelled"} or job.get("output_id") is not None)
    for identifier, question in records.questions.items():
        require(re.fullmatch(r"(?:t[0-9]{1,5}_)?q[0-9]{1,2}", identifier) is not None and type(question) is dict
                and set(question) == {"title", "options", "status", "answer", "blocks", "required"})
        require(type(question["title"]) is str and 0 < len(question["title"]) <= 2048
                and type(question["options"]) is list and len(question["options"]) <= 3
                and all(type(value) is str and 0 < len(value) <= 256 for value in question["options"])
                and type(question["blocks"]) is list and len(question["blocks"]) <= 32
                and all(type(value) is str for value in question["blocks"]) and type(question["required"]) is bool
                and question["status"] in {"pending", "answered"}
                and (question["answer"] is None if question["status"] == "pending" else
                     type(question["answer"]) is str and 0 < len(question["answer"].encode()) <= 16_384))
    ids = [item.call_id for item in records.observations]
    require(len(set(ids)) == len(ids))
    allowed = set(records.calls) | set(agent_reports) | {job["result_id"] for job in records.jobs.values() if "result_id" in job}
    require(set(ids).issubset(allowed))
    for identifier, changes in records.patches.items():
        require(identifier in records.calls and type(changes) is list and 1 <= len(changes) <= 16)
        for change in changes:
            require(type(change) is dict and change.get("status") in {"prepared", "started", "applied", "failed", "unknown"}
                    and type(change.get("path")) is str and len(change["path"]) <= 512)


def install_tasks(records, runtime):
    """进程与 JS 内存不跨重启恢复；已经返回的结果和待审批请求保持原事实。"""
    runtime.records = records
    runtime.processes.records = records.jobs
    runtime.processes.live.clear()
    for job in records.jobs.values():
        if job["status"] == "running":
            job["status"] = "unknown" if job["kind"] == "process" else "interrupted"
            job["consumed"], job["seen"] = False, False
