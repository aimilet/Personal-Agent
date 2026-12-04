"""把一项已绑定委托的后台工作装配为 p-ai AgentLoop：私有工作目录、独立 JSONL、业务准入与版本化参考。

与其他模块的关系：jobs.Jobs 决定何时运行并在应用事务中发布结果；本模块只负责执行、恢复与文件清理。
唯一写入业务库的是准入记录，它必须与暂停、取消在同一数据库中排序。
"""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field
import json
import logging
import os
from pathlib import Path
import shutil

from p_ai.app.storage import directory
from p_ai.common.validation import HarnessError, object_schema
from p_ai.context.manager import ContextLimits
from p_ai.context.resources import TaskResources
from p_ai.runtime.loop import AgentLoop
from p_ai.runtime.task_types import ToolRuntimeLimits
from p_ai.runtime.types import RunLimits, RunStatus, Task
from p_ai.sessions.journal import SessionError, SessionJournal
from p_ai.sessions.state import SessionStore
from p_ai.tools.coding import make_coding_tools
from p_ai.tools.executor import Tool, ToolError
from personal_assistant.contracts import parse_time, timestamp
from personal_assistant.completion import JobDeliveryCheck, declaration_tool, publication_report
from personal_assistant.completion_files import delivery_limits
from personal_assistant.references import validate_reference
from personal_assistant.config import load_settings
from personal_assistant.job_extensions import JobExtensions, from_config as extensions_from_config
from p_ai.security.policy import AccessKind
from personal_assistant.reminder_times import TIMING_SCHEMA, resolve_reminder, validate_timing
from p_ai.runtime.reference_types import ReferenceContext
from p_ai.runtime.references import reference_tool

LOGGER = logging.getLogger(__name__)
ENTRY = "personal_assistant_job"


@dataclass(frozen=True)
class ExecutionProfile:
    """来自 p-ai 配置的执行参数；首次启动时连同预算冻结进工作记录，恢复不随配置漂移。"""

    model: object
    identity: dict
    runtime: RunLimits
    context: ContextLimits
    resources: dict
    tool_runtime: ToolRuntimeLimits
    protected: tuple[str, ...]
    secrets: tuple[str, ...] = ()
    extensions: JobExtensions | None = field(default=None, repr=False)


def profile_from_config(config, model) -> ExecutionProfile:
    """复用 p-ai 的模型、上下文、资源与私有路径设置；身份只含模型名、协议和端点指纹，不含凭据。"""
    from p_ai.app.paths import UserPaths
    selected = config.require_model()
    paths = (*config.protected_paths, *UserPaths.discover().protected(config.path))
    return ExecutionProfile(model, {"model": selected.model, "protocol": selected.protocol.value,
                                    "binding": config.model_binding},
                            config.runtime, config.context, dict(config.resource_limits), config.tool_runtime,
                            tuple(str(path) for path in paths), config.secrets,
                            extensions_from_config(config, workspace=Path.cwd()))


def pending_question(loop) -> tuple[str | None, str | None]:
    """优先返回有 ID 的异步问题；否则是 request_input 的等待问题。"""
    if loop.tasks is not None:
        for key, item in loop.tasks.records.questions.items():
            if item["status"] == "pending":
                return item["title"], key
    return loop.state.pending_question, None


class JobRunner:
    """同一时刻最多运行一个工作；中断只取消当前运行，会话检查点决定下次从哪里继续。"""

    def __init__(self, root: Path, database, settings, profile: ExecutionProfile, clock):
        """宿主注入应用目录、业务库、策略与 p-ai 执行参数。"""
        self.root, self.db, self.settings, self.profile, self.clock = root, database, settings, profile, clock
        self.active: tuple[str, asyncio.Task] | None = None
        self.interrupted: set[str] = set()
        self.active_loop = None

    def paths(self, job_id: str, session_file: str | None = None) -> tuple[Path, Path]:
        """工作目录与会话文件按宿主生成的工作 ID 命名，模型不能选择路径。"""
        name = session_file or f"{job_id}.jsonl"
        if Path(name).name != name or not name.startswith(job_id + ".") or not name.endswith(".jsonl"):
            raise HarnessError("job_contract", "工作会话绑定路径无效")
        return self.root / "workspaces" / job_id, self.root / "sessions" / name

    def freeze(self, allow_reminders: bool) -> dict:
        """首次启动冻结执行契约；应用私有数据精确登记为受保护路径，工作目录不在其中。"""
        limits = RunLimits(max_model_calls=self.settings.job_model_calls, total_timeout=float(self.settings.job_seconds),
                           model_timeout=self.profile.runtime.model_timeout,
                           tool_timeout=float(self.settings.job_tool_seconds),
                           max_context_bytes=self.profile.runtime.max_context_bytes,
                           model_retries=self.profile.runtime.model_retries)
        private = [str(self.root / name) for name in ("state", "sessions", "notes", "assistant.json")]
        return {"limits": asdict(limits), "context": asdict(self.profile.context), "resources": self.profile.resources,
                "tool_runtime": asdict(self.profile.tool_runtime), "protected": [*private, *self.profile.protected],
                "identity": self.profile.identity, "allow_reminders": bool(allow_reminders),
                "delivery_limits": delivery_limits(self.profile.resources),
                **({"extensions": self.profile.extensions.freeze()} if self.profile.extensions is not None else {})}

    def admission(self, job_id: str, extensions: dict | None = None):
        """每次 handler 前核对工作与委托状态并留痕；暂停、取消或撤回之后的调用一律不执行。"""
        async def admit(request):
            """准入记录与控制提交在同一个 SQLite 写序列中，先后关系可核对。"""
            now = timestamp(self.clock())
            loop = self.active_loop if self.active is not None and self.active[0] == job_id else None
            reference_revision = loop.reference_context.revision if loop is not None and loop.reference_context else None
            input_version = loop.state.input_version if loop is not None and loop.state is not None else None
            origin_version = input_version
            if loop is not None and loop.continuation.tool is not None and loop.continuation.tool.call_id == request.call_id:
                origin_version = loop.continuation.tool.input_version
            elif loop is not None and loop.tasks is not None and request.call_id in loop.tasks.records.calls:
                origin_version = loop.tasks.records.calls[request.call_id]["input_version"]

            def commit(connection):
                """只读取已提交状态，不信任模型参数中的任何委托信息。"""
                row = connection.execute("""SELECT j.*,m.status,m.version FROM jobs j
                    JOIN mandates m ON m.id=j.mandate_id WHERE j.id=?""", (job_id,)).fetchone()
                code = ("admitted" if row["state"] == "running" and row["status"] == "active"
                        else f"job_{row['state']}" if row["state"] != "running" else f"mandate_{row['status']}")
                if code == "admitted":
                    try:
                        validate_reference(connection, dict(row), reference_revision or row["reference_revision"], now)
                        if origin_version != input_version:
                            raise HarnessError("reference_changed", "调用采用的输入已被替换")
                    except HarnessError as exc:
                        code = exc.code
                if (code == "admitted" and request.access == AccessKind.MCP and request.tool.startswith("mcp_")
                        and not self.extension_allowed(request.permission, extensions)):
                    code = "extension_not_authorized"
                connection.execute("""INSERT INTO job_admissions (job_id,call_id,tool,admitted,code,mandate_version,decided_at)
                    VALUES (?,?,?,?,?,?,?)""", (job_id, request.call_id[:80], request.tool,
                                               int(code == "admitted"), code, row["version"], now))
                return code

            code = await self.db.call(commit, write=True)
            if code != "admitted":
                message = ("请在设置页授权后台使用这份 MCP 服务定义，本次操作未执行"
                           if code == "extension_not_authorized" else "委托状态或参考资料已变化，本次操作未执行")
                raise ToolError(code, message)
        return admit

    def extension_allowed(self, request, extensions: dict | None) -> bool:
        """每次调用重新读取私有授权，撤销后即使旧 Loop 已批准也不能进入 handler。"""
        scope = json.loads(request.arguments_json)
        name, binding = scope.get("server"), scope.get("binding")
        return bool(extensions is not None and extensions["servers"].get(name) == binding
                    and load_settings(self.root).mcp_permissions.get(name) == binding)

    def reminder_tool(self, contract) -> Tool:
        """只登记有版本的提醒意图，真正提醒在工作完成检查后由应用事务创建。"""
        async def schedule(arguments):
            """必需提醒绑定契约条目，动态时间来自当前参考资料，不改写用户冻结要求。"""
            now = self.clock()
            value = {key: arguments[key] for key in ("text", "due_at", "timing") if key in arguments}
            mail = getattr(self, "active_mail", None)
            if mail is not None:
                # 来源更正后重读时间事实；旧前缀中的邮件时间不能覆盖当前参考修订。
                mail = await self.mail.context(self.active_job)
            try:
                if "timing" in value:
                    value["timing"] = validate_timing(value["timing"])
                    def original_quotes(connection):
                        """时长证据来自原用户消息，不采用分析模型改写过的任务描述。"""
                        return [json.loads(row[0])["text"] for key in contract["sources"] for row in connection.execute(
                            "SELECT body FROM events WHERE id=? AND source='local' AND account='owner' AND kind='message' AND state!='excluded'", (key,))]
                    quotes = [*await self.db.call(original_quotes), *self.active_loop.state.user_answers]
                    if mail is not None:
                        quotes.append(mail["source_text"])
                    if not any(value["timing"]["quote"] in text for text in quotes):
                        raise HarnessError("reminder_time_evidence", "时长引文须来自原要求、当前邮件或用户补充")
                resolved = resolve_reminder(value, now, sent_at=mail.get("sent_at") if mail else None,
                                            allow_elapsed=mail is not None)
            except HarnessError as exc:
                raise ToolError(exc.code, str(exc)) from None
            item_id = arguments.get("item_id")
            if item_id is not None:
                item = next((item for item in contract["items"] if item["id"] == item_id and item["kind"] == "reminder"), None)
                if item is None:
                    raise ToolError("reminder_item_invalid", "item_id 须对应交付契约中的提醒条目")
                current = self.active_loop.continuation.tool if self.active_loop else None
                if current is None or current.name != "schedule_reminder":
                    raise ToolError("reminder_call_scope", "具名提醒须在主工作单独登记")
                expected = {key: resolved[key] for key in ("text", "due_at")} if "timing" not in value else value
                if item["reminder"] is not None and item["reminder"] != expected:
                    raise ToolError("reminder_contract_changed", "不能改写用户已明确指定的提醒内容或时间")
            packet = self.active_loop.reference_context if self.active_loop else None
            result = {**value, "status": "requested", "allow_elapsed": mail is not None, "elapsed": resolved["elapsed"]}
            if "timing" in value and value["timing"]["basis"] != "work_completed":
                result.update(due_at=resolved["due_at"], basis_at=resolved["basis_at"])
            elif "timing" not in value:
                result["due_at"] = resolved["due_at"]
            LOGGER.info("job.reminder_requested job=%s basis=%s offset=%s elapsed=%s", self.active_job["id"],
                        value.get("timing", {}).get("basis", "absolute"),
                        value.get("timing", {}).get("offset_seconds"), resolved["elapsed"])
            if item_id is not None:
                result.update(item_id=item_id, reference_revision=packet.revision if packet else 0,
                              input_version=self.active_loop.state.input_version)
            return result
        schema = object_schema({"text": {"type": "string", "minLength": 1, "maxLength": 280, "pattern": r"\S"},
                                "due_at": {"type": "string", "minLength": 20, "maxLength": 64}, "timing": TIMING_SCHEMA,
                                "item_id": {"type": "string", "minLength": 1, "maxLength": 80}}, ["text"])
        schema["oneOf"] = [{"required": ["due_at"], "not": {"required": ["timing"]}},
                           {"required": ["timing"], "not": {"required": ["due_at"]}}]
        return Tool("schedule_reminder",
                    "登记应用内提醒。绝对时刻使用 due_at；相对时间使用 timing={basis,offset_seconds,quote}："
                    "mail_sent 以 project.mail.sent_at 为基准，work_completed 在工作正式发布时加秒数；"
                    "absolute 另有 at，以该时刻加减 offset_seconds。quote 必须逐字包含明确时长，几分钟须先提问。"
                    "必需提醒使用 item_id 绑定 "
                    "project.delivery_contract.items 中的提醒 ID，动态时间按当前参考资料确定；普通可选提醒可省略 item_id。"
                    "具名提醒在主工作单独调用，同一条目以最新登记为准。检查和工作发布成功后才创建实际提醒。",
                    schema, schedule)

    def tools(self, job: dict, workspace: Path, profile: dict):
        """coding 工具限定在工作目录；交付契约进入固定前缀，当前资料通过独立参考包提供。"""
        extensions = profile.get("extensions")

        async def approve(request):
            """QQ 沿用来源委托，通用 MCP 核对具名授权；技能授权只读取已冻结包内的文件。"""
            if request.kind == AccessKind.MCP and request.tool.startswith("mail_") and job.get("_mail"):
                return await self.mail.approve(job["_mail"], request)
            if request.kind == AccessKind.MCP and request.tool.startswith("mcp_"):
                return self.extension_allowed(request, extensions)
            if (extensions is not None and request.kind == AccessKind.READ
                    and request.tool in ("load_skill", "read_skill_file")):
                target = Path(request.resolved_path)
                # 配置扫描目录只允许读取普通技能资料，不能替代敏感文件或链接别名所需的明确授权。
                if base.permissions.sensitive(target) or base.permissions.target_risk(target) is not None:
                    return False
                return any(target.is_relative_to(Path(root)) for root in extensions["skill_roots"])
            return False

        contract = json.loads(job["delivery_contract_json"])

        async def bootstrap():
            """返回冻结交付要求及读取额度，参考资料更正不会改变这份前缀。"""
            result = {"delivery_contract": contract, "delivery_limits": profile["delivery_limits"]}
            if job.get("_mail"):
                result["mail"] = {key: job["_mail"][key] for key in (
                    "account_id", "mailbox", "message_id", "scope", "sent_at", "sent_at_issue", "server_received_at")}
            return result

        base = make_coding_tools(workspace, protected_paths=tuple(Path(path) for path in profile["protected"]),
                                 approve=approve, resources=TaskResources(**profile["resources"]), mode="default",
                                 tool_runtime=ToolRuntimeLimits(**profile["tool_runtime"]),
                                 admission=self.admission(job["id"], extensions))
        additional = [self.reminder_tool(contract)] if profile["allow_reminders"] else []
        if job.get("_mail"):
            from personal_assistant.connectors.tools import mail_tools
            additional.extend(mail_tools(self.mail, job["_mail"], base.runtime))
        reader = reference_tool(lambda: self.active_loop.reference_context if self.active_loop is not None else None)
        return base.with_tools([*additional, declaration_tool(contract, profile["delivery_limits"], base.runtime), reader], bootstrap=bootstrap)

    async def execute(self, job: dict) -> dict:
        """运行或恢复一项工作并返回发布所需的事实；业务状态由调用方在应用事务中提交。"""
        job_id = job["id"]
        workspace, session = self.paths(job_id, job["session_file"])
        profile = json.loads(job["profile_json"])
        for path in (self.root / "workspaces", self.root / "sessions", workspace):
            with directory(path, create=True, private=True):
                pass
        try:
            job["_mail"] = await self.mail.context(job) if getattr(self, "mail", None) is not None else None
            self.active_mail, self.active_job = job["_mail"], job
            with SessionJournal(session, create=not os.path.lexists(session), secrets=self.profile.secrets) as journal:
                async with AsyncExitStack() as extension_stack:
                    return await self._execute_session(job, workspace, journal, profile, extension_stack)
        except (HarnessError, OSError, ValueError, TypeError) as exc:
            code = exc.code if isinstance(exc, HarnessError) else "job_io_error" if isinstance(exc, OSError) else "job_invalid_state"
            LOGGER.warning("job.failed job=%s code=%s", job_id, code)
            loop = self.active_loop
            state = loop.state if loop is not None else None
            return self._facts(job, loop if state is not None else None, state, "failed", code)
        finally:
            self.active = None
            self.active_loop = None
            self.active_mail = self.active_job = None
            self.interrupted.discard(job_id)

    async def _execute_session(self, job, workspace, journal, profile, extension_stack):
        """保持原会话和业务工具；运行退出或等待用户时一并回收本次 MCP 连接。"""
        loop = state = None
        job_id = job["id"]
        try:
            # 没有头部说明 run() 尚未写入任何检查点，也就没有模型或工具动作，可以在原路径开始。
            fresh = journal.header is None
            store = SessionStore(journal, metadata={"entry": ENTRY, "job_id": job_id, "identity": profile["identity"]})
            if not fresh and (store.metadata.get("entry") != ENTRY or store.metadata.get("job_id") != job_id):
                raise SessionError("session_contract", "会话文件不属于这项工作")
            if store.metadata["identity"] != self.profile.identity:
                raise HarnessError("model_changed", "当前模型或端点与工作会话不一致，未继续执行")
            limits = RunLimits(**profile["limits"]) if fresh else store.read_snapshot().limits
            try:
                delivery = JobDeliveryCheck(job, workspace, self.db, self.clock)
                checks = (delivery.check,)
                verifier = self.mail.verifier(job["_mail"]) if job["_mail"] else None
                tools = self.tools(job, workspace, profile)
                if "extensions" in profile:
                    if self.profile.extensions is None:
                        raise HarnessError("job_extensions_changed", "当前宿主缺少原工作扩展配置，未继续执行")
                    runtime = self.profile.extensions.runtime(tools, profile["extensions"], cpu_seconds=int(limits.total_timeout),
                                                             prompt=Task(**json.loads(job["task_json"])).prompt)
                    await extension_stack.enter_async_context(runtime)
                    tools = runtime.tools
                loop = AgentLoop(self.profile.model, tools, limits=limits,
                                 context_limits=ContextLimits(**profile["context"]), session=store,
                                 checks=checks, effect_verifier=verifier)
            except (ValueError, TypeError) as exc:
                # 冻结契约与当前 p-ai 配置（如输出上限）不兼容时只让这项工作失败，不修改冻结记录。
                raise HarnessError("job_contract", "工作的执行契约与当前配置不兼容") from exc
            inner = asyncio.create_task(self._drive(loop, job, fresh), name=f"assistant-job-{job_id}")
            self.active_loop = loop
            self.active = (job_id, inner)
            try:
                state = await inner
            except asyncio.CancelledError:
                if job_id not in self.interrupted or asyncio.current_task().cancelling():
                    raise
                state = loop.state
        except (HarnessError, OSError, ValueError, TypeError) as exc:
            code = exc.code if isinstance(exc, HarnessError) else "job_io_error" if isinstance(exc, OSError) else "job_invalid_state"
            LOGGER.warning("job.failed job=%s code=%s", job_id, code)
            state = loop.state if loop is not None else None
            return self._facts(job, loop if state is not None else None, state, "failed", code)
        else:
            if state is None:
                # 运行在开始前就被中断，会话仍为空，下次在原路径重新开始。
                return self._facts(job, None, None, "cancelled", "interrupted")
            return self._facts(job, loop, state, state.status.value, state.stop_code)

    @staticmethod
    def _facts(job: dict, loop, state, status: str, stop_code: str | None) -> dict:
        """统一发布所需事实；answers 是会话中已交付的用户答复数，用于判断待交付答复是否已被消费。"""
        if state is None:
            return {"status": status, "stop_code": stop_code, "answer": None, "question": None, "question_id": None,
                    "model_calls": job["model_calls"], "usage": None, "answers": None,
                    "input_version": None, "reference_revision": None}
        question, question_id = pending_question(loop) if status == RunStatus.WAITING_INPUT.value else (None, None)
        from p_ai.runtime.tool_step import recovery_blocked
        return {"status": status, "stop_code": stop_code,
                "waiting_effect": bool(loop.effect_verifier is not None and recovery_blocked(loop)),
                "answer": state.final_answer if status == RunStatus.COMPLETED.value else None,
                "question": question, "question_id": question_id, "model_calls": state.model_calls,
                "usage": state.usage, "answers": len(state.user_answers), "input_version": state.input_version,
                "reference_revision": state.reference_context.revision if state.reference_context else None}

    async def _drive(self, loop, job: dict, fresh: bool):
        """新工作调用 run；已有会话先只读恢复，完成态直接返回，答复只交给它对应的待答问题。"""
        if fresh:
            packet = await self._reference(job["id"])
            loop.initialize(Task(**json.loads(job["task_json"])), reference_context=packet)
            latest = await self._reference(job["id"])
            current = loop.state.pending_reference or loop.reference_context
            if latest.revision > current.revision:
                loop.update_reference(latest)
            return await loop.resume()
        state = loop.restore()
        if loop.effect_verifier is not None and (loop.continuation.unknown_calls or
                loop.continuation.tool is not None and loop.continuation.tool.stage == "started"):
            await loop.reconcile_effects()
            from p_ai.runtime.tool_step import recovery_blocked
            if recovery_blocked(loop):
                return state  # 效果尚未证明时继续等待，不消耗模型额度或请求它猜测现场。
        if state.status == RunStatus.COMPLETED:
            return state
        packet = await self._reference(job["id"])
        current = state.pending_reference or state.reference_context
        if current is None or packet.revision > current.revision:
            loop.update_reference(packet)
        pending = loop.continuation.verification
        if pending is not None and pending.results:
            # 中断时尚未完成核验：先使过期程序证据和在途 verdict 失效，仍在原会话与原预算内返工。
            try:
                def recheck(connection):
                    """复用发布复核的相同文件和来源边界，避免恢复路径接受另一套较弱条件。"""
                    current = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone())
                    return publication_report(connection, current, {"answer": pending.candidate["answer"],
                                              "input_version": state.input_version, "reference_revision": packet.revision},
                                              self.paths(job["id"])[0], timestamp(self.clock()), clock=self.clock)
                await self.db.call(recheck)
            except HarnessError as exc:
                from p_ai.runtime.verification import reject
                loop.continuation.request = None
                reject(loop, "已保存的交付核验失效，请重新检查后提出完成：" + exc.code)
        # 答复只在会话答复数仍等于提问时的数目才交付：交付后计数随检查点增加，
        # 之后的暂停、崩溃或同文重复提问都不会再次交付同一条答复。
        if (job["answer"] is not None and state.status == RunStatus.WAITING_INPUT
                and len(state.user_answers) == job["question_answers"]):
            return await loop.resume(job["answer"], question_id=pending_question(loop)[1])
        return await loop.resume()

    async def _reference(self, job_id: str) -> ReferenceContext:
        """只加载已经提交的当前快照；恢复时通过显式更新入口记录与旧模型请求的版本差异。"""
        raw = await self.db.call(lambda c: c.execute("""SELECT r.context_json FROM jobs j JOIN job_references r
            ON r.job_id=j.id AND r.revision=j.reference_revision WHERE j.id=?""", (job_id,)).fetchone())
        if raw is None:
            raise HarnessError("reference_source_missing", "工作尚无可执行的参考修订，请先完成显式迁移")
        return ReferenceContext.from_dict(json.loads(raw[0]))

    def update_reference(self, job_id: str, packet: ReferenceContext) -> None:
        """可靠 outbox 完成后向当前 Loop 提交；已结束 Loop 的过时结果由发布复核处理。"""
        if (self.active is not None and self.active[0] == job_id and self.active_loop is not None
                and self.active_loop.state is not None and self.active_loop.state.status != RunStatus.COMPLETED):
            self.active_loop.update_reference(packet)

    def interrupt(self, job_id: str) -> None:
        """取消当前运行；AgentLoop 先保存检查点，未完成的工具保守记为未知效果。"""
        if self.active is not None and self.active[0] == job_id:
            self.interrupted.add(job_id)
            self.active[1].cancel()

    @property
    def current(self) -> str | None:
        """当前运行中的工作 ID，供状态变更后核对是否需要中断。"""
        return self.active[0] if self.active is not None else None


def purge_job_files(root: Path, job_id: str) -> None:
    """模型停用时也清理已撤回工作；只触及宿主生成的会话前缀和工作目录，不跟随链接。"""
    from personal_assistant.contracts import identifier
    identifier(job_id)
    sessions, workspace = root / "sessions", root / "workspaces" / job_id
    if sessions.exists():
        with directory(sessions, private=True) as parent:
            for name in os.listdir(parent):
                if name.startswith(job_id + ".") and name.endswith("jsonl"):
                    os.unlink(name, dir_fd=parent)
    if workspace.exists():
        with directory(workspace, private=True):
            shutil.rmtree(workspace)
