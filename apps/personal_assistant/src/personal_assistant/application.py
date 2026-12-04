"""组装独立助理的事件、记忆、建议、委托与后台工作及宿主 API；管理语义 worker、工作执行槽与持久恢复。"""

import asyncio
from datetime import timedelta
import json
import logging
from pathlib import Path

from p_ai.common.validation import HarnessError
from p_ai.models.usage import TokenUsage, summarize_usage
from personal_assistant.config import Settings, checked_path, utc_now
from personal_assistant.contracts import HELP_TYPES, identifier, parse_time, timestamp
from personal_assistant.delivery import Delivery
from personal_assistant.ingestion import Ingestion
from personal_assistant.integration import ExecutionProfile, JobRunner
from personal_assistant.interaction import Interaction
from personal_assistant.jobs import Jobs
from personal_assistant.memory.markdown import Markdown
from personal_assistant.memory.retrieval import current_memories
from personal_assistant.memory.service import MemoryService
from personal_assistant.proactivity.analysis import Analysis
from personal_assistant.proactivity.feedback import Feedback, preference
from personal_assistant.proactivity.mandates import Mandates
from personal_assistant.proactivity.policy import Policy
from personal_assistant.store.database import Database, rows
from personal_assistant.references import References
from personal_assistant.memory.projections import GraphProjections
from personal_assistant.memory.views import MemoryViews
from personal_assistant.connectors.service import MailConnections
from personal_assistant.settings_service import SettingsService

LOGGER = logging.getLogger(__name__)


class Application:
    """单用户应用生命周期；模型异步运行，SQLite 在一个专用线程内串行提交。"""

    def __init__(self, root: Path, settings: Settings, model=None, *, clock=utc_now,
                 secrets: tuple[str, ...] = (), background: bool = True, profile: ExecutionProfile | None = None, mail_server_command=None):
        """宿主注入已有 ModelClient；profile 为空时只排队后台工作，background=False 用于可重复场景运行器。"""
        self.root, self.settings, self.model, self.clock = checked_path(str(root)), settings, model, clock
        self.background = background
        self.db = Database(self.root)
        self.configuration = SettingsService(self.root, workspace=Path.cwd())
        self.mail = MailConnections(self.root, self.db, clock, server_command=mail_server_command)
        self._source_wake = asyncio.Event()
        self.graph = GraphProjections(self.root, self.db, settings, clock)
        self.views = MemoryViews(self.root, self.db, self.graph)
        self._wake = asyncio.Event()
        self._job_wake = asyncio.Event()
        self._reference_wake = asyncio.Event()
        self._step_lock = asyncio.Lock()
        self._stopping = False
        self._group = None
        self._workers = []
        self.ingestion = Ingestion(self.db, clock, self._notify, secrets)
        self.memory = MemoryService(self.db, self.ingestion, clock)
        self.feedback = Feedback(self.db, self.ingestion, settings)
        self.analysis = Analysis(self.db, model, settings, clock, secrets, self.graph)
        self.policy = Policy(settings)
        self.markdown = Markdown(self.root, self.db, self.memory)
        self.delivery = Delivery(self.db, settings, clock)
        self.interaction = Interaction(self.db, clock)
        self.mandates = Mandates(self.db, self.ingestion, settings)
        runner = JobRunner(self.root, self.db, settings, profile, clock) if profile is not None else None
        if runner is not None:
            runner.mail = self.mail
        self.jobs = Jobs(self.db, settings, clock, runner, self.graph, root=self.root)
        self.references = References(self.db, clock, runner, self.graph)

    def _notify(self):
        """新输入或控制同时唤醒语义 worker 与工作执行槽；可靠进度仍以数据库为准。"""
        self._wake.set()
        self._job_wake.set()
        self._reference_wake.set()
        self.graph.wake.set()
        self._source_wake.set()

    async def __aenter__(self):
        """先恢复持久进度再启动 worker；致命存储错误通过 TaskGroup 终止宿主。"""
        await self.db.open()
        try:
            await self.graph.recover()
            await self.mail.recover()
            await self.analysis.recover()
            await self.jobs.recover()
            if self.background:
                self._group = asyncio.TaskGroup()
                await self._group.__aenter__()
                self._workers.append(self._group.create_task(self._run(), name="assistant-events"))
                self._workers.append(self._group.create_task(self._run_references(), name="assistant-references"))
                if self.graph.enabled:
                    self._workers.append(self._group.create_task(self._run_graph(), name="assistant-graph"))
                self._workers.append(self._group.create_task(self._run_sources(), name="assistant-sources"))
                self._workers.append(self._group.create_task(self._run_jobs(), name="assistant-jobs"))
        except BaseException:
            await self.mail.close()
            await self.db.close()
            raise
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        """退出保留未完成事件和预算；不等待模型无限返回，也不把中断写成成功。"""
        self._stopping = True
        self._notify()
        try:
            for worker in self._workers:
                worker.cancel()
            if self._group is not None:
                await self._group.__aexit__(exc_type, exc, traceback)
        finally:
            await self.graph.close()
            await self.mail.close()
            await self.db.close()

    async def _run(self):
        """持久待办决定进度，内存 Event 只提前唤醒；没有空转轮询或常驻研究任务。"""
        while not self._stopping:
            self._wake.clear()
            if await self.step():
                continue
            delay = await self._next_delay()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                continue  # 到期事项只唤醒状态检查，不因此增加模型调用。

    async def _run_jobs(self):
        """后台工作与语义分析分开执行：长时间工作不阻塞新消息，同一时刻只运行一项工作。"""
        while not self._stopping:
            self._job_wake.clear()
            if await self.jobs.step():
                self.graph.wake.set()
                self._wake.set()
                self._source_wake.set()
                continue
            try:
                await asyncio.wait_for(self._job_wake.wait(), timeout=await self.jobs.next_delay())
            except TimeoutError:
                continue  # 延后工作到期只触发状态检查。

    async def _run_references(self):
        """资料更新不等待分析模型或后台模型返回，事件与到期时刻共同唤醒可靠 outbox。"""
        while not self._stopping:
            self._reference_wake.clear()
            if await self.references.step():
                self._job_wake.set()
                continue
            try:
                await asyncio.wait_for(self._reference_wake.wait(), timeout=await self.references.next_delay())
            except TimeoutError:
                continue  # 到期检查不产生模型调用。

    async def _run_graph(self):
        """图更新不阻塞消息接收和本地控制；完成后唤醒参考装配选择新关联。"""
        while not self._stopping:
            self.graph.wake.clear()
            if await self.views.step() or await self.graph.step():
                self._reference_wake.set()
                continue
            try:
                await asyncio.wait_for(self.graph.wake.wait(), timeout=60)
            except TimeoutError:
                continue  # 只检查到期重试，不执行没有持久意图的图维护。

    async def _run_sources(self):
        """来源同步与效果回查不占用工作模型槽；停用账号在每次请求前复核。"""
        while not self._stopping:
            self._source_wake.clear()
            if await self.mail.step():
                await self._changed()
                continue
            try:
                await asyncio.wait_for(self._source_wake.wait(), timeout=await self.mail.next_delay())
            except TimeoutError:
                continue  # 只处理持久到期游标和动作，不产生无委托研究。

    async def step(self) -> bool:
        """按完整提案、可靠 outbox、投递、待分析事件的顺序推进一个有界步骤。"""
        async with self._step_lock:
            return await self._step()

    async def _step(self) -> bool:
        """后台循环与显式 drain 共用一个执行槽，不能并发派发两个语义请求。"""
        if not self.graph.enabled and await self.views.step():
            return True  # 停用图连接后仍需清理已发布的本地来源、实体和工作页面。
        ready = await self.analysis.ready()
        if ready is not None:
            await self.memory.apply(ready, self.feedback.apply, self.mandates.apply)
            await self._changed()
            return True
        if await self._outbox_one():
            return True
        if await self.delivery.deliver():
            return True
        if await self.delivery.remind():
            return True
        return await self.analysis.process_one() if self.model is not None else False

    async def drain(self, *, jobs: bool = True):
        """场景运行器处理当前已到期事件与后台工作；不快进时钟或绕过未来的冷却与重试时间。"""
        while await self.views.step() or await self.graph.step() or await self.mail.step() or await self.step() or await self.references.step() or jobs and await self.jobs.step():
            pass

    async def _changed(self):
        """状态提交后立即核对运行中的工作，并唤醒执行槽处理新排队或恢复的工作。"""
        await self.graph.changed()
        await self.jobs.reconcile()
        if self.jobs.enabled and self.jobs.runner.current is not None:
            await self.references.step(self.jobs.runner.current)
        self._job_wake.set()
        self._reference_wake.set()

    async def _outbox_one(self) -> bool:
        """状态提交后的笔记和建议各自恢复，发布失败不会重新执行原模型事件。"""
        now = self.clock()

        def commit(connection):
            """单个发布失败留档；数据库异常不属于这里可以吞掉的错误。"""
            entry = connection.execute("""SELECT * FROM outbox WHERE state IN ('pending','retry_due')
                AND (not_before IS NULL OR not_before<=?) ORDER BY id LIMIT 1""", (timestamp(now),)).fetchone()
            if entry is None:
                return False
            entry = dict(entry)
            try:
                if entry["kind"] == "reconsider":
                    self.policy.reconsider(connection, entry, timestamp(now))
                else:
                    self.markdown.publish(connection, entry)
            except (OSError, HarnessError) as exc:
                code = exc.code if isinstance(exc, HarnessError) else "note_io_error"
                if entry["kind"] != "note":
                    raise
                attempts = entry["attempts"] + 1
                state = "conflict" if code == "note_conflict" else "failed" if attempts >= 3 else "retry_due"
                due = timestamp(now + timedelta(seconds=2 ** attempts)) if state == "retry_due" else None
                connection.execute("UPDATE outbox SET state=?,attempts=?,not_before=?,error_code=? WHERE id=?",
                                   (state, attempts, due, code, entry["id"]))
                LOGGER.warning("note.publish_failed memory=%s code=%s", entry["object_id"], code)
            return True

        return await self.db.call(commit, write=True)

    async def _next_delay(self) -> float:
        """最近持久时刻决定唤醒，未来输入或控制仍可用 Event 立即唤醒。"""
        now = timestamp(self.clock())
        def read(connection):
            """排除过去且正等待用户核对的项，避免同一建议造成忙循环。"""
            return rows(connection, """SELECT next_attempt_at AS due FROM events WHERE state='retry_due' AND next_attempt_at>?
                UNION ALL SELECT not_before FROM outbox WHERE state='retry_due' AND not_before>?
                UNION ALL SELECT not_before FROM suggestions WHERE state IN ('queued','deferred') AND not_before>?
                UNION ALL SELECT expires_at FROM suggestions WHERE state IN ('available','opened','queued','deferred') AND expires_at>?
                UNION ALL SELECT r.due_at FROM reminders r JOIN mandates m ON m.id=r.mandate_id
                    WHERE r.state='pending' AND m.status='active' AND r.due_at>?""",
                (now, now, now, now, now))
        values = await self.db.call(read)
        return max(0.05, min([60.0, *((parse_time(item["due"]) - parse_time(now)).total_seconds() for item in values)]))

    async def submit_message(self, text: str, **kwargs):
        """可信宿主接收用户输入；返回持久接收回执，模型处理继续在后台进行。"""
        if self.model is None:
            raise HarnessError("model_not_configured", "当前入口没有配置模型，不能接收新对话")
        return await self.ingestion.message(text, **kwargs)

    async def open_suggestion(self, suggestion_id: str):
        """只打开持久关联对话，不生成任务或模型请求。"""
        return await self.interaction.open_suggestion(suggestion_id)

    async def submit_feedback(self, suggestion_id: str, action: str, **kwargs):
        """已知按钮操作同步持久化，模型无需参与。"""
        return await self.feedback.submit(suggestion_id, action, **kwargs)

    async def edit_memory(self, memory_id: str, expected_version: int, content: str, **kwargs):
        """统一版本编辑入口，提交后立即送达运行中的参考更新并使旧通知失效。"""
        receipt = await self.memory.edit(memory_id, expected_version, content, **kwargs)
        await self._changed()
        return receipt

    async def import_note(self, memory_id: str, *, event_key=None):
        """笔记正文经原版本校验提交后，走与直接编辑相同的工作资料通知边界。"""
        receipt = await self.markdown.import_edit(memory_id, event_key=event_key)
        await self._changed()
        return receipt

    async def cancel_matter(self, matter_id: str, **kwargs):
        """取消在返回前已经提交，关联委托一并取消；运行中的旧模型提案随后会被版本检查拒绝。"""
        receipt = await self.memory.cancel(matter_id, **kwargs)
        await self._changed()
        return receipt

    async def forget_memory(self, memory_id: str, expected_version: int, **kwargs):
        """撤回来源及同源派生信息、委托和工作，旧事件重放只返回排除状态。"""
        from personal_assistant.memory.privacy import forget
        receipt = await forget(self.memory, memory_id, expected_version, **kwargs)
        await self._changed()
        return receipt

    async def change_mandate(self, mandate_id: str, status: str, **kwargs):
        """暂停、恢复或取消委托；返回前已提交，运行中的工作随即被中断且后续动作被准入拒绝。"""
        receipt = await self.mandates.change(mandate_id, status, **kwargs)
        await self._changed()
        return receipt

    async def answer_job(self, job_id: str, text: str, **kwargs):
        """把用户答复交给等待中的工作，执行槽随后从原会话继续。"""
        receipt = await self.jobs.answer(self.ingestion, job_id, text, **kwargs)
        self._job_wake.set()
        return receipt

    async def list_mandates(self):
        """查看委托及其工作计数。"""
        return await self.mandates.list()

    async def list_jobs(self):
        """查看后台工作状态与计量。"""
        return await self.jobs.list()

    async def job(self, job_id: str):
        """查看单项工作的结果、产物和用量。"""
        return await self.jobs.detail(self.root, job_id)

    async def list_notices(self, *, history: bool = False):
        """工作结果、问题、失败与提醒通知；查询不记录展示。"""
        return await self.delivery.notices(history=history)

    async def list_suggestions(self, *, history: bool = False):
        """查询收件箱不等于用户已经看到或认可建议。"""
        return await self.delivery.list(history=history)

    async def list_memories(self):
        """返回当前有效记忆与版本，供终端查看和安全编辑。"""
        return await self.db.call(lambda connection: current_memories(connection, timestamp(self.clock())))

    async def search_memories(self, query: str, *, scopes=(), as_of=None):
        """显式图记忆查询返回原始卡片与来源路径，历史时刻不改变当前业务状态。"""
        if not self.graph.enabled:
            raise HarnessError("graph_not_configured", "请先配置独立图记忆进程")
        return await self.graph.lookup(query, scopes=scopes, as_of=as_of)

    async def list_matters(self):
        """保留已取消及完成的本地事项，便于用户核对当前进展。"""
        return await self.db.call(lambda connection: rows(connection, "SELECT * FROM matters ORDER BY occurred_at DESC LIMIT 100"))

    async def preference(self, help_type: str, scope: str):
        """返回证据量和候选估计，不将这个数值作为执行权限。"""
        from p_ai.common.validation import bounded_text
        if type(help_type) is not str or help_type not in HELP_TYPES:
            raise HarnessError("invalid_help_type", "帮助类型无效")
        bounded_text(scope, "偏好范围", 480)
        return await self.db.call(lambda connection: preference(connection, help_type, scope, self.settings.preference_prior))

    async def status(self) -> dict:
        """只返回安全计数和失败身份，运行日志及状态概览不暴露聊天或记忆正文。"""
        def read(connection):
            """所有 SQL 表名均为宿主固定白名单。"""
            counts = {name: connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                      for name in ("events", "analyses", "memories", "matters", "suggestions", "deliveries",
                                   "mandates", "jobs", "reminders", "notices")}
            counts["job_model_calls"] = connection.execute("SELECT coalesce(sum(model_calls),0) FROM jobs").fetchone()[0]
            counts["calls_reserved"] = connection.execute("SELECT count(*) FROM budget_allocations").fetchone()[0]
            counts["unknown_usage"] = connection.execute("SELECT count(*) FROM budget_allocations WHERE state='unknown'").fetchone()[0]
            usage = summarize_usage(TokenUsage(**json.loads(item[0])) if item[0] else TokenUsage()
                                    for item in connection.execute("SELECT usage_json FROM budget_allocations"))
            return {"counts": counts, "usage": usage, "events": rows(connection,
                    "SELECT id,state,error_code,next_attempt_at FROM events WHERE state NOT IN ('applied','excluded') ORDER BY sequence LIMIT 32"),
                    "publications": rows(connection,
                    "SELECT object_id,state,error_code FROM outbox WHERE state IN ('conflict','failed','retry_due') ORDER BY id LIMIT 32"),
                    "jobs": rows(connection, """SELECT id,state,stop_code,not_before FROM jobs
                        WHERE state NOT IN ('completed','cancelled','withdrawn') ORDER BY created_at LIMIT 32""")}
        result = await self.db.call(read)
        graph = await self.graph.status()
        if graph["configured"] or graph["has_activity"]:
            result["graph"] = graph
        mail = await self.mail.status()
        if mail["accounts"]:
            result["mail"] = mail
        return result

    async def wait_event(self, event_id: str, *, timeout: float = 180.0) -> dict:
        """交互层等待单条回复；每日额度不足时及时返回待处理状态，不假报完成。"""
        identifier(event_id)
        async with asyncio.timeout(timeout):
            while True:
                result = await self.ingestion.event(event_id)
                if result["state"] in ("applied", "failed", "excluded") or result["error_code"] == "daily_budget":
                    return result
                await asyncio.sleep(0.05)
