"""后台工作交付契约、文件声明和两次验收；由 mandates 冻结、integration 注册、jobs 发布。

候选验收与已发布报告分开持久化，模型只能提交有界路径绑定，不能生成可信摘要或放宽契约。
"""

import asyncio
import json
import logging
from pathlib import Path
import time
from datetime import timedelta

from p_ai.common.validation import HarnessError, json_snapshot, object_schema
from p_ai.runtime.types import CheckResult, CompletionCheck
from p_ai.tools.executor import Tool, ToolError
from personal_assistant.completion_files import artifact_list, delivery_limits, validate_content
from personal_assistant.contracts import (
    ID_FIELD, check_deliverables, delivery_path, digest, encode, parse_time, timestamp,
)
from personal_assistant.references import validate_reference
from personal_assistant.reminder_times import publication_reminders, validate_timing, resolve_reminder

LOGGER = logging.getLogger(__name__)
AUTHORITY_FIELDS = ("id", "kind", "request", "trigger", "work", "allow_reminders", "source_event_id")
CHECK_NAME = "job_delivery"


def freeze_contract(connection, items: list, mandate: dict, sources: list[str]) -> dict:
    """在排队事务中校验用户证据并冻结来源哈希；持续委托的原有条目不能被本次匹配降级。"""
    evidence, source_hashes = {}, {}
    for source_id in sources:
        event = connection.execute("SELECT * FROM events WHERE id=?", (source_id,)).fetchone()
        if event is None or event["state"] == "excluded":
            raise HarnessError("invalid_deliverables", "交付来源不存在或已撤回")
        source_hashes[source_id] = event["body_hash"]
        if event["kind"] == "message" and event["source"] == "local" and event["account"] == "owner":
            evidence[source_id] = json.loads(event["body"])["text"]
    checked = check_deliverables(items, evidence, allow_reminders=bool(mandate["allow_reminders"]),
                                 dynamic_reminders=mandate["kind"] == "ongoing")
    requirements = {item["source_event_id"] for item in checked} | {mandate["source_event_id"]}
    return {"version": 2, "items": checked, "sources": {key: source_hashes[key] for key in requirements},
            "authority_hash": digest({key: mandate[key] for key in AUTHORITY_FIELDS})}


def scope_version(connection, job: dict, contract: dict, now: str, reference_revision: int) -> int:
    """核对来源与记忆当前版本；暂停可恢复，但不能使用已更正、到期或遗忘的参考内容发布。"""
    mandate = connection.execute("SELECT * FROM mandates WHERE id=?", (job["mandate_id"],)).fetchone()
    if (mandate is None or mandate["status"] != "active"
            or digest({key: mandate[key] for key in AUTHORITY_FIELDS}) != contract["authority_hash"]):
        raise HarnessError("reference_changed", "委托范围或参考资料已变化，旧交付不能发布")
    for source_id, expected in contract["sources"].items():
        source = connection.execute("SELECT state,body_hash FROM events WHERE id=?", (source_id,)).fetchone()
        if source is None or source["state"] == "excluded" or source["body_hash"] != expected:
            raise HarnessError("reference_changed", "交付引用的来源已变化或撤回")
    validate_reference(connection, job, reference_revision, now)
    return mandate["version"]


def declaration_tool(contract: dict, limits: dict, runtime) -> Tool:
    """声明只绑定契约中的文件条目；真实文件是否存在、格式和摘要交由必需检查裁决。"""
    async def declare(arguments):
        """拒绝不存在的条目、重复绑定和用户已固定路径的替换，不直接修改文件或业务库。"""
        # 声明按主循环的持久观测排序；后台脚本的完成时序不能覆盖主循环较新的文件绑定。
        pending = runtime.loop.continuation.tool if runtime is not None and runtime.loop is not None else None
        if runtime is not None and (pending is None or pending.name != "declare_deliverables"
                                    or runtime.current[0] != pending.call_id):
            raise ToolError("delivery_declaration_scope", "请在主工作中单独调用 declare_deliverables，不经脚本或并行子调用")
        try:
            json_snapshot(arguments, limits["declaration_bytes"])
            items = {item["id"]: item for item in contract["items"]}
            seen = set()
            for binding in arguments["bindings"]:
                item = items.get(binding["id"])
                if (item is None or item["kind"] != "file" or binding["id"] in seen
                        or item["path"] is not None and item["path"] != binding["path"]):
                    raise HarnessError("invalid_delivery_binding", "只能绑定唯一的文件条目，不能改写用户指定路径")
                delivery_path(binding["path"])
                seen.add(binding["id"])
        except HarnessError as exc:
            raise ToolError(exc.code, str(exc)) from None
        return {"bindings": arguments["bindings"]}
    schema = object_schema({"bindings": {"type": "array", "minItems": 1, "maxItems": 16,
        "items": object_schema({"id": ID_FIELD, "path": {"type": "string", "minLength": 1, "maxLength": 240}}, ["id", "path"])}},
        ["bindings"])
    return Tool("declare_deliverables", "将 project.delivery_contract.items 中的文件条目 id 绑定到实际相对路径；"
                "在主工作中单独调用，不经脚本或并行调用。文件须先写入。用户固定的 path 不可更改。"
                "此工具不写文件，也不代表验收通过。", schema, declare)


def observations(snapshot: dict) -> list[dict]:
    """兼顾串行与工具运行时的真实观测，按调用身份去重，避免提醒被重复解释。"""
    return list({item["call_id"]: item for item in [*snapshot["observations"], *snapshot.get("child_observations", [])]}.values())


def inspect_delivery(workspace: Path, contract: dict, limits: dict, snapshot: dict, candidate: dict, now) -> dict:
    """只从真实观测取声明和提醒，逐项验收，失败信息仅含条目 ID 与固定错误码。"""
    bindings, reminders, named = {}, [], {}
    for observation in observations(snapshot):
        if observation["status"] != "success":
            continue
        if observation["tool"] == "declare_deliverables":
            bindings.update({item["id"]: item["path"] for item in observation["output"]["bindings"]})
        elif observation["tool"] == "schedule_reminder":
            output = observation["output"]
            if output.get("item_id"):
                if (output.get("reference_revision") == snapshot["reference_revision"]
                        and output.get("input_version") == snapshot["input_version"]):
                    named[output["item_id"]] = {key: output[key] for key in (
                        "text", "due_at", "timing", "basis_at", "allow_elapsed") if key in output}
            else:
                value = {key: output[key] for key in ("text", "due_at", "timing", "basis_at", "allow_elapsed") if key in output}
                if value not in reminders:
                    reminders.append(value)
    # 先按条目选择最新登记，再校验时间；已被替换的旧提醒不能导致双提示或过期失败。
    reminders = list({encode(value): value for value in [*reminders, *named.values()]}.values())
    for value in reminders:
        if "timing" in value:
            value["timing"] = validate_timing(value["timing"])
        if "due_at" in value:
            due = parse_time(value["due_at"])
            if due > now + timedelta(days=366) or due <= now and not value.get("allow_elapsed"):
                raise HarnessError("invalid_reminder_time", "提醒时刻已过期或超出一年")
            value["due_at"] = timestamp(due)
    if len(reminders) > 16:
        raise HarnessError("delivery_too_many_reminders", "工作提醒数超过验收额度")
    contents = {}
    artifacts = artifact_list(workspace, limits, contents)
    files = {item["path"]: item for item in artifacts}
    results = []
    for item in contract["items"]:
        result = {"id": item["id"], "kind": item["kind"], "required": item["required"], "passed": True, "code": "ok"}
        try:
            if item["kind"] == "file":
                path = item["path"] or bindings.get(item["id"])
                if path is None:
                    raise HarnessError("delivery_undeclared", "先用 declare_deliverables 绑定文件条目")
                delivery_path(path)
                if path not in files:
                    raise HarnessError("delivery_missing", "契约文件不存在、不可读或不是独立普通文件")
                validate_content(contents[path], item["format"], item["contains"])
                result.update({key: files[path][key] for key in ("path", "bytes", "sha256")})
            elif item["kind"] == "text":
                validate_content(candidate["answer"].encode("utf-8"), item["format"], item["contains"])
            elif item["reminder"] is None and item["id"] not in named:
                raise HarnessError("delivery_reminder_missing", "尚未登记当前参考修订下的具名提醒")
            elif item["reminder"] is not None and not any(all(value.get(key) == data for key, data in item["reminder"].items()) for value in reminders):
                raise HarnessError("delivery_reminder_missing", "尚未登记契约要求的提醒内容与时刻")
        except HarnessError as exc:
            result.update(passed=False, code=exc.code)
        results.append(result)
    return {"version": 1, "contract_hash": digest(contract), "answer_hash": digest(candidate["answer"]),
            "passed": all(item["passed"] or not item["required"] for item in results), "items": results,
            "artifacts": artifacts, "reminders": reminders, "checked_at": timestamp(now)}


class JobDeliveryCheck:
    """注册到现有 AgentLoop 的必需检查；候选报告先持久化，硬退出后仍能在发布前补验。"""

    def __init__(self, job: dict, workspace: Path, database, clock):
        """输入均由应用宿主冻结；契约摘要进入会话检查目录，不能恢复成另一份要求。"""
        self.job, self.workspace, self.db, self.clock = job, workspace, database, clock
        self.contract = json.loads(job["delivery_contract_json"])
        profile = json.loads(job["profile_json"])
        self.limits = profile["delivery_limits"]
        if self.contract["version"] != 2 or self.limits != delivery_limits(profile["resources"]):
            raise HarnessError("job_contract", "不支持的交付契约版本")
        self.check = CompletionCheck(CHECK_NAME, "验证冻结交付契约的文件、文本与提醒；契约摘要=" + digest(self.contract), self.evaluate)

    async def evaluate(self, snapshot: dict, candidate: dict) -> CheckResult:
        """失败回到原 Loop 预算内决策；持久化失败向上传播，不能拿内存报告继续发布。"""
        started, now = time.monotonic(), self.clock()
        try:
            report = await asyncio.to_thread(inspect_delivery, self.workspace, self.contract, self.limits, snapshot, candidate, now)
            report.update(reference_revision=snapshot["reference_revision"], input_version=snapshot["input_version"])
            def save(connection):
                """候选报告与来源版本核对处于同一业务事务，不能覆盖已撤回工作的隐私清理。"""
                current = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (self.job["id"],)).fetchone())
                version = scope_version(connection, current, self.contract, timestamp(self.clock()), report["reference_revision"])
                if current["state"] != "running" or current["delivery_contract_json"] != self.job["delivery_contract_json"]:
                    raise HarnessError("reference_changed", "工作已停止或交付契约已变化")
                report["mandate_version"] = version
                connection.execute("UPDATE jobs SET delivery_check_json=?,delivery_state='checked' WHERE id=?",
                                   (encode(report), self.job["id"]))
            await self.db.call(save, write=True)
            failures = [f"{item['id']}: {item['code']}" for item in report["items"] if item["required"] and not item["passed"]]
            result = CheckResult(report["passed"], "交付程序检查通过；仍需核对内容语义" if report["passed"] else "；".join(failures))
        except (HarnessError, OSError) as exc:
            code = exc.code if isinstance(exc, HarnessError) else "delivery_io_error"
            result = CheckResult(False, f"交付检查未通过：{code}")
        LOGGER.info("job.check job=%s check=%s passed=%s duration_ms=%d", self.job["id"], CHECK_NAME,
                    result.passed, (time.monotonic() - started) * 1000)
        return result


def publication_report(connection, job: dict, facts: dict, workspace: Path, now: str, *, clock) -> dict:
    """发布事务内重读实际文件与来源；Loop 已结束时复核失败只终止业务工作，不再分配预算。"""
    contract = json.loads(job["delivery_contract_json"])
    report = json.loads(job["delivery_check_json"] or "null")
    if (report is None or not report["passed"] or report["contract_hash"] != digest(contract)
            or report["answer_hash"] != digest(facts["answer"]) or report["input_version"] != facts["input_version"]):
        raise HarnessError("delivery_changed_before_publish", "缺少与本次交付一致的必需检查报告")
    try:
        version = scope_version(connection, job, contract, now, report["reference_revision"])
        if report["reference_revision"] != facts["reference_revision"]:
            raise HarnessError("reference_changed", "报告与执行采用的资料版本不同")
        if version != report["mandate_version"]:
            raise HarnessError("reference_changed", "核验后委托版本发生变化")
    except HarnessError:
        raise HarnessError("reference_changed_before_publish", "核验后委托或来源发生变化") from None
    try:
        artifacts = artifact_list(workspace, json.loads(job["profile_json"])["delivery_limits"])
        if artifacts != report["artifacts"]:
            raise HarnessError("delivery_changed", "核验后产物发生变化")
        checked_at = clock()
        resolved = []
        for reminder in report["reminders"]:
            sent = reminder.get("basis_at") if reminder.get("timing", {}).get("basis") == "mail_sent" else None
            elapsed_allowed = reminder.get("allow_elapsed", False)
            value = resolve_reminder(reminder, checked_at, sent_at=sent, allow_elapsed=elapsed_allowed)
            resolved.append({**value, "allow_elapsed": elapsed_allowed})
        if report["reminders"] and not connection.execute(
                "SELECT allow_reminders FROM mandates WHERE id=?", (job["mandate_id"],)).fetchone()[0]:
            raise HarnessError("invalid_reminder", "委托不允许提醒")
        scope_version(connection, job, contract, timestamp(clock()), report["reference_revision"])
        published_at = timestamp(clock())
        resolved = publication_reminders(resolved, parse_time(published_at))
    except (HarnessError, OSError):
        raise HarnessError("delivery_changed_before_publish", "核验后产物或提醒条件发生变化") from None
    return {**report, "reminders": resolved, "published_at": published_at}
