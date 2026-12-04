"""在 CLI/宿主边界组合 Skill 与 MCP，运行暂停或退出时统一释放连接。"""

from pathlib import Path

from p_ai.extensions.config import ExtensionConfig
from p_ai.mcp.hub import McpHub
from p_ai.mcp.tools import mcp_tools
from p_ai.skills.registry import SkillRegistry
from p_ai.skills.tools import skill_tools
from p_ai.tools.executor import ToolExecutor
from p_ai.common.validation import HarnessError


class ExtensionRuntime:
    """每个任务一个实例；基础执行器与扩展共享权限策略和 TaskResources。"""

    def __init__(self, base: ToolExecutor, config: ExtensionConfig, *, roots: tuple[Path, ...],
                 selected: list[str] | tuple[str, ...] = (), disabled: list[str] | tuple[str, ...] = (),
                 prompt: str = "", cpu_seconds: int = 300) -> None:
        """准备清单和冻结绑定，不在构造函数中启动 MCP 进程或发送网络请求。"""
        if base.permissions is None:
            raise ValueError("扩展运行时需要宿主权限策略")
        try:
            self.disabled = tuple(disabled)
            self.skills = SkillRegistry(base.permissions, base.resources, roots, disabled=self.disabled)
            self.selected = self.skills.selected_names(list(selected), prompt)
        except OSError as exc:
            raise HarnessError("skill_discovery_failed", "无法读取 Skill 目录或文件") from exc
        self.mcp = McpHub(config.servers, base.permissions, base.resources, cpu_seconds=cpu_seconds)
        self.config = config
        self.base = base
        self.tools = base.with_tools([*skill_tools(self.skills, self.selected), *mcp_tools(self.mcp)], bootstrap=self.bootstrap)

    @property
    def metadata(self) -> dict:
        """只记录配置位置、技能目录与用户选择，不保存环境或认证值。"""
        return {"config": str(self.config.path) if self.config.path else None,
                "skill_roots": [str(root) for root in self.skills.roots], "selected_skills": list(self.selected),
                **({"disabled_skills": list(self.disabled)} if self.disabled else {})}

    async def bootstrap(self) -> dict:
        """元信息渐进披露；只有用户显式选择的技能在首个模型请求前直接加载。"""
        project = await self.base.bootstrap() if self.base.bootstrap else {}
        if self.skills.skills:
            project["skills"] = {**self.skills.catalog(limit=6), "selected": [self.skills.preload(name) for name in self.selected],
                                 "activation_tool": "load_skill"}
        if self.mcp.servers:
            project["mcp_servers"] = [{"name": server.name, "transport": server.transport,
                                        "description": server.description[:160]} for server in self.mcp.servers.values()]
        return project

    async def __aenter__(self):
        """连接保持惰性，仅在已授权工具请求中创建。"""
        return self

    async def __aexit__(self, *args):
        """结束、异常和人工等待都回收本次运行的连接。"""
        await self.mcp.close()
