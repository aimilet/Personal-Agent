"""旧应用库与工作交付契约的显式升级；CLI 默认只检查，--apply 才备份、升级和绑定新会话。

数据库由 Database 独占，JSONL 转换交给 session_migration；缺少可靠交付依据的工作保持阻塞。
"""

from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from p_ai.app.storage import directory, open_file, publish_json
from p_ai.app.config import load_config
from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.context.manager import ContextLimits
from p_ai.runtime.task_types import ToolRuntimeLimits
from p_ai.runtime.types import RunLimits
from p_ai.sessions.journal import SessionJournal
from p_ai.sessions.state import SessionStore
from personal_assistant.completion import freeze_contract
from personal_assistant.completion_files import delivery_limits
from personal_assistant.config import utc_now
from personal_assistant.contracts import check_deliverables, encode, identifier, timestamp
from personal_assistant.integration import ExecutionProfile, JobRunner
from personal_assistant.job_extensions import from_config as extensions_from_config
from personal_assistant.connectors.service import MailConnections
from personal_assistant.session_migration import convert_session, session_digest, unresolved
from personal_assistant.store.database import Database, SCHEMA_VERSION, rows, script
from personal_assistant.references import packet_from_snapshot, save_reference, validate_reference

LOGGER = logging.getLogger(__name__)


def inventory(connection) -> dict:
    """导出有界状态清单；终态保持历史事实，只有未完成工作进入待迁移清单。"""
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    jobs, mandates = [], []
    if version >= 2:
        session_column = "j.session_file" if version >= 3 else "NULL AS session_file"
        jobs = rows(connection, f"""SELECT {session_column},j.id,j.state,j.model_calls,j.reserved_calls,j.mandate_id,j.trigger_event_id,
            j.profile_json,j.task_json,m.source_event_id FROM jobs j JOIN mandates m ON m.id=j.mandate_id
            WHERE j.state IN ('queued','running','waiting_input','waiting_approval','waiting_effect','paused') ORDER BY j.created_at LIMIT 100""")
        for job in jobs:
            profile = json.loads(job.pop("profile_json") or "null")
            job["identity"] = profile["identity"] if profile else None
            job["request"] = json.loads(job.pop("task_json"))["prompt"]
        mandates = rows(connection, """SELECT id,kind,status,source_event_id FROM mandates
            WHERE status IN ('active','paused') ORDER BY created_at LIMIT 100""")
    report = {"schema_version": version, "target_version": SCHEMA_VERSION, "jobs": jobs, "mandates": mandates,
            "counts": {"unfinished_jobs": connection.execute("SELECT count(*) FROM jobs WHERE state IN "
                "('queued','running','waiting_input','waiting_approval','waiting_effect','paused')").fetchone()[0] if version >= 2 else 0},
            "inspection_only": True}
    if version == 6:
        report["google_retirement"] = {
            "accounts": connection.execute("SELECT count(*) FROM source_accounts").fetchone()[0],
            "unfinished_external_jobs": connection.execute("""SELECT count(*) FROM jobs WHERE state IN
                ('queued','running','waiting_input','waiting_approval','waiting_effect','paused') AND mandate_id IN
                (SELECT mandate_id FROM source_grants)""").fetchone()[0],
            "unknown_actions": connection.execute("SELECT count(*) FROM external_actions WHERE state IN ('started','unknown')").fetchone()[0]}
    # 给会话摘要预留空间；按整条工作省略，不截断作为迁移依据的原始要求。
    while len(encode(report).encode("utf-8")) > 196_608 and report["jobs"]:
        report["jobs"].pop()
    report["counts"]["omitted_jobs"] = report["counts"]["unfinished_jobs"] - len(report["jobs"])
    return report


def backup(connection, root: Path, report: dict) -> Path:
    """持宿主锁使用 SQLite backup API，校验副本并同步磁盘；源会话原样保留且另记摘要清单。"""
    path = root / "state" / "migrations" / uuid4().hex
    with directory(path, create=True, private=True) as parent:
        with open_file(parent, "before.sqlite3", os.O_WRONLY | os.O_CREAT | os.O_EXCL):
            pass
        target = sqlite3.connect(path / "before.sqlite3", autocommit=True)
        try:
            connection.backup(target)
            if target.execute("PRAGMA quick_check").fetchone()[0] != "ok" or target.execute("PRAGMA foreign_key_check").fetchone():
                raise HarnessError("migration_backup_invalid", "迁移备份未通过完整性检查，未升级数据库")
        finally:
            target.close()
        with open_file(parent, "before.sqlite3", os.O_RDONLY) as fd:
            os.fsync(fd)
        publish_json(path / "inventory.json", report)
        os.fsync(parent)
    return path


def check_plan(connection, plan: dict) -> None:
    """迁移计划只含明确的对象 ID 和交付条目；拒绝拼写错误、越界数量或不存在的目标。"""
    json_snapshot(plan, 262_144)
    if set(plan) != {"jobs", "mandates"} or any(type(plan[name]) is not dict or len(plan[name]) > 100 for name in plan):
        raise HarnessError("invalid_migration_plan", "迁移计划必须含 jobs 和 mandates 两个有界对象")
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    for group, items in plan.items():
        for key in items:
            identifier(key)
            if version < 2 or connection.execute(f"SELECT 1 FROM {group} WHERE id=?", (key,)).fetchone() is None:
                raise HarnessError("invalid_migration_plan", "迁移计划引用了不存在的工作或委托")


async def inspect_sessions(root: Path, report: dict) -> None:
    """只读核对旧会话身份、实际调用和 unknown，检查损坏不改写原文件。"""
    for job in report["jobs"]:
        name = job.pop("session_file") or f"{job['id']}.jsonl"
        if Path(name).name != name or not name.startswith(job["id"] + ".") or not name.endswith(".jsonl"):
            raise HarnessError("migration_session_contract", "工作会话绑定路径无效")
        path = root / "sessions" / name
        if not os.path.lexists(path):
            job["session"] = None
            continue
        try:
            with SessionJournal(path, create=False, readonly=True) as journal:
                saved = SessionStore(journal).read_snapshot() if journal.latest else None
                job["session"] = {"file": path.name, "sha256": session_digest(journal),
                    "version": journal.header["version"] if journal.header else None,
                    "model_calls": saved.state.model_calls if saved else 0,
                    "active_seconds": saved.state.active_seconds if saved else 0,
                    "unknown_effect": unresolved(saved) if saved else False}
        except HarnessError as exc:
            job["session"] = {"file": path.name, "error_code": exc.code}


def prepare_job(connection, job_id: str, items: list | None, now: str) -> dict:
    """只准备经过证据校验的目标记录；尚未验证新 JSONL 时不更新任何执行绑定。"""
    job = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
    if connection.execute("SELECT 1 FROM retired_google_mandates WHERE mandate_id=?", (job["mandate_id"],)).fetchone():
        raise HarnessError("google_connector_retired", "旧 Google 工作仅保留历史，不迁移为 QQ 或本地提醒工作")
    if job["delivery_state"] != "blocked" or job["state"] not in ("queued", "running", "waiting_input", "paused"):
        raise HarnessError("migration_job_state", "只允许迁移被旧交付契约阻塞的未完成工作")
    mandate = dict(connection.execute("SELECT * FROM mandates WHERE id=?", (job["mandate_id"],)).fetchone())
    previous = json.loads(job["delivery_contract_json"]) if job["delivery_contract_json"] else None
    if items is None:
        if previous is None:
            raise HarnessError("delivery_contract_required", "旧工作没有确定的交付要求，须提供经过确认的迁移计划")
        items = previous["items"]
    elif previous is not None and encode(items) != encode(previous["items"]):
        raise HarnessError("migration_contract_changed", "迁移不能改写已冻结的交付要求")
    job["previous_delivery_contract"] = previous
    job["previous_contract_json"] = job["delivery_contract_json"]
    sources = [item["event_id"] for item in rows(connection, "SELECT event_id FROM job_sources WHERE job_id=?", (job_id,))]
    job["delivery_contract_json"] = encode(freeze_contract(connection, items, mandate, sources))
    packet, _ = packet_from_snapshot(connection, job, json.loads(job["reference_json"]), job["reference_revision"] + 1, now)
    job["migration_reference"] = packet.to_dict()
    if job["profile_json"]:
        profile = json.loads(job["profile_json"])
        profile["delivery_limits"] = delivery_limits(profile["resources"])
        job["profile_json"] = encode(profile)
    return job


async def migrate_job(database, root: Path, settings, job_id: str, items: list | None, clock) -> dict:
    """会话先写新文件再校验，最后短事务绑定；中断遗留文件不会被正常运行器自动选中。"""
    now = timestamp(clock())
    job = await database.call(lambda connection: prepare_job(connection, job_id, items, now))
    source_name = job["session_file"] or f"{job_id}.jsonl"
    if Path(source_name).name != source_name or not source_name.startswith(job_id + ".") or not source_name.endswith(".jsonl"):
        raise HarnessError("migration_session_contract", "工作会话绑定路径无效")
    path = root / "sessions" / source_name
    mapping = {"source_file": None, "source_sha256": None, "target_file": None, "target_sha256": None}
    if os.path.lexists(path):
        with SessionJournal(path, create=False, readonly=True) as journal:
            empty = journal.header is None
        if not empty:
            if not job["profile_json"]:
                raise HarnessError("migration_profile_missing", "已有会话缺少原执行配置，不能猜测参数")
            config = json.loads(job["profile_json"])
            profile = ExecutionProfile(None, config["identity"], RunLimits(**config["limits"]),
                ContextLimits(**config["context"]), config["resources"], ToolRuntimeLimits(**config["tool_runtime"]),
                tuple(config["protected"]))
            if "extensions" in config:
                # 原配置位置和工作区来自已冻结快照；定义漂移由 JobExtensions.runtime 拒绝。
                saved = config["extensions"]
                original = load_config(Path(saved["config"]), workspace=Path(saved["workspace"]))
                profile = replace(profile, secrets=original.secrets,
                                  extensions=extensions_from_config(original, workspace=Path(saved["workspace"])))
            runner = JobRunner(root, database, settings, profile, clock)
            runner.mail = MailConnections(root, database, clock)
            job["_mail"] = await runner.mail.context(job)
            mapping = await convert_session(runner, job, path)
    elif job["model_calls"]:
        raise HarnessError("migration_session_missing", "有已消耗调用的工作缺少源会话，不能重新开始")

    def commit(connection):
        """正常宿主只认这次事务绑定的文件；不会扫描或自动采用迁移中断留下的候选。"""
        current = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        if (current["delivery_state"] != "blocked" or current["delivery_contract_json"] != job["previous_contract_json"]
                or current["reference_revision"] != job["reference_revision"] or current["reference_json"] != job["reference_json"]):
            raise HarnessError("migration_source_changed", "工作在迁移过程中发生变化，未绑定目标")
        sources = [item["event_id"] for item in rows(connection, "SELECT event_id FROM job_sources WHERE job_id=?", (job_id,))]
        packet = save_reference(connection, current, json.loads(job["reference_json"]), sources, now, "migration")
        if packet.to_dict() != job["migration_reference"]:
            raise HarnessError("migration_source_changed", "目标会话与数据库参考快照不一致，未绑定目标")
        current.update(reference_revision=packet.revision, reference_dirty=0)
        dirty = 0
        try:
            validate_reference(connection, current, packet.revision, now)
        except HarnessError:
            dirty = 1
        connection.execute("""UPDATE jobs SET delivery_contract_json=?,profile_json=?,session_file=?,reference_dirty=?,
            delivery_state='pending',delivery_check_json=NULL,delivery_report_json=NULL,stop_code=NULL,
            state=CASE WHEN state='running' THEN 'queued' ELSE state END,updated_at=? WHERE id=?""",
            (job["delivery_contract_json"], job["profile_json"], mapping["target_file"], dirty, timestamp(clock()), job_id))
        if dirty:
            connection.execute("INSERT OR REPLACE INTO reference_updates VALUES (?,?,'migration','source_changed')", (job_id, now))
        connection.execute("""INSERT OR REPLACE INTO job_migrations
            (job_id,source_file,source_sha256,target_file,target_sha256,error_code,migrated_at) VALUES (?,?,?,?,?,NULL,?)""",
            (job_id, *mapping.values(), timestamp(clock())))
    await database.call(commit, write=True)
    return {"id": job_id, "migrated": True, **mapping}


async def migrate(root: Path, settings, *, plan: dict | None = None, apply: bool = False, clock=utc_now) -> dict:
    """默认只检查；显式应用先做私有备份，再按已提供计划迁移，不自动推断旧工作的交付语义。"""
    database = await Database(root, maintenance=True).open()
    try:
        report = await database.call(inventory)
        await inspect_sessions(root, report)
        if not apply:
            return report
        plan = {"jobs": {}, "mandates": {}} if plan is None else plan
        await database.call(lambda connection: check_plan(connection, plan))
        backup_path = await database.call(lambda connection: backup(connection, root, report))

        def upgrade(connection):
            """每个 SQL 脚本自己提交版本，进程中断后只继续尚未完成的升级。"""
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            for number in range(version + 1, SCHEMA_VERSION + 1):
                connection.executescript(script(f"schema_v{number}.sql"))
        await database.call(upgrade)
        if await database.call(lambda c: c.execute("PRAGMA foreign_key_check").fetchone()):
            raise HarnessError("migration_database_invalid", "迁移后的来源或工作外键不完整")
        for mandate_id, items in plan["mandates"].items():
            def commit(connection):
                """持续委托模板也须引用原始要求，避免下一次匹配绕过交付契约。"""
                mandate = dict(connection.execute("SELECT * FROM mandates WHERE id=?", (mandate_id,)).fetchone())
                if mandate["deliverables_json"] is not None or mandate["status"] not in ("active", "paused"):
                    raise HarnessError("migration_mandate_state", "仅允许为未迁移的有效委托补齐交付要求")
                event = connection.execute("SELECT body,state FROM events WHERE id=?", (mandate["source_event_id"],)).fetchone()
                if event["state"] == "excluded":
                    raise HarnessError("invalid_deliverables", "委托来源已撤回")
                checked = check_deliverables(items, {mandate["source_event_id"]: json.loads(event["body"])["text"]},
                    allow_reminders=bool(mandate["allow_reminders"]), required=bool(mandate["work"]))
                connection.execute("UPDATE mandates SET deliverables_json=? WHERE id=?", (encode(checked), mandate_id))
            await database.call(commit, write=True)
        results = []
        automatic = await database.call(lambda c: rows(c, """SELECT id FROM jobs WHERE delivery_state='blocked'
            AND delivery_contract_json IS NOT NULL AND state IN ('queued','running','waiting_input','paused')
            AND mandate_id NOT IN (SELECT mandate_id FROM retired_google_mandates) LIMIT 100"""))
        selected = {**{item["id"]: None for item in automatic}, **plan["jobs"]}
        for job_id, items in selected.items():
            try:
                results.append(await migrate_job(database, root, settings, job_id, items, clock))
            except (HarnessError, OSError, ValueError, TypeError, KeyError) as exc:
                code = exc.code if isinstance(exc, HarnessError) else "migration_invalid_state"
                LOGGER.warning("job.migration_blocked job=%s code=%s", job_id, code)
                await database.call(lambda connection: connection.execute(
                    "UPDATE jobs SET stop_code=? WHERE id=? AND delivery_state='blocked'", (code, job_id)), write=True)
                results.append({"id": job_id, "migrated": False, "error_code": code})
        return {"schema_version": SCHEMA_VERSION, "inspection_only": False, "backup": str(backup_path), "jobs": results,
                "blocked_jobs": await database.call(lambda c: c.execute("SELECT count(*) FROM jobs WHERE delivery_state='blocked'").fetchone()[0])}
    finally:
        await database.close()
