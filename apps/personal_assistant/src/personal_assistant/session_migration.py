"""旧应用会话的离线转换；migration 持应用锁调用，原 JSONL 保留，新文件校验成功后才允许绑定。

仅转换已知的旧应用工具契约；保留所有历史块、调用、用量与恢复位置，不运行模型或业务工具。
"""

from dataclasses import asdict
from contextlib import AsyncExitStack
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from p_ai.context.manager import ContextLimits
from p_ai.runtime.continuation import Verification
from p_ai.runtime.loop import AgentLoop
from p_ai.runtime.types import RunLimits, RunStatus
from p_ai.sessions.journal import SessionJournal
from p_ai.sessions.state import SessionStore, contract as execution_contract
from p_ai.tools.executor import ToolOutcome
from p_ai.sessions.upgrade import copy_log
from p_ai.runtime.reference_types import ReferenceContext
from p_ai.runtime.references import advance_input
from p_ai.common.validation import HarnessError, object_schema
from personal_assistant.completion import JobDeliveryCheck
from personal_assistant.contracts import digest


def session_digest(journal: SessionJournal) -> str:
    """对已持锁会话逐块求完整文件摘要，不把大 JSONL 一次加载为字符串。"""
    result, offset = hashlib.sha256(), 0
    while data := os.pread(journal.fd, 1_048_576, offset):
        result.update(data)
        offset += len(data)
    return result.hexdigest()


def unresolved(snapshot) -> bool:
    """未知或仍在运行的效果必须先收敛，迁移不能把它们变成可重放的未开始调用。"""
    pending = snapshot.continuation
    return (bool(pending.unknown_calls) and (not pending.inspected or pending.unknown_external)
            or pending.tool is not None and (pending.tool.stage == "started"
                or pending.tool.outcome is not None and pending.tool.outcome.status == "unknown")
            or any(item["status"] in ("running", "unknown", "interrupted") for item in snapshot.tasks.jobs.values())
            or any(item["parent"] and item["stage"] not in ("result", "cancelled")
                   for item in snapshot.tasks.calls.values()))


def old_tool_digests(loop: AgentLoop, *, checks: bool) -> set[str]:
    """只识别已发布的参考与提醒工具契约，不执行旧工具或接受任意历史目录。"""
    tools = loop.tools.execution_contract()
    legacy_reminder = {"name": "schedule_reminder",
        "description": "登记一条私人提醒：text 为提醒内容，due_at 为含时区的 ISO 8601 时间。只记录请求，工作完成并通过宿主检查后才创建提醒。",
        "parameters": object_schema({"text": {"type": "string", "minLength": 1, "maxLength": 280, "pattern": r"\S"},
                                     "due_at": {"type": "string", "minLength": 20, "maxLength": 64}}, ["text", "due_at"]),
        "access": "local", "inspection": False, "parallel_safe": False}
    named_reminder = {**legacy_reminder,
        "description": "登记应用内提醒：text 为内容，due_at 为含时区的 ISO 8601 时间。必需提醒使用 item_id 绑定 "
            "project.delivery_contract.items 中的提醒 ID，动态时间按当前参考资料确定；普通可选提醒可省略 item_id。"
            "具名提醒在主工作单独调用，同一条目以最新登记为准。检查和工作发布成功后才创建实际提醒。",
        "parameters": object_schema({"text": {"type": "string", "minLength": 1, "maxLength": 280, "pattern": r"\S"},
            "due_at": {"type": "string", "minLength": 20, "maxLength": 64},
            "item_id": {"type": "string", "minLength": 1, "maxLength": 80}}, ["text", "due_at"])}
    digests = set()
    # M0 之前没有必需检查和声明工具；M1 起已包含 read_reference，其他工具必须逐字匹配。
    for reminder in (legacy_reminder, named_reminder):
        previous_tools = [reminder if item["name"] == "schedule_reminder" else item for item in tools]
        for reference in (False, True):
            previous = [item for item in previous_tools if (reference or item["name"] != "read_reference")
                        and (checks or item["name"] != "declare_deliverables")]
            digests.add(hashlib.sha256(json.dumps(previous, ensure_ascii=False, sort_keys=True).encode()).hexdigest())
    return digests


def check_old_contract(journal: SessionJournal, loop: AgentLoop, job: dict) -> dict:
    """仅升级已知声明、参考、提醒及检查契约，其余权限、目录、资源和预算保持原绑定。"""
    old, current = journal.header["contract"], execution_contract(loop)
    metadata = journal.header["metadata"]
    if (metadata.get("entry") != "personal_assistant_job" or metadata.get("job_id") != job["id"]
            or metadata.get("identity") != json.loads(job["profile_json"])["identity"] or set(old) != set(current)):
        raise HarnessError("migration_session_contract", "源会话不属于这项工作或缺少完整契约")
    previous_contract = job.get("previous_delivery_contract")
    expected_checks = ([] if not old["checks"] else [{"name": "job_delivery", "description":
        "验证冻结交付契约的文件、文本与提醒；契约摘要=" + digest(previous_contract)}])
    if old["tools_digest"] not in old_tool_digests(loop, checks=bool(old["checks"])) or old["checks"] != expected_checks:
        raise HarnessError("migration_session_contract", "源会话不是已知的旧应用工具与检查契约")
    for name, value in current.items():
        if name in ("tools_digest", "checks"):
            continue
        if name == "limits":
            RunLimits(**old[name])
            for key, limit in value.items():
                if key in ("max_model_calls", "total_timeout"):
                    if limit < old[name][key]:
                        raise HarnessError("migration_budget", "迁移不得缩小或清空已保存的运行预算")
                elif limit != old[name][key]:
                    raise HarnessError("migration_session_contract", "旧会话执行配置与冻结参数不一致")
        elif value != old[name]:
            raise HarnessError("migration_session_contract", "迁移不允许改变工作区、权限或资源配置")
    return current


def clear_old_decisions(loop: AgentLoop) -> None:
    """使旧候选核验重新检查，未开始的工具明确记为未执行；已成功结果仍按原位置消费。"""
    state, pending = loop.state, loop.continuation
    if state.status == RunStatus.COMPLETED:
        # 从真实保存的最后候选取回原声明，重新验收时不要求模型重做已成功工具。
        candidates = []
        for exchange in state.messages:
            if exchange.phase == "deciding" and exchange.response:
                try:
                    value = json.loads(exchange.response)
                except ValueError:
                    continue
                if isinstance(value, dict) and value.get("action") == "propose_finish" and value.get("answer") == state.final_answer:
                    candidates.append(value)
        if not candidates:
            raise HarnessError("migration_candidate_missing", "无法定位已完成旧会话的真实候选声明")
        pending.verification = Verification(candidates[-1])
        state.status, state.final_answer = RunStatus.CANCELLED, None
    elif pending.verification is not None:
        pending.verification.results.clear()
        pending.verification.verdict = None
    if pending.tool is not None and pending.tool.stage not in ("started", "result"):
        pending.tool.stage = "result"
        pending.tool.outcome = ToolOutcome("error", error_code="delivery_contract_migrated",
                                          message="交付契约已迁移，旧操作未执行，请按新要求重新决策")
        pending.tool.approved_request, pending.tool.explicit_approval = None, False
    pending.decision, pending.request = None, None
    state.feedback = "宿主已迁移交付契约；历史调用与预算保留，旧核验无效，请按 project.delivery_contract 验收。"
    state.phase = "verifying" if pending.verification else "executing" if pending.tool else "deciding" if state.plan else "planning"
    if state.status != RunStatus.WAITING_INPUT:
        state.stop_code, state.stop_reason = "delivery_contract_migrated", "离线迁移完成，等待原任务继续"


async def convert_session(runner, job: dict, source_path: Path) -> dict:
    """离线装配原工作扩展范围；目录及技能读取沿用旧绑定，不启动邮箱或通用 MCP 服务。"""
    profile = json.loads(job["profile_json"])
    async with AsyncExitStack() as stack:
        async def build_tools():
            """转换与独立磁盘复查各用一个执行器，不能共享未结束任务的资源租约。"""
            tools = runner.tools(job, runner.paths(job["id"])[0], profile)
            if "extensions" in profile:
                runtime = runner.profile.extensions.runtime(tools, profile["extensions"],
                    cpu_seconds=int(profile["limits"]["total_timeout"]), prompt=json.loads(job["task_json"])["prompt"])
                await stack.enter_async_context(runtime)
                tools = runtime.tools
            return tools
        return await _convert_session(runner, job, source_path, await build_tools(), await build_tools())


async def _convert_session(runner, job: dict, source_path: Path, tools, checked_tools) -> dict:
    """复制完整历史并追加新契约检查点，源文件不改名、不截尾、不覆盖；失败目标不进入业务绑定。"""
    profile = json.loads(job["profile_json"])
    workspace = runner.paths(job["id"])[0]
    delivery = JobDeliveryCheck(job, workspace, runner.db, runner.clock)
    with SessionJournal(source_path, create=False, readonly=True) as source:
        store = SessionStore(source)
        snapshot = store.read_snapshot()
        if unresolved(snapshot) and job.get("previous_delivery_contract") is None:
            raise HarnessError("migration_unknown_effect", "旧工作存在未收敛效果，保留原会话并阻塞迁移")
        source_hash = session_digest(source)
        loop = AgentLoop(None, tools, limits=snapshot.limits,
                         context_limits=ContextLimits(**profile["context"]), checks=(delivery.check,))
        current = check_old_contract(source, loop, job)
        target_name = f"{job['id']}.delivery-{uuid4().hex}.jsonl"
        target_path = source_path.parent / target_name
        with SessionJournal(target_path, create=True) as target:
            metadata = {
                **source.header["metadata"], "delivery_migration": {"source_file": source_path.name,
                    "source_sha256": source_hash, "contract_hash": digest(delivery.contract)}}
            copy_log(source, target, contract=current, metadata=metadata)
            loop.session = SessionStore(target)
            loop.restore()
            clear_old_decisions(loop)
            packet = ReferenceContext.from_dict(job["migration_reference"])
            loop.state.reference_context, loop.state.pending_reference = packet, None
            loop.context.reference_context = packet
            advance_input(loop)
            loop.context.prefix = loop.policy.initial_messages(asdict(loop.state.task), loop.tools.catalog(),
                [{"name": item.name, "description": item.description} for item in loop.checks], await loop.tools.bootstrap())
            loop.context.record_task_event({"type": "reference_migrated", "revision": packet.revision,
                "notice": "原 project.reference 已转换为当前 reference_context，任务要求、预算及执行事实保留。"})
            loop.context.ensure_fits(loop.context.prefix)
            loop._checkpoint("delivery.migrated")
            target_hash = session_digest(target)
            if session_digest(source) != source_hash:
                raise HarnessError("migration_source_changed", "源会话在迁移期间发生变化，未绑定目标")
        # 用独立读取器再验证磁盘上的目标，确保业务库不可能绑定半个内存快照。
        with SessionJournal(target_path, create=False, readonly=True) as target:
            checked = AgentLoop(None, checked_tools, limits=snapshot.limits,
                                context_limits=ContextLimits(**profile["context"]), checks=(delivery.check,),
                                session=SessionStore(target))
            state = checked.restore()
            if (state.model_calls != snapshot.state.model_calls or state.usage != snapshot.state.usage
                    or state.active_seconds != snapshot.state.active_seconds or checked.limits != snapshot.limits
                    or session_digest(target) != target_hash):
                raise HarnessError("migration_invariant", "迁移前后的用量、调用或预算不一致")
    return {"source_file": source_path.name, "source_sha256": source_hash,
            "target_file": target_name, "target_sha256": target_hash}
