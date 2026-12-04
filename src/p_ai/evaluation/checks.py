"""以独立程序和文件哈希验收模型产物；生成代码只在默认工作区沙箱里执行。"""

import hashlib
import json
import shlex

from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.sessions.journal import unique_object
from p_ai.tools.coding import make_coding_tools


def fingerprints(workspace, names):
    """记录模型不得修改的输入基线，验收时不依赖它自行报告测试成功。"""
    return {name: hashlib.sha256((workspace / name).read_bytes()).hexdigest() for name in names}


async def check_artifacts(workspace, program, expected, baseline, protected):
    """宿主提供固定检查程序；脚本 stdout 必须是预期 JSON，退出零不足以通过。"""
    tools = make_coding_tools(workspace, mode="default", protected_paths=protected)
    try:
        prepared = tools.prepare("exec_command", {"cmd": "python3 -c " + shlex.quote(program),
            "yield_time_ms": 1000, "timeout_ms": 10_000, "max_output_tokens": 2000})
        outcome = await tools.execute(await tools.authorize(prepared))
        while outcome.status == "success" and outcome.output.get("status") == "running":
            prepared = tools.prepare("write_stdin", {"session_id": outcome.output["session_id"],
                "yield_time_ms": 1000, "max_output_tokens": 2000})
            outcome = await tools.execute(await tools.authorize(prepared))
        result = outcome.output if isinstance(outcome.output, dict) else {}
        actual = None
        valid = False
        output_id = result.get("output_id")
        if output_id:
            saved = tools.resources.output(output_id)
            if saved.exit_code == 0 and not saved.timed_out and not saved.stdout_omitted and len(saved.stdout) <= 16_384:
                try:
                    actual = json_snapshot(json.loads(saved.stdout.decode("utf-8"), object_pairs_hook=unique_object), 16_384)
                    valid = actual == expected
                except (UnicodeError, ValueError, RecursionError, HarnessError):
                    valid = False
        current = {}
        for name in baseline:
            prepared = tools.prepare("read_file", {"path": name, "limit": 1, "refresh": True})
            observed = await tools.execute(await tools.authorize(prepared))
            if observed.status == "success":
                current[name] = observed.output["revision"]
        unchanged = current == baseline
        return {"passed": valid and unchanged, "program_passed": valid,
                "inputs_unchanged": unchanged, "exit_code": result.get("exit_code"),
                "error_code": outcome.error_code}
    except (OSError, HarnessError) as exc:
        return {"passed": False, "program_passed": False, "inputs_unchanged": False,
                "exit_code": None, "error_code": exc.code if isinstance(exc, HarnessError) else "artifact_io"}
    finally:
        await tools.runtime.close()


def metrics(loop):
    """合并本轮所有代理的真实用量；只统计宿主事实，不把模型声称当作验收。"""
    from p_ai.models.usage import summarize_usage
    from p_ai.runtime.types import RunStatus
    loops = list(loop.agents.loops.values()) if loop.agents else [loop]
    observations, owners = {}, {}
    for child in loops:
        if child.state is None:
            continue
        for item in (*child.state.observations, *child.tasks.records.observations):
            observations[item.call_id] = item
            if child is not loop and item.status == "success" and item.tool in {"write_file", "edit_file", "apply_patch"}:
                output = item.output if isinstance(item.output, dict) else {}
                paths = [output["path"]] if output.get("path") else []
                paths.extend(change["path"] for change in child.tasks.records.patches.get(item.call_id, []) if change["status"] == "applied")
                for path in paths:
                    owners.setdefault(path, set()).add(child.agent_link.id)
    return {"model_calls": loop.agent_link.tree.model_calls if loop.agents else loop.state.model_calls,
        "tool_calls": loop.agent_link.tree.tool_calls if loop.agents else loop.tasks.records.call_count,
        "compactions": sum(child.state.context_compactions for child in loops if child.state),
        "replans": sum(max(0, child.state.plan_revision - 1) for child in loops if child.state),
        "completed_agents": sum(child is not loop and child.state is not None and child.state.status == RunStatus.COMPLETED for child in loops),
        "overlapping_files": sum(len(value) > 1 for value in owners.values()),
        "file_tool_editors": len({identifier for group in owners.values() for identifier in group}),
        "tool_error_codes": sorted({item.error_code for item in observations.values() if item.error_code}),
        "usage": summarize_usage(item.usage for child in loops if child.state for item in child.state.messages)}
