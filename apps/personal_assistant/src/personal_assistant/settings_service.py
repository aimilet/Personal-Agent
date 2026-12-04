"""统一设置的宿主服务；复用原配置校验及私有原子写入，UI 只接收脱敏视图和版本回执。"""

import asyncio
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from p_ai.app.config import default_config, parse_config
from p_ai.app.paths import UserPaths
from p_ai.app.storage import directory, file_lock, publish_json, read_json, revision
from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.context.resources import TaskResources
from p_ai.extensions.config import ExtensionConfig
from p_ai.extensions.runtime import ExtensionRuntime
from p_ai.mcp.results import redact
from p_ai.security.policy import AccessKind, PermissionPolicy
from p_ai.skills.registry import SkillRegistry
from p_ai.tools.coding import make_coding_tools
from personal_assistant.config import Settings, checked_path

LOGGER = logging.getLogger(__name__)
ASSISTANT_EDITABLE = {
    "timezone", "daily_model_calls", "event_attempts", "model_timeout", "max_output_tokens", "context_bytes",
    "daily_suggestions", "cooldown_seconds", "suggestion_lifetime_hours", "quiet_start_hour", "quiet_end_hour",
    "preference_prior", "daily_job_calls", "job_model_calls", "job_seconds", "job_tool_seconds", "analysis_reasoning_effort",
}


class SettingsService:
    """普通保存原子发布一个文件，移除服务先撤销授权；版本与文件锁阻止窗口及 CLI 互相覆盖。"""

    def __init__(self, root: Path, *, workspace: Path):
        """路径来自宿主启动参数，窗口不能将任意文件选为写入目标。"""
        self.root, self.workspace = root, workspace.resolve()
        self.assistant_path = root / "assistant.json"
        self.test_lock = asyncio.Lock()

    def assistant(self) -> tuple[dict, Settings]:
        """读取真实持久策略；不能用启动时的默认值覆盖后来保存的字段。"""
        raw = read_json(self.assistant_path)
        if not set(raw).issubset(Settings.__dataclass_fields__) or "version" not in raw:
            raise HarnessError("invalid_assistant_config", "助理配置包含未知字段或缺少版本")
        return raw, Settings(**raw)

    def configuration(self) -> tuple[dict, str, object]:
        """未配置模型的首次设置提供空表单；只有明确保存时才创建缺失配置文件。"""
        _, settings = self.assistant()
        path = checked_path(settings.p_ai_config)
        if os.path.lexists(path):
            raw = read_json(path)
            expected = revision(raw)
        else:
            raw, expected = default_config(), "missing"
        return raw, expected, parse_config(raw, path, workspace=self.workspace)

    def snapshot(self) -> dict:
        """密钥和静态环境值不返回窗口；保留是否已配置的信息用于安全编辑。"""
        assistant, settings = self.assistant()
        raw, expected, config = self.configuration()
        model = raw.get("model")
        model_view = {key: value for key, value in (model or {}).items() if key != "api_key"}
        model_view["api_key_set"] = bool(model)
        servers = []
        for server in config.extensions.servers:
            value = raw["mcpServers"][server.name]
            servers.append({"name": server.name, "definition": {key: item for key, item in value.items() if key != "env"},
                            "inline_environment_names": sorted(value.get("env", {})),
                            "binding": server.digest, "authorized": settings.mcp_permissions.get(server.name) == server.digest})
        return {"configuration_revision": expected, "assistant_revision": revision(assistant),
                "model": model_view, "servers": servers, "skills": config.skills,
                "assistant": {name: getattr(settings, name) for name in ASSISTANT_EDITABLE}}

    def _publish(self, path, expected, change, validate):
        """先校验整份新值再发布；失败或过期版本均保留原配置，文件始终是 0600。"""
        lock = ".assistant-settings.lock" if path == self.assistant_path else ".init.lock"
        with directory(path.parent, create=True) as parent, file_lock(parent, lock):
            exists = os.path.lexists(path)
            old = read_json(path) if exists else default_config()
            if (revision(old) if exists else "missing") != expected:
                raise HarnessError("config_changed", "设置已被其他窗口或命令修改，草稿已保留；请重新加载后保存")
            new = json_snapshot(change(old), 262144)
            validate(new)
            if not publish_json(path, new, expected=revision(old) if exists else None):
                raise HarnessError("config_changed", "设置在保存前已创建，请重新加载")
        LOGGER.info("settings.saved section=%s", "assistant" if path == self.assistant_path else "configuration")

    def save(self, section: str, expected: str, values):
        """模型和扩展用于下次宿主启动；已冻结的工作预算与执行契约不被重新赋值。"""
        if section == "assistant":
            if type(values) is not dict or not set(values).issubset(ASSISTANT_EDITABLE):
                raise HarnessError("invalid_assistant_config", "只允许修改界面列出的预算和助理策略")
            self._publish(self.assistant_path, expected, lambda old: {**old, **values}, lambda new: Settings(**new))
        else:
            _, _, config = self.configuration()
            def change(old):
                """空密钥输入由 UI 省略；后台只在原模型存在时保留其已保存的凭据。"""
                if section == "model":
                    if type(values) is not dict:
                        raise HarnessError("invalid_config", "模型设置必须是对象")
                    key = (old.get("model") or {}).get("api_key")
                    value = {**({"api_key": key} if key is not None else {}), **values}
                elif section == "skills":
                    value = values
                else:
                    raise HarnessError("invalid_config", "未知设置区块")
                return {**old, section: value}
            def validate(new):
                """预加载项必须仍在新目录中；移除目录时不能保存一个直到执行才发现失效的选择。"""
                parsed = parse_config(new, config.path, workspace=self.workspace)
                if section == "skills" and parsed.skills["enabled"] and parsed.skills["preload"]:
                    roots = (self.workspace / ".agents" / "skills", UserPaths.discover().skills,
                             *(Path(path) for path in parsed.skills["directories"]))
                    try:
                        registry = SkillRegistry(PermissionPolicy(self.workspace, protected_paths=self.protected(parsed)),
                                                 TaskResources(), tuple(roots), disabled=tuple(parsed.skills["disabled"]))
                        registry.selected_names(parsed.skills["preload"], "")
                    except OSError as exc:
                        raise HarnessError("skill_discovery_failed", "无法验证预加载 Skill 的目录或文件") from exc
            self._publish(config.path, expected, change, validate)
        return self.snapshot()

    def save_server(self, expected, name, definition, original_name=None):
        """编辑已存在服务时保留未展示的静态环境；重命名不能覆盖另一项服务。"""
        _, _, config = self.configuration()
        def change(old):
            """所有命令、端点、认证来源和路径交给原 MCP 解析器检查。"""
            servers = dict(old.get("mcpServers", {}))
            if original_name is not None and original_name not in servers:
                raise HarnessError("config_changed", "原 MCP 服务已不存在，请重新加载")
            if name in servers and name != original_name:
                raise HarnessError("mcp_name_exists", "已有同名 MCP 服务，请使用其他名称")
            value = dict(json_snapshot(definition, 32768))
            if original_name is not None:
                previous = servers.pop(original_name)
                if "env" not in value and previous.get("env") and value.get("transport", "stdio") == "stdio":
                    value["env"] = previous["env"]
            servers[name] = value
            return {**old, "mcpServers": servers}
        self._publish(config.path, expected, change, lambda new: parse_config(new, config.path, workspace=self.workspace))
        return self.snapshot()

    def remove_server(self, expected, name):
        """先撤销服务授权再移除声明，重新添加同名定义不能复活旧授权。"""
        _, _, config = self.configuration()
        with directory(config.path.parent) as parent, file_lock(parent, ".init.lock"):
            old = read_json(config.path)
            if revision(old) != expected:
                raise HarnessError("config_changed", "MCP 设置已变化，请重新加载")
            servers = dict(old.get("mcpServers", {}))
            if name not in servers:
                raise HarnessError("config_changed", "该 MCP 服务已不存在，请重新加载")
            servers.pop(name)
            new = {**old, "mcpServers": servers}
            parse_config(new, config.path, workspace=self.workspace)
            with directory(self.root) as assistant_parent, file_lock(assistant_parent, ".assistant-settings.lock"):
                assistant, _ = self.assistant()
                grants = dict(assistant.get("mcp_permissions", {}))
                revoked = name in grants
                if revoked:
                    grants.pop(name)
                    publish_json(self.assistant_path, {**assistant, "mcp_permissions": grants}, expected=revision(assistant))
                try:
                    publish_json(config.path, new, expected=revision(old))
                except HarnessError:
                    if revoked:
                        raise HarnessError("settings_remove_incomplete", "后台授权已撤销，服务配置尚未移除；请重新加载后重试") from None
                    raise
        LOGGER.info("settings.server_removed")
        return self.snapshot()

    def authorize_server(self, expected, assistant_expected, name, allowed):
        """用户明确授权当前定义；持有配置锁核对后单独发布授权，不把连接测试当作授权。"""
        _, actual, config = self.configuration()
        with directory(config.path.parent) as parent, file_lock(parent, ".init.lock"):
            raw = read_json(config.path)
            if actual != expected or revision(raw) != expected:
                raise HarnessError("config_changed", "MCP 服务定义已变化，请重新加载后授权")
            checked = parse_config(raw, config.path, workspace=self.workspace)
            servers = {server.name: server.digest for server in checked.extensions.servers}
            if name not in servers:
                raise HarnessError("mcp_server_not_found", "该 MCP 服务已不存在")
            def change(old):
                """清理已失效的授权；任何定义变化都不能沿用旧摘要放宽访问范围。"""
                grants = {key: binding for key, binding in old.get("mcp_permissions", {}).items() if servers.get(key) == binding}
                if allowed:
                    grants[name] = servers[name]
                else:
                    grants.pop(name, None)
                return {**old, "mcp_permissions": grants}
            self._publish(self.assistant_path, assistant_expected, change, lambda new: Settings(**new))
        return self.snapshot()

    def skill_catalog(self, expected) -> dict:
        """发现全部可管理技能，包括停用项；只读取元信息，不预加载正文或执行脚本。"""
        _, actual, config = self.configuration()
        if actual != expected:
            raise HarnessError("config_changed", "技能配置已变化，请重新加载")
        roots = (self.workspace / ".agents" / "skills", UserPaths.discover().skills,
                 *(Path(path) for path in config.skills["directories"]))
        policy = PermissionPolicy(self.workspace, protected_paths=self.protected(config))
        try:
            registry = SkillRegistry(policy, TaskResources(), tuple(roots))
        except OSError as exc:
            raise HarnessError("skill_discovery_failed", "无法读取 Skill 目录或文件") from exc
        return {"roots": [str(root) for root in registry.roots], "skills": [
            {"name": name, "description": skill.metadata.description, "path": str(skill.path),
             "enabled": config.skills["enabled"] and name not in config.skills["disabled"],
             "preload": name in config.skills["preload"]} for name, skill in sorted(registry.skills.items())],
            "shadowed_names": registry.shadowed[:32]}

    def protected(self, config) -> tuple[Path, ...]:
        """测试和技能目录发现同样排除模型、应用状态、会话及凭据。"""
        return (*config.protected_paths, *UserPaths.discover().protected(config.path), self.assistant_path,
                self.root / "state", self.root / "notes", self.root / "sessions", self.root / "workspaces")

    async def test_server(self, expected, name) -> dict:
        """在真实沙箱中初始化并读取工具目录；全程不发送 tools/call，不写后台授权。"""
        if self.test_lock.locked():
            raise HarnessError("mcp_test_busy", "已有 MCP 连接测试正在运行，请稍后再试")
        async with self.test_lock:
            _, actual, config = self.configuration()
            if actual != expected:
                raise HarnessError("config_changed", "MCP 服务定义已变化，请重新加载后测试")
            server = next((item for item in config.extensions.servers if item.name == name), None)
            if server is None:
                raise HarnessError("mcp_server_not_found", "该 MCP 服务已不存在")
            async def approve(request):
                """测试按钮只批准当前服务的 tools/list 范围，不能转为其他业务调用。"""
                scope = json.loads(request.arguments_json)
                return request.kind == AccessKind.MCP and scope.get("server") == name and scope.get("binding") == server.digest and scope.get("method") == "tools/list"
            try:
                with TemporaryDirectory(prefix="assistant-mcp-test-") as temporary:
                    base = make_coding_tools(Path(temporary), protected_paths=self.protected(config), approve=approve,
                                             resources=TaskResources(), mode="default")
                    async with asyncio.timeout(25), ExtensionRuntime(base, ExtensionConfig(config.path, (), (server,)), roots=()) as runtime:
                        args = {"server": name, "category": "tools", "limit": 20}
                        prepared = runtime.tools.prepare("mcp_list", args)
                        authorized = await runtime.tools.authorize(prepared, force_approval=True)
                        outcome = await runtime.tools.execute(authorized)
                        if outcome.status != "success":
                            raise HarnessError(outcome.error_code or "mcp_test_failed", outcome.message or "MCP 连接测试未成功")
                        result = redact(outcome.output, (*config.secrets, *server.env.values()))
                        return {"server": name, "binding": server.digest, "tools": result["items"], "total": result["total"],
                                "next_cursor": result["next_cursor"], "next_offset": result["next_offset"],
                                "business_tools_called": False}
            except TimeoutError:
                raise HarnessError("mcp_test_timeout", "MCP 连接测试超时，未调用业务工具") from None
