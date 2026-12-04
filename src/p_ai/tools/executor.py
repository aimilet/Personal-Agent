"""管理工具注册、参数校验和实际执行；Loop 在此边界之外负责调度与取消。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import re
from contextlib import asynccontextmanager
from typing import Any

from jsonschema import Draft202012Validator, SchemaError

from p_ai.security.policy import AccessKind, ApprovalHandler, PermissionDecision, PermissionPolicy, PermissionRequest
from p_ai.context.resources import ResourceError, TaskResources
from p_ai.common.validation import HarnessError, ProtocolError, bounded_text, json_snapshot, validate_schema


class ToolError(HarnessError):
    """工具主动声明的可恢复业务失败，message 必须是可向模型公开的说明。"""


@dataclass(frozen=True)
class Tool:
    """工具描述与参数 schema 共用一个定义，handler 必须遵守异步取消契约。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[Any]]
    access: AccessKind = AccessKind.LOCAL
    inspection: bool = False
    scope: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    binding: dict[str, Any] = field(default_factory=dict)
    parallel_safe: bool = False

    def __post_init__(self) -> None:
        """启动时校验工具配置，禁止隐含的远程 schema 解析。"""
        if type(self.name) is not str or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.name) is None:
            raise ValueError("工具名称必须是小写字母开头的标识符")
        bounded_text(self.description, "工具描述", 2048)
        schema = json_snapshot(self.parameters, 8192)
        if type(schema) is not dict or schema.get("type") != "object" or schema.get("additionalProperties") is not False:
            raise ValueError("工具参数必须声明拒绝额外字段的 object schema")

        def check_local(node: Any) -> None:
            """首版使用内联 schema，避免校验工具参数时产生网络访问。"""
            if type(node) is dict:
                if "$ref" in node or "$dynamicRef" in node:
                    raise ValueError("工具 schema 必须内联，不能使用引用")
                for value in node.values():
                    check_local(value)
            elif type(node) is list:
                for value in node:
                    check_local(value)

        check_local(schema)
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as exc:
            raise ValueError("工具 schema 定义无效") from exc
        if not callable(self.handler):
            raise ValueError("工具必须提供异步 handler")
        if not isinstance(self.access, AccessKind):
            raise ValueError("工具访问类别必须由宿主明确注册")
        if type(self.parallel_safe) is not bool or (self.parallel_safe and self.access not in (AccessKind.LOCAL, AccessKind.READ)):
            raise ValueError("并行工具必须由宿主明确登记为只读或纯计算")
        if type(self.inspection) is not bool or (self.inspection and self.access != AccessKind.READ):
            raise ValueError("现场检查必须是宿主明确注册的只读工具")
        if self.scope is not None and not callable(self.scope):
            raise ValueError("权限范围必须由宿主函数生成")
        if self.access in (AccessKind.MCP, AccessKind.REMOTE) and self.scope is None:
            raise ValueError("外部服务工具必须由宿主生成服务器和调用范围")
        object.__setattr__(self, "binding", json_snapshot(self.binding, 8192))
        object.__setattr__(self, "parameters", schema)


@dataclass(frozen=True)
class PreparedTool:
    """将已校验参数和工具实现绑定，保证调用过程使用同一份定义。"""

    tool: Tool
    arguments_json: str
    owner: object

    @property
    def arguments(self) -> dict[str, Any]:
        """每次返回独立参数，批准展示后不能经由可变字典替换实际命令。"""
        return json.loads(self.arguments_json)


@dataclass(frozen=True)
class AuthorizedTool:
    """仅执行器签发的一次性授权；批准结果与已冻结的调用绑定。"""

    prepared: PreparedTool
    decision: PermissionDecision
    nonce: object
    request: PermissionRequest
    explicit_approval: bool = False


@dataclass(frozen=True)
class ToolOutcome:
    """执行器产生的成功或可恢复失败；无法收敛的异常由 Loop 记录为 unknown。"""

    status: str
    output: Any = None
    error_code: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class AdmissionRequest:
    """交给宿主业务准入的冻结调用；原权限已判定，准入只能拒绝，不能放宽范围。"""

    call_id: str
    tool: str
    access: AccessKind
    arguments_json: str
    permission: PermissionRequest

    @property
    def arguments(self) -> dict[str, Any]:
        """返回独立副本，回调无法改写随后传给 handler 的参数。"""
        return json.loads(self.arguments_json)


# 正常返回 None 表示准入；抛出 ToolError 表示明确拒绝且未执行；其他异常向上停止运行。
Admission = Callable[[AdmissionRequest], Awaitable[None]]


class ToolExecutor:
    """串行调度由 Loop 保证；执行器只调用显式注册的 Python 函数。"""

    def __init__(
        self, tools: list[Tool] | tuple[Tool, ...] = (), *,
        permissions: PermissionPolicy | None = None, approve: ApprovalHandler | None = None,
        resources: TaskResources | None = None,
        bootstrap: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        runtime=None, admission: Admission | None = None,
    ) -> None:
        """构建固定注册表；外部访问工具缺少策略时拒绝执行。"""
        if admission is not None and not callable(admission):
            raise ValueError("业务准入必须是宿主注册的异步函数")
        self._tools: dict[str, Tool] = {}
        self.permissions, self.approve = permissions, approve
        self.resources = resources if resources is not None else TaskResources()
        self.bootstrap = bootstrap
        self.runtime = runtime
        self.admission = admission
        self._owner = object()
        self._authorizations: dict[object, AuthorizedTool] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError("工具名称不能重复")
            self._tools[tool.name] = tool

    def catalog(self) -> list[dict[str, Any]]:
        """为模型生成独立目录快照，不暴露函数或执行器内部对象。"""
        return json_snapshot([{"name": tool.name, "description": tool.description,
                               "parameters": tool.parameters} for tool in self._tools.values()])

    def execution_contract(self) -> list[dict[str, Any]]:
        """会话同时绑定工具目录和宿主声明的访问类别，模型不能升级旧调用的能力。"""
        return [{**item, "access": self._tools[item["name"]].access.value,
                 "inspection": self._tools[item["name"]].inspection,
                 "parallel_safe": self._tools[item["name"]].parallel_safe,
                 **({"binding": self._tools[item["name"]].binding} if self._tools[item["name"]].binding else {})}
                for item in self.catalog()]

    def with_tools(self, additional: list[Tool], *, bootstrap=None) -> 'ToolExecutor':
        """启动前组合固定工具表；返回独立执行器，不能热修改已签发的授权，也不丢失业务准入。"""
        combined = ToolExecutor([*self._tools.values(), *additional], permissions=self.permissions, approve=self.approve,
                                resources=self.resources, bootstrap=bootstrap if bootstrap is not None else self.bootstrap,
                                runtime=self.runtime, admission=self.admission)
        if self.runtime is not None:
            self.runtime.executor = combined
        return combined

    def is_inspection(self, name: str) -> bool:
        """消费已有结果不必重新构造参数，避免把已脱敏历史误当作待执行请求。"""
        if name not in self._tools:
            raise ProtocolError("unknown_tool", "会话引用了未注册工具")
        return self._tools[name].inspection

    def prepare(self, name: str, arguments: dict[str, Any]) -> PreparedTool:
        """在任何工具副作用发生前校验名称、JSON 边界和同一份参数 schema。"""
        if type(name) is not str or name not in self._tools:
            raise ProtocolError("unknown_tool", "模型请求了未注册工具")
        tool = self._tools[name]
        args = json_snapshot(arguments, 16_384)
        validate_schema(args, tool.parameters, "工具参数")
        return PreparedTool(tool, json.dumps(args, ensure_ascii=False), self._owner)

    def permission(self, prepared: PreparedTool) -> tuple[PermissionRequest, PermissionDecision]:
        """返回运行时权限判断；普通内存计算与显式外部访问分开注册。"""
        if prepared.owner is not self._owner or self._tools.get(prepared.tool.name) is not prepared.tool:
            raise ProtocolError("invalid_prepared_tool", "调用不属于当前工具执行器")
        process_query = (prepared.tool.name == "write_stdin" and not prepared.arguments.get("chars")
                         and not prepared.arguments.get("close_stdin"))
        if (not process_query and prepared.tool.access in (AccessKind.WRITE, AccessKind.COMMAND, AccessKind.MCP, AccessKind.PATCH, AccessKind.PROCESS, AccessKind.REMOTE)
                and any(not item["complete"] for item in self.resources.extensions.get("skills", {}).values())):
            return (PermissionRequest(prepared.tool.name, prepared.tool.access, "."),
                    PermissionDecision("deny", "skill_incomplete", "已选择的 Skill 尚未完整加载，请继续 load_skill 的下一页"))
        if prepared.tool.access == AccessKind.LOCAL:
            return PermissionRequest(prepared.tool.name, AccessKind.LOCAL, "."), PermissionDecision("allow")
        if self.permissions is None:
            return (PermissionRequest(prepared.tool.name, prepared.tool.access, "."),
                    PermissionDecision("deny", "permission_denied", "外部访问工具缺少宿主权限策略"))
        try:
            arguments = prepared.tool.scope(prepared.arguments) if prepared.tool.scope else prepared.arguments
        except (ToolError, ResourceError) as exc:
            if prepared.tool.access not in (AccessKind.PATCH, AccessKind.PROCESS) and prepared.tool.name != "exec_command":
                raise
            return PermissionRequest(prepared.tool.name, prepared.tool.access, "."), PermissionDecision("deny", exc.code, str(exc))
        return self.permissions.inspect(prepared.tool.name, prepared.tool.access, json_snapshot(arguments, 32_768))

    async def authorize(self, prepared: PreparedTool, *, force_approval: bool = False) -> AuthorizedTool:
        """在工具超时之外等待宿主答复；没有批准通道、拒绝或非布尔批准均不放行。"""
        request, decision = self.permission(prepared)
        explicit = False
        if decision.action == "ask" or (force_approval and decision.action != "deny"):
            approved = await self.approve(request) if self.approve is not None else None
            if approved is not None and type(approved) is not bool:
                raise HarnessError("invalid_approval", "批准通道必须返回布尔决定或尚未回答")
            explicit = approved is True
            decision = (PermissionDecision("ask", "approval_required", "等待用户明确批准") if approved is None else
                        PermissionDecision("allow") if approved else
                        PermissionDecision("deny", "permission_denied", "本次操作未获用户批准；不能改写操作绕过拒绝"))
        authorized = AuthorizedTool(prepared, decision, object(), request, explicit)
        self._authorizations[authorized.nonce] = authorized
        return authorized

    def revoke(self, authorized: AuthorizedTool) -> None:
        """调用取消或退出时撤销尚未消费的批准，防止残留授权被复用。"""
        self._authorizations.pop(authorized.nonce, None)

    def restore_authorization(self, prepared: PreparedTool, request: PermissionRequest,
                              explicit: bool) -> AuthorizedTool | None:
        """只复用已落盘、范围仍相同的批准；路径或策略变化必须重新进行权限判断。"""
        current, decision = self.permission(prepared)
        if current != request or decision.action == "deny" or (decision.action == "ask" and not explicit):
            return None
        authorized = AuthorizedTool(prepared, PermissionDecision("allow"), object(), current, explicit)
        self._authorizations[authorized.nonce] = authorized
        return authorized

    async def execute(self, authorized: AuthorizedTool) -> ToolOutcome:
        """先消费一次性授权再执行，直接传入未批准调用或重复执行都被拒绝。"""
        if (not isinstance(authorized, AuthorizedTool)
                or self._authorizations.pop(authorized.nonce, None) is not authorized):
            raise ProtocolError("invalid_authorization", "执行需要当前执行器签发的未使用授权")
        prepared = authorized.prepared
        request, current = self.permission(prepared)
        if request != authorized.request:
            return ToolOutcome("error", error_code="permission_changed", message="实际路径或权限范围在批准后改变，请重新申请")
        decision = current if current.action == "deny" else authorized.decision
        if decision.action != "allow":
            return ToolOutcome("error", error_code=decision.code, message=decision.message)
        try:
            async with self.execution_scope(prepared):
                # 准入位于执行门之后、handler 之前；在它之前提交的暂停或撤销一定能拒绝本次调用。
                if self.admission is not None:
                    call_id = self.runtime.current[0] if self.runtime is not None else "direct"
                    verdict = await self.admission(AdmissionRequest(
                        call_id, prepared.tool.name, prepared.tool.access, prepared.arguments_json, request))
                    if verdict is not None:
                        raise HarnessError("invalid_admission", "业务准入只能正常返回或以 ToolError 拒绝")
                if self.permissions is None:
                    output = await prepared.tool.handler(json_snapshot(prepared.arguments, 16_384))
                else:
                    with self.permissions.activate(request, authorized.explicit_approval):
                        output = await prepared.tool.handler(json_snapshot(prepared.arguments, 16_384))
            if isinstance(output, ToolOutcome):
                if output.status not in ("success", "error"):
                    raise ProtocolError("invalid_tool_outcome", "工具只能返回已知成功或业务错误，未知效果由运行器处理")
                if output.error_code is not None:
                    bounded_text(output.error_code, "工具错误代码", 64)
                if output.message is not None:
                    bounded_text(output.message, "工具错误说明", 2048)
                return ToolOutcome(output.status, json_snapshot(output.output, 16_384), output.error_code, output.message)
            return ToolOutcome("success", output=json_snapshot(output, 16_384))
        except (ToolError, ResourceError) as exc:
            bounded_text(exc.code, "工具错误代码", 64)
            bounded_text(str(exc), "工具错误说明", 2048)
            return ToolOutcome("error", error_code=exc.code, message=str(exc))

    @asynccontextmanager
    async def execution_scope(self, prepared):
        """纯离线执行器无需任务运行时；coding 与编排使用同一个执行门。"""
        if self.runtime is None:
            yield
        else:
            async with self.runtime.execution(prepared):
                yield
