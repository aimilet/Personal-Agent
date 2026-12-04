"""校验代理目录、操作幂等账本与宿主角色；磁盘事实不能创建新的工具实现或扩大权限。"""

import math
import re

from p_ai.agents.types import AgentLink, AgentRecords, STATUSES, TERMINAL
from p_ai.common.validation import json_snapshot
from p_ai.runtime.reference_types import MAX_INPUT_VERSION
from p_ai.sessions.journal import SessionError


def require(condition):
    """损坏错误仅暴露类别，不回显任务提示、路径内容或凭据。"""
    if not condition:
        raise SessionError("agent_session_corrupt", "代理身份、目录或操作账本无效")


def text(value, size):
    """报告与问题使用 UTF-8 字节边界，与生成时的截短规则一致。"""
    return type(value) is str and len(value.encode("utf-8")) <= size


def validate_report(record):
    """恢复只接受宿主报告的封闭结构，不能让任意 JSON 伪装成终态和验证。"""
    report = record["report"]
    require(type(report) is dict and set(report) == {"summary", "artifacts", "verification", "remaining", "stop_code", "unknown_effects"}
            and text(report["summary"], 1000) and type(report["artifacts"]) is list and len(report["artifacts"]) <= 6
            and type(report["remaining"]) is list and len(report["remaining"]) <= 4
            and all(text(item, 160) for item in report["remaining"])
            and (report["stop_code"] is None or text(report["stop_code"], 64)) and type(report["unknown_effects"]) is bool)
    verification = report["verification"]
    require(type(verification) is dict and set(verification) == {"completed", "commands"}
            and type(verification["completed"]) is bool and verification["completed"] == (record["status"] == "completed")
            and type(verification["commands"]) is list and len(verification["commands"]) <= 6)
    for artifact in report["artifacts"]:
        require(type(artifact) is dict and set(artifact) == {"path", "call_id"}
                and text(artifact["path"], 200) and text(artifact["call_id"], 64))
    for command in verification["commands"]:
        require(type(command) is dict and set(command) == {"call_id", "exit_code"}
                and text(command["call_id"], 64) and type(command["exit_code"]) is int
                and -(2 ** 31) <= command["exit_code"] < 2 ** 31)


def validate_agents(link, loop, tasks, state):
    """数量和字段严格校验，幂等操作还必须对应原始已保存工具调用。"""
    require(isinstance(link, AgentLink) and link.id == loop.agent_link.id
            and type(link.inherited_reference_revision) is int and 0 <= link.inherited_reference_revision <= MAX_INPUT_VERSION
            and len(link.applied_updates) <= 16 and len(set(link.applied_updates)) == len(link.applied_updates)
            and all(type(item) is str and re.fullmatch(r"(?:t[0-9]{1,5}_)?c[0-9]{1,4}|[sd]_[0-9a-f]{32}", item) for item in link.applied_updates))
    if loop.agents is None:
        require(link.id == "main" and link.tree is None and not link.applied_updates and link.inherited_reference_revision == 0)
        return set()
    if link.id != "main":
        require(re.fullmatch(r"a_[0-9a-f]{32}", link.id) is not None and link.tree is None)
        return set()
    tree = link.tree
    require(isinstance(tree, AgentRecords) and not link.applied_updates and link.inherited_reference_revision == 0)
    require(0 <= tree.model_calls <= loop.limits.max_model_calls
            and state.model_calls <= tree.model_calls
            and 0 <= tree.tool_calls <= loop.tasks.limits.max_calls
            and len(tree.children) <= loop.tasks.limits.max_jobs
            and len(tree.operations) <= loop.tasks.limits.max_calls
            and set(tree.notifications).issubset(tree.children))
    require(len({item.get("name") for item in tree.children.values()}) == len(tree.children))
    require(all(type(item) is dict and set(item) == {"kind"} and item["kind"] in {"status", "periodic"}
                for item in tree.notifications.values()))
    fields = {"id", "name", "prompt", "acceptance_criteria", "parent_id", "fork_checkpoint", "extensions_ref",
              "status", "phase", "progress", "step_id", "last_activity", "model_calls", "tool_calls", "questions",
              "cancel_requested", "report_id", "report", "published", "seen"}
    reports = set()
    for identifier, record in tree.children.items():
        require(re.fullmatch(r"a_[0-9a-f]{32}", identifier) is not None and type(record) is dict and set(record) == fields)
        require(record["id"] == identifier and record["parent_id"] == state.id
                and type(record["name"]) is str and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", record["name"]) is not None
                and type(record["prompt"]) is str and 0 < len(record["prompt"]) <= 4096
                and type(record["acceptance_criteria"]) is list and 1 <= len(record["acceptance_criteria"]) <= 8
                and all(type(item) is str and 0 < len(item) <= 512 for item in record["acceptance_criteria"]))
        require(record["fork_checkpoint"] in loop.session.journal.blocks
                and record["extensions_ref"] in loop.session.journal.blocks
                and loop.session.journal.blocks[record["fork_checkpoint"]].get("type") == "SessionSnapshot"
                and record["status"] in STATUSES and type(record["phase"]) is str
                and type(record["step_id"]) is str and type(record["last_activity"]) in (int, float)
                and math.isfinite(record["last_activity"]) and record["last_activity"] >= 0
                and type(record["model_calls"]) is int and 0 <= record["model_calls"] <= tree.model_calls
                and type(record["tool_calls"]) is int and 0 <= record["tool_calls"] <= tree.tool_calls
                and all(type(record[key]) is bool for key in ("cancel_requested", "published", "seen")))
        require(type(record["report_id"]) is str and re.fullmatch(r"e_[0-9a-f]{32}", record["report_id"]) is not None)
        reports.add(record["report_id"])
        require(type(record["questions"]) is list and len(record["questions"]) <= 3)
        for question in record["questions"]:
            require(type(question) is dict and set(question) == {"id", "title", "options"}
                    and (question["id"] is None or type(question["id"]) is str and re.fullmatch(r"q[0-9]{1,2}", question["id"]))
                    and text(question["title"], 512) and type(question["options"]) is list and len(question["options"]) <= 3
                    and all(text(item, 128) for item in question["options"]))
        progress = record["progress"]
        require(type(progress) is dict and set(progress) == {"completed", "total", "current"}
                and type(progress["completed"]) is int and type(progress["total"]) is int
                and 0 <= progress["completed"] <= progress["total"] <= 32
                and (progress["current"] is None or type(progress["current"]) is str and len(progress["current"].encode()) <= 256))
        json_snapshot(record["questions"], 8192)
        if record["report"] is not None:
            require(type(record["report"]) is dict and record["status"] in TERMINAL)
            validate_report(record)
            json_snapshot(record["report"], 8192)
        require(not record["published"] or record["report"] is not None)
        require(not record["seen"] or record["published"])
        received = [item for item in tasks.observations if item.call_id == record["report_id"]]
        if record["published"]:
            require(len(received) == 1 and received[0].tool == "spawn_agents"
                    and received[0].arguments == {"agent_id": identifier}
                    and type(received[0].output) is dict and received[0].output.get("report") == record["report"])
        else:
            require(not received)
    require(len(reports) == len(tree.children)
            and sum(item["status"] not in TERMINAL for item in tree.children.values()) <= loop.agents.limits.max_agents)
    assigned = []
    for key, operation in tree.operations.items():
        require(type(operation) is dict and set(operation) == {"name", "arguments", "agent_ids", "done"}
                and operation["name"] in {"spawn_agents", "update_agent", "cancel_agent"}
                and type(operation["agent_ids"]) is list and 1 <= len(operation["agent_ids"]) <= 5
                and set(operation["agent_ids"]).issubset(tree.children) and type(operation["done"]) is bool
                and key in tasks.calls and tasks.calls[key]["name"] == operation["name"]
                and tasks.calls[key]["arguments"] == operation["arguments"])
        loop.tools.prepare(operation["name"], operation["arguments"])
        require(len(set(operation["agent_ids"])) == len(operation["agent_ids"]))
        if operation["name"] == "spawn_agents":
            specs = operation["arguments"]["agents"]
            require(len(specs) == len(operation["agent_ids"]))
            for identifier, spec in zip(operation["agent_ids"], specs):
                require(all(tree.children[identifier][field] == value for field, value in spec.items()))
                assigned.append(identifier)
        else:
            require(operation["agent_ids"] == [operation["arguments"]["agent_id"]])
    require(len(set(assigned)) == len(assigned) and set(assigned) == set(tree.children))
    return {item["report_id"] for item in tree.children.values() if item["published"]}
