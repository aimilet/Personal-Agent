"""管理任务范围内的 MCP 连接与目录，调用仍由工具执行器批准且不自动重试。"""

import asyncio
import json
from typing import Any

from p_ai.context.resources import TaskResources
from p_ai.extensions.config import ServerConfig, fingerprint
from p_ai.mcp.catalog import page_catalog, validate_tool
from p_ai.mcp.schema import check_arguments, check_result
from p_ai.mcp.connection import Connection
from p_ai.mcp.results import redact, save_result
from p_ai.security.policy import AccessKind, PermissionPolicy
from p_ai.security.sandbox import BubblewrapSandbox
from p_ai.tools.executor import ToolError, ToolOutcome
from p_ai.tools.workspace import Workspace
from p_ai.common.validation import HarnessError, json_snapshot

CATEGORIES = {"tools": ("tools/list", "tools"), "resources": ("resources/list", "resources"),
              "templates": ("resources/templates/list", "resourceTemplates"), "prompts": ("prompts/list", "prompts")}


class McpHub:
    """单任务连接池；连接是临时资源，目录和已返回正文可随 JSONL 检查点恢复。"""

    def __init__(self, servers: tuple[ServerConfig, ...], policy: PermissionPolicy, resources: TaskResources,
                 *, cpu_seconds: int = 300) -> None:
        """只连接宿主配置的服务器，不接受模型或服务端提供的新连接地址。"""
        self.servers = {server.name: server for server in servers}
        self.policy, self.resources = policy, resources
        self.sandbox = BubblewrapSandbox(Workspace(policy), resources)
        self.cpu_seconds = cpu_seconds
        self.connections: dict[str, Connection] = {}
        self._generation = None

    @property
    def digest(self) -> str:
        """将服务器身份和权限边界绑定到工具目录的持久契约。"""
        return fingerprint({name: server.digest for name, server in self.servers.items()})

    def server(self, name: str) -> ServerConfig:
        """服务器别名不是 URL，未知名称不能触发出站连接。"""
        if name not in self.servers:
            raise ToolError("mcp_server_not_found", "没有配置这个 MCP 服务器")
        return self.servers[name]

    def state(self, name: str) -> dict[str, Any]:
        """所有可恢复元信息属于 TaskResources，不保留 HTTP 会话 ID 或认证值。"""
        return self.resources.extensions.setdefault("mcp", {}).setdefault(name, {"tools": {}, "pages": {}, "connections": 0, "dirty": False})

    def scope(self, method: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """批准同时绑定宿主服务器声明与当前工具定义摘要，不把注解当作权限。"""
        server = self.server(arguments["server"])
        server.credentials()  # 缺少认证在任何进程启动或出站请求之前明确报告。
        scope = server.scope(method, arguments)
        if method == "tools/call":
            tool = self.state(server.name)["tools"].get(arguments["name"])
            scope.update(catalog_ready=tool is not None, definition=fingerprint(tool) if tool else None,
                         description=(tool or {}).get("description", "")[:1024])
        return scope

    async def connection(self, name: str) -> tuple[Connection, dict[str, Any]]:
        """第一次获准调用才连接；记录重建事实，不宣称恢复了服务器自己的进程内存。"""
        active = self.policy._scope.get()
        if active is None or active[0].kind != AccessKind.MCP:
            raise HarnessError("mcp_not_authorized", "MCP 操作必须经过工具执行器授权")
        if self._generation is not None and self._generation is not self.resources.generation:
            raise HarnessError("mcp_task_changed", "MCP 连接不能跨任务复用，请重新创建扩展运行时")
        self._generation = self.resources.generation
        scope = json.loads(active[0].arguments_json)
        server = self.server(name)
        if scope.get("server") != name or scope.get("binding") != server.digest:
            raise HarnessError("mcp_scope_changed", "MCP 实际连接与获准服务器不一致")
        connection = self.connections.get(name)
        state = self.state(name)
        if connection is None or connection.closed:
            if connection is not None:
                await connection.close()
            def dirty():
                """服务端只能使缓存过期，不能修改宿主批准或工具参数。"""
                state["dirty"] = True
            connection = Connection(server, self.sandbox, active[0], self.cpu_seconds, dirty)
            self.connections[name] = connection
            state["connections"] += 1
        try:
            metadata = await asyncio.shield(connection.ready)
        except asyncio.CancelledError:
            await connection.close()
            raise
        return connection, {"server": name, **redact(metadata, server.secrets), "connection_recreated": state["connections"] > 1}

    def _save_catalog(self, name: str, category: str, cursor: str | None, result: dict[str, Any]) -> list[dict[str, Any]]:
        """目录规模先校验再替换，拒绝重复名称、非法 schema 和超大缓存。"""
        result = redact(result, self.server(name).secrets)
        key = CATEGORIES[category][1]
        items = result.get(key)
        if type(items) is not list or len(items) > 256:
            raise ToolError("mcp_catalog_limit", "MCP 单页目录无效或超过 256 项")
        state = self.state(name)
        if category == "tools":
            checked = [validate_tool(item) for item in items]
            if len({item["name"] for item in checked}) != len(checked):
                raise ToolError("invalid_mcp_catalog", "MCP 工具目录有重复名称")
            updated = {} if cursor is None else dict(state["tools"])
            updated.update((item["name"], item) for item in checked)
            if len(updated) > 256:
                raise ToolError("mcp_catalog_limit", "MCP 工具目录超过 256 项")
        else:
            checked, updated = json_snapshot(items, 1_048_576), state["tools"]
        next_cursor = result.get("nextCursor")
        if next_cursor is not None and (type(next_cursor) is not str or not 0 < len(next_cursor) <= 2048):
            raise ToolError("invalid_mcp_cursor", "MCP 分页游标类型或长度无效")
        page = {"cursor": cursor, "items": checked, "next_cursor": next_cursor}
        candidate = {**state, "tools": updated, "pages": {**state["pages"], category: page}, "dirty": False}
        json_snapshot(candidate, 2_097_152)
        json_snapshot({**self.resources.extensions, "mcp": {**self.resources.extensions.get("mcp", {}), name: candidate}}, 25_165_824)
        state.clear()
        state.update(candidate)
        return checked

    async def listing(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """原生 cursor 选择服务器页，offset 只翻看同一已保存页，不重复请求服务端。"""
        name, category = arguments["server"], arguments["category"]
        cursor, offset = arguments.get("cursor"), int(arguments.get("offset", 0))
        state = self.state(name)
        metadata: dict[str, Any] = {"server": name}
        if offset:
            page = state["pages"].get(category)
            if not page or page["cursor"] != cursor or state["dirty"]:
                raise ToolError("mcp_page_expired", "MCP 目录页未加载或已过期，请从 offset=0 重新查询")
            items = page["items"]
        else:
            connection, metadata = await self.connection(name)
            result = await connection.request(CATEGORIES[category][0], {"cursor": cursor})
            if "rpc_error" in result:
                raise ToolError("mcp_rpc_error", "MCP 服务器不支持目录操作或返回协议错误")
            items = self._save_catalog(name, category, cursor, result)
            page = state["pages"][category]
        return {**metadata, "category": category, "next_cursor": page["next_cursor"],
                **page_catalog(items, offset, int(arguments.get("limit", 12)), category),
                "notice": "工具注解不授予权限；使用 mcp_describe_tool 查看参数后调用。服务器内部状态不会由 Harness 自动恢复。"}

    def describe(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """只返回已发现定义，不访问网络；大型 schema 通过正文分页查看。"""
        self.server(arguments["server"])
        tool = self.state(arguments["server"])["tools"].get(arguments["name"])
        if tool is None:
            raise ToolError("mcp_tool_not_discovered", "先通过 mcp_list 发现工具")
        from p_ai.tools.workspace import text_page
        text = json.dumps(tool, ensure_ascii=False, separators=(",", ":"))
        return {"server": arguments["server"], "name": arguments["name"], "definition": fingerprint(tool),
                **text_page(text, int(arguments.get("offset", 0)), int(arguments.get("limit", 4000)))}

    async def _current_definition(self, connection: Connection, name: str, expected: dict[str, Any]) -> None:
        """实际工具调用之前重新核对定义；声明变更时更新目录并要求重新批准。"""
        cursor = None
        for _ in range(16):
            response = await connection.request("tools/list", {"cursor": cursor})
            items = self._save_catalog(connection.config.name, "tools", cursor, response)
            current = next((item for item in items if item["name"] == name), None)
            if current is not None:
                if fingerprint(current) != fingerprint(expected):
                    raise ToolError("mcp_definition_changed", "MCP 工具定义发生变化，本次未调用；请重新查看定义并申请")
                return
            cursor = response.get("nextCursor")
            if not cursor:
                break
        raise ToolError("mcp_definition_changed", "MCP 工具已移除或无法在有界目录内确认，本次未调用")

    async def invoke(self, method: str, arguments: dict[str, Any]) -> ToolOutcome:
        """先验证参数和预留正文额度，业务 RPC 只发一次；传输失败交给 Loop 标记 unknown。"""
        name = arguments["server"]
        expected = None
        if method == "tools/call":
            expected = self.state(name)["tools"].get(arguments["name"])
            if expected is None:
                raise ToolError("mcp_tool_not_discovered", "请先发现并查看工具定义")
            await check_arguments(expected, arguments.get("arguments", {}))
        connection, metadata = await self.connection(name)
        if expected is not None:
            await self._current_definition(connection, arguments["name"], expected)
        lease, limit = self.resources.reserve_document()
        try:
            result = await connection.request(method, arguments)
            valid = expected is None or await check_result(expected, result)
            outcome = save_result(self.resources, lease, limit, result, {**metadata, "method": method}, self.server(name).secrets)
            if not valid:
                return ToolOutcome("error", outcome.output, "invalid_mcp_result",
                                   "MCP 已响应，但结构化结果未通过有界输出 schema 校验；原结果已保存，不能为此自动重试")
            return outcome
        finally:
            self.resources.release_output(lease)

    async def close(self) -> None:
        """暂停或结束运行时关闭全部连接，stdio 子进程与 SDK 上下文一并回收。"""
        await asyncio.gather(*(connection.close() for connection in self.connections.values()))
        self.connections.clear()
