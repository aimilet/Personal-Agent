"""后台工作调度：一个执行槽、持久排队与每日预算、结果发布、用户答复、状态核对与撤回清理。

与其他模块的关系：proactivity.mandates 负责排入工作；integration.JobRunner 负责实际执行和恢复；
本模块把执行事实放进应用事务，发布结果、提醒与通知，并且不把工作结果当成用户偏好证据。
"""

import asyncio
import json
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import digest, encode, identifier, new_id, parse_time, timestamp
from personal_assistant.completion import publication_report
from personal_assistant.delivery import add_notice
from personal_assistant.proactivity.analysis import next_day
from personal_assistant.proactivity.mandates import add_reminders, settle
from personal_assistant.store.database import advance_revision, rows
from personal_assistant.references import refresh_reference

LOGGER = logging.getLogger(__name__)
TERMINAL = ("completed", "failed", "cancelled", "withdrawn")


def excerpt(text: str | None, limit: int = 300) -> str:
    """通知只放有界节选，完整结果通过 /job 查看。"""
    value = (text or "").strip()
    return value if len(value) <= limit else value[:limit] + "…"


def current_question_token(job) -> str:
    """同步提问与异步问题共用稳定身份；已持久的答复次数区分重复出现的相同问题。"""
    return digest([job["id"], job["question_id"], job["question_answers"]])


class Jobs:
    """工作状态全部在 SQLite；内存只保存当前执行槽，不承担可靠排队。"""

    def __init__(self, database, settings, clock, runner=None, graph=None, *, root=None):
        """没有执行器时仍可清理已遗忘的本地文件，但不启动任何模型工作。"""
        self.db, self.settings, self.clock, self.runner = database, settings, clock, runner
        self.graph = graph
        self.root = root if root is not None else runner.root if runner is not None else None
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        """只有注入 p-ai 执行参数的入口才运行工作。"""
        return self.runner is not None

    async def recover(self):
        """上次进程留下的运行中工作重新排队；同一会话文件决定从哪里继续，不分配新身份。"""
        now = timestamp(self.clock())
        await self.db.call(lambda connection: connection.execute(
            "UPDATE jobs SET state='queued',updated_at=? WHERE state='running'", (now,)), write=True)
        await self.db.call(lambda c: c.execute("""UPDATE jobs SET state='queued',updated_at=? WHERE state='waiting_effect'
            AND EXISTS (SELECT 1 FROM source_grants g JOIN source_accounts a ON a.id=g.account_id
                        WHERE g.mandate_id=jobs.mandate_id AND a.provider='qq' AND a.status='active')""", (now,)), write=True)

    async def step(self) -> bool:
        """先清理已撤回工作的文件，再运行一个到期工作直到停止；同一时刻只有一个执行槽。"""
        async with self._lock:
            if self.root is not None and await self._purge_one():
                return True
            if not self.enabled:
                return False
            job = await self._claim()
            if job is None:
                return False
            if job.get("skipped"):
                return True
            LOGGER.info("job.started job=%s mandate=%s", job["id"], job["mandate_id"])
            facts = await self.runner.execute(job)
            state = await self._publish(job, facts)
            LOGGER.info("job.stopped job=%s status=%s state=%s", job["id"], facts["status"], state)
            return True

    async def _claim(self) -> dict | None:
        """首次启动时预留当日后台额度并冻结执行契约；恢复沿用原预留，不因重启刷新额度。"""
        now = self.clock()
        stamp = timestamp(now)
        selected = graph = None
        if self.graph is not None and self.graph.enabled:
            selected = await self.db.call(lambda c: c.execute("""SELECT j.* FROM jobs j JOIN mandates m ON m.id=j.mandate_id
                WHERE j.state='queued' AND j.delivery_state IN ('pending','checked') AND m.status='active'
                AND (j.not_before IS NULL OR j.not_before<=?) ORDER BY j.created_at,j.rowid LIMIT 1""", (stamp,)).fetchone())
            if selected is None:
                return None
            if selected["budget_day"] is None or selected["reference_dirty"]:
                graph = await self.graph.lookup(selected["title"] + " " + json.loads(selected["reference_json"])["request"], for_context=True)

        def commit(connection):
            """只选择委托仍有效的到期工作，额度不足时延到下一天。"""
            job = connection.execute("""SELECT j.*,m.allow_reminders FROM jobs j JOIN mandates m ON m.id=j.mandate_id
                WHERE j.state='queued' AND j.delivery_state IN ('pending','checked') AND m.status='active'
                    AND (j.not_before IS NULL OR j.not_before<=?)
                ORDER BY j.created_at,j.rowid LIMIT 1""", (stamp,)).fetchone()
            if job is None:
                return None
            job = dict(job)
            if selected is not None and job["id"] != selected["id"]:
                return {"skipped": True}
            binding = connection.execute("""SELECT a.provider,a.status FROM source_grants g
                JOIN source_accounts a ON a.id=g.account_id WHERE g.mandate_id=?""", (job["mandate_id"],)).fetchone()
            if binding and (binding["provider"] != "qq" or binding["status"] != "active"):
                connection.execute("UPDATE jobs SET state='paused',stop_code='mail_account_unavailable' WHERE id=?", (job["id"],))
                return {"skipped": True}
            if job["budget_day"] is None:
                day = now.astimezone(ZoneInfo(self.settings.timezone)).date().isoformat()
                used = connection.execute(f"""SELECT coalesce(sum(CASE WHEN state IN {TERMINAL}
                    THEN model_calls ELSE reserved_calls END),0) FROM jobs WHERE budget_day=?""", (day,)).fetchone()[0]
                if used + self.settings.job_model_calls > self.settings.daily_job_calls:
                    connection.execute("UPDATE jobs SET not_before=?,stop_code='daily_budget',updated_at=? WHERE id=?",
                                       (timestamp(next_day(now, self.settings.timezone)), stamp, job["id"]))
                    return {"skipped": True}
                refresh_reference(connection, job, stamp, "first_execution", graph)
                connection.execute("UPDATE jobs SET budget_day=?,reserved_calls=?,profile_json=? WHERE id=?",
                                   (day, self.settings.job_model_calls,
                                    encode(self.runner.freeze(bool(job["allow_reminders"]))), job["id"]))
            elif job["reference_dirty"]:
                refresh_reference(connection, job, stamp, "resume", graph)
            connection.execute("UPDATE jobs SET state='running',stop_code=NULL,not_before=NULL,updated_at=? WHERE id=?",
                               (stamp, job["id"]))
            return dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone())

        return await self.db.call(commit, write=True)

    async def _publish(self, job: dict, facts: dict) -> str:
        """在应用事务中核对委托后发布；暂停或取消期间到达的结果不展示，撤回的工作只更新计量。"""
        now = timestamp(self.clock())

        def commit(connection):
            """结果事件、提醒和通知同事务提交；工作完成不产生用户认可或偏好贡献。"""
            nonlocal now
            current = dict(connection.execute("""SELECT j.*,m.status AS mandate_status,m.allow_reminders FROM jobs j
                JOIN mandates m ON m.id=j.mandate_id WHERE j.id=?""", (job["id"],)).fetchone())
            usage = encode(facts["usage"]) if facts["usage"] is not None else current["usage_json"]
            connection.execute("UPDATE jobs SET model_calls=?,usage_json=?,updated_at=? WHERE id=?",
                               (facts["model_calls"], usage, now, job["id"]))
            if current["state"] == "withdrawn":
                return "withdrawn"
            if current["state"] == "completed":
                return "completed"
            if current["state"] == "paused":
                return "paused"
            if (facts["answers"] is not None and current["question_answers"] is not None
                    and facts["answers"] > current["question_answers"]):
                # 会话已经收到这条答复；清除待交付内容，后续任何路径都不会再次交付。
                connection.execute("UPDATE jobs SET answer=NULL WHERE id=?", (job["id"],))
            status, mandate_status = facts["status"], current["mandate_status"]
            if facts.get("waiting_effect"):
                waiting = "waiting_effect" if mandate_status == "active" else "paused" if mandate_status == "paused" else "cancelled"
                return self._set(connection, job["id"], now, state=waiting, stop_code="external_effect_pending")
            if status == "waiting_approval":
                return self._set(connection, job["id"], now, state="waiting_approval", stop_code="approval_required")
            if mandate_status == "paused" and status in ("completed", "waiting_input", "cancelled"):
                # 暂停打断或暂停期间到达终点：结果保留在会话中，恢复委托后从检查点继续并在那时发布。
                return self._set(connection, job["id"], now, state="paused")
            if mandate_status != "active" and status in ("completed", "waiting_input", "cancelled"):
                self._set(connection, job["id"], now, state="cancelled", stop_code=f"mandate_{mandate_status}", answer=None)
                return "cancelled"
            if mandate_status != "active":
                # 委托不再有效时失败只留档，不再通知；恢复委托时由 settle 重新核对一次性委托。
                return self._set(connection, job["id"], now, state="failed", stop_code=facts["stop_code"] or status, answer=None)
            if status == "cancelled":
                return self._set(connection, job["id"], now, state="queued")
            title = current["title"]
            stop_code = facts["stop_code"]
            report = None
            if status == "completed":
                # 提醒建立失败必须撤销同次发布的全部业务写入，计量保留；不能靠 INSERT OR IGNORE 假定生效。
                connection.execute("SAVEPOINT job_delivery")
                try:
                    report = publication_report(connection, current, facts,
                                                self.runner.paths(job["id"])[0], now, clock=self.clock)
                    now = report["published_at"]
                    if report["reminders"]:
                        mandate = dict(connection.execute("SELECT * FROM mandates WHERE id=?", (current["mandate_id"],)).fetchone())
                        add_reminders(connection, mandate, job["id"], current["trigger_event_id"], report["reminders"], now)
                        for reminder in report["reminders"]:
                            actual = connection.execute("""SELECT state FROM reminders WHERE mandate_id=? AND job_id=?
                                AND source_event_id=? AND text=? AND due_at=?""", (current["mandate_id"], job["id"],
                                current["trigger_event_id"], reminder["text"], reminder["due_at"])).fetchone()
                            if actual is None or actual["state"] != "pending":
                                raise HarnessError("delivery_reminder_not_created", "必需提醒未在发布事务中建立")
                except HarnessError as exc:
                    connection.execute("ROLLBACK TO job_delivery")
                    status, stop_code = "failed", exc.code
                finally:
                    connection.execute("RELEASE job_delivery")
            if status == "completed":
                self._set(connection, job["id"], now, state="completed", result=facts["answer"], stop_code=None,
                          artifacts_json=encode(report["artifacts"]), question=None, question_id=None, answer=None,
                          delivery_state="passed", delivery_report_json=encode(report))
                connection.execute("""INSERT OR IGNORE INTO events(id,source,account,source_event_id,kind,conversation_id,
                    body,body_hash,occurred_at,received_at,state,reply) VALUES (?,'assistant','owner',?,'job_result',?,?,?,?,?,'applied',?)""",
                    (new_id("event"), f"job_result:{job['id']}", current["conversation_id"], encode({"job_id": job["id"]}),
                     digest({"job_result": job["id"]}), now, now, facts["answer"]))
                add_notice(connection, f"job_result:{job['id']}", "job_result", job["id"], current["conversation_id"],
                           f"工作完成：{title}\n{excerpt(facts['answer'])}\n/job {job['id']}", now)
                settle(connection, current["mandate_id"], now)
                advance_revision(connection)
                return "completed"
            if status == "waiting_input":
                self._set(connection, job["id"], now, state="waiting_input", question=facts["question"],
                          question_id=facts["question_id"], question_answers=facts["answers"], answer=None)
                # 答复数区分同一工作中先后出现的每个问题，同文重复提问也会产生新通知。
                add_notice(connection, f"job_question:{job['id']}:{facts['answers']}",
                           "job_question", job["id"], current["conversation_id"],
                           f"工作「{title}」需要补充：{facts['question']}\n/answer {job['id']} 内容", now)
                return "waiting_input"
            # 失败、达到预算或意外的待审批状态都不能冒充完成；保留会话供查看，结束这项工作。
            self._set(connection, job["id"], now, state="failed", stop_code=stop_code or status, answer=None,
                      delivery_state="failed")
            add_notice(connection, f"job_failed:{job['id']}", "job_failed", job["id"], current["conversation_id"],
                       f"工作「{title}」未完成（{stop_code or status}）。\n/job {job['id']}", now)
            settle(connection, current["mandate_id"], now)
            return "failed"

        return await self.db.call(commit, write=True)

    @staticmethod
    def _set(connection, job_id: str, now: str, **fields) -> str:
        """字段名来自本模块固定集合，值全部参数绑定。"""
        names = ",".join(f"{name}=?" for name in fields)
        connection.execute(f"UPDATE jobs SET {names},updated_at=? WHERE id=?", (*fields.values(), now, job_id))
        if connection.execute("SELECT configured FROM graph_projection_state").fetchone()[0]:
            from personal_assistant.memory.views import queue_view
            version = connection.execute("SELECT reference_revision FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
            queue_view(connection, "session", job_id, version)
        return fields.get("state", "")

    async def _purge_one(self) -> bool:
        """会话不再被当前执行槽持有后，删除撤回工作的受管文件，并清除待办标记。"""
        def read(connection):
            """只处理已撤回的工作。"""
            row = connection.execute("SELECT id FROM jobs WHERE purge=1 AND state='withdrawn' LIMIT 1").fetchone()
            return row["id"] if row else None

        job_id = await self.db.call(read)
        if job_id is None or self.runner is not None and job_id == self.runner.current:
            return False
        from personal_assistant.integration import purge_job_files
        await asyncio.to_thread(purge_job_files, self.root, job_id)
        await self.db.call(lambda connection: connection.execute("UPDATE jobs SET purge=0 WHERE id=?", (job_id,)), write=True)
        LOGGER.info("job.purged job=%s", job_id)
        return True

    async def reconcile(self) -> None:
        """状态提交后核对当前运行：委托不再有效或工作被撤回时立即中断，后续工具调用另由准入拒绝。"""
        if not self.enabled or self.runner.current is None:
            return
        job_id = self.runner.current

        def read(connection):
            """读取已提交状态，不依赖内存标记。"""
            return connection.execute("""SELECT j.state,m.status FROM jobs j JOIN mandates m ON m.id=j.mandate_id
                WHERE j.id=?""", (job_id,)).fetchone()

        row = await self.db.call(read)
        if row["state"] != "running" or row["status"] != "active":
            self.runner.interrupt(job_id)

    async def next_delay(self) -> float:
        """最近的延后工作决定唤醒；新工作和状态变化通过事件提前唤醒。"""
        now = timestamp(self.clock())
        values = await self.db.call(lambda connection: rows(connection, """SELECT j.not_before AS due FROM jobs j
            JOIN mandates m ON m.id=j.mandate_id WHERE j.state='queued' AND m.status='active' AND j.not_before>?""", (now,)))
        return max(0.05, min([60.0, *((parse_time(item["due"]) - parse_time(now)).total_seconds() for item in values)]))

    async def answer(self, ingestion, job_id: str, text: str, *, event_key: str | None = None, question_token: str | None = None):
        """用户答复先与控制事件一起落盘，再把工作重新排队；暂停或取消的委托不接受答复。"""
        identifier(job_id)
        if question_token is not None:
            identifier(question_token)
        text = ingestion.clean_text(text, 16000)

        def commit(connection, event_id, now):
            """答复只交给当前记录的问题；恢复时再与会话中的待答问题核对。"""
            row = connection.execute("""SELECT j.id,j.state,j.question_id,j.question_answers,m.status FROM jobs j JOIN mandates m ON m.id=j.mandate_id
                WHERE j.id=?""", (job_id,)).fetchone()
            if row is None:
                raise HarnessError("job_not_found", "工作不存在")
            if row["state"] != "waiting_input" or row["status"] != "active":
                raise HarnessError("job_not_waiting", "这项工作当前不在等待答复，或委托已暂停、取消")
            if question_token is not None and current_question_token(row) != question_token:
                raise HarnessError("job_question_changed", "工作的问题已改变，请查看当前问题后再回答")
            connection.execute("UPDATE jobs SET answer=?,state='queued',updated_at=? WHERE id=?", (text, now, job_id))
            connection.execute("INSERT OR IGNORE INTO job_sources VALUES (?,?)", (job_id, event_id))

        payload = {"job_id": job_id, "text": text}
        if question_token is not None:
            payload["question_token"] = question_token
        return await ingestion.control("job_answer", payload, commit, event_key=event_key)

    async def list(self) -> list[dict]:
        """工作列表只返回状态与计量，结果正文和产物通过详情查看。"""
        return await self.db.call(lambda connection: rows(connection, """SELECT id,mandate_id,title,state,
            delivery_state,reference_revision,reference_dirty,model_calls,stop_code,question,not_before,created_at,updated_at
            FROM jobs ORDER BY created_at DESC,rowid DESC LIMIT 100"""))

    async def detail(self, root: Path, job_id: str) -> dict:
        """完整结果、产物路径和真实用量；产物路径指向应用私有工作目录。"""
        identifier(job_id)

        def read(connection):
            """不返回冻结资料与会话正文。"""
            row = connection.execute("""SELECT id,mandate_id,conversation_id,title,state,result,artifacts_json,question,question_id,question_answers,
                delivery_state,delivery_contract_json,delivery_report_json,
                reference_revision,reference_dirty,
                model_calls,usage_json,stop_code,created_at,updated_at FROM jobs WHERE id=?""", (job_id,)).fetchone()
            if row is None:
                raise HarnessError("job_not_found", "工作不存在")
            result = dict(row)
            result["question_token"] = current_question_token(row) if row["state"] == "waiting_input" else None
            result.pop("question_answers")
            packet = connection.execute("SELECT context_json FROM job_references WHERE job_id=? AND revision=?",
                                        (job_id, row["reference_revision"])).fetchone()
            context = json.loads(packet[0]) if packet and row["state"] != "withdrawn" else None
            result["reference_context"] = ({key: context[key] for key in
                ("revision", "captured_at", "graph_revision", "omitted", "withdrawn")} | {
                "items": [{key: item[key] for key in ("id", "layer", "source_id", "version", "trust", "valid_until", "recorded_at", "historical")}
                          for item in context["items"]]} if context else None)
            return result

        value = await self.db.call(read)
        artifacts = json.loads(value.pop("artifacts_json") or "[]")
        workspace = root / "workspaces" / job_id
        value["artifacts"] = [{key: item[key] for key in ("path", "bytes", "sha256") if key in item}
                              | ({"file": str(workspace / item["path"])} if "path" in item else {}) for item in artifacts]
        value["usage"] = json.loads(value.pop("usage_json") or "null")
        contract = json.loads(value.pop("delivery_contract_json") or "null")
        value["delivery_contract"] = contract["items"] if contract else None
        value["delivery_report"] = json.loads(value.pop("delivery_report_json") or "null")
        return value
