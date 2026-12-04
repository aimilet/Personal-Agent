"""后台工作的通用扩展快照；复用 Harness 的 Skill/MCP 运行时，恢复只装配原工作绑定的服务与技能范围。"""

from dataclasses import dataclass, field, replace
from pathlib import Path

from p_ai.app.paths import UserPaths
from p_ai.common.validation import HarnessError
from p_ai.extensions.config import ExtensionConfig, parse_extensions, path_list
from p_ai.extensions.runtime import ExtensionRuntime


@dataclass(frozen=True)
class JobExtensions:
    """宿主启动时捕获声明和认证；持久快照只保存身份及范围，不复制密钥或环境值。"""

    config: ExtensionConfig = field(repr=False)
    workspace: Path
    roots: tuple[Path, ...]
    selected: tuple[str, ...]
    disabled: tuple[str, ...]
    declarations: dict = field(repr=False)

    def freeze(self) -> dict:
        """首次领取时冻结扩展范围；以后新增服务不会自动出现在已有工作的工具表里。"""
        return {"config": str(self.config.path), "workspace": str(self.workspace),
                "servers": {server.name: server.digest for server in self.config.servers},
                "skill_roots": [str(root) for root in self.roots], "selected_skills": list(self.selected),
                "disabled_skills": list(self.disabled)}

    def runtime(self, base, saved: dict, *, cpu_seconds: int, prompt: str = "") -> ExtensionRuntime:
        """服务器删除或定义变更时拒绝恢复；技能内容还由原 JSONL 工具契约核对。"""
        fields = {"config", "workspace", "servers", "skill_roots", "selected_skills", "disabled_skills"}
        if (type(saved) is not dict or set(saved) != fields or saved["config"] != str(self.config.path)
                or type(saved["workspace"]) is not str or not Path(saved["workspace"]).is_absolute()
                or type(saved["servers"]) is not dict
                or type(saved["selected_skills"]) is not list or len(saved["selected_skills"]) > 4
                or type(saved["disabled_skills"]) is not list or len(saved["disabled_skills"]) > 256
                or any(type(name) is not str or not 1 <= len(name) <= 64
                       for name in [*saved["selected_skills"], *saved["disabled_skills"]])):
            raise HarnessError("job_extensions_changed", "工作的扩展快照无效或配置位置已改变，未替换原执行契约")
        # 用原工作区解释相对 cwd 和挂载，宿主从另一目录重启不会改变旧服务的真实范围。
        resolved = parse_extensions({"mcpServers": self.declarations}, Path(saved["workspace"]), path=self.config.path)
        credentials = {server.name: server.environment for server in self.config.servers}
        current = {server.name: replace(server, environment=credentials[server.name]) for server in resolved.servers}
        if any(name not in current or current[name].digest != binding for name, binding in saved["servers"].items()):
            raise HarnessError("job_extensions_changed", "工作绑定的 MCP 服务已移除或改变，未继续执行")
        roots = tuple(Path(path) for path in path_list(saved["skill_roots"], "工作 Skill 目录", self.workspace))
        config = ExtensionConfig(self.config.path, (), tuple(current[name] for name in saved["servers"]))
        return ExtensionRuntime(base, config, roots=roots, selected=saved["selected_skills"],
                                disabled=saved["disabled_skills"], prompt=prompt, cpu_seconds=cpu_seconds)


def from_config(config, *, workspace: Path) -> JobExtensions:
    """工作产物仍在私有目录；项目技能与相对 MCP 路径以宿主启动工作区解释。"""
    paths = UserPaths.discover()
    roots = (workspace / ".agents" / "skills", paths.skills, *(Path(path) for path in config.skills["directories"]))
    return JobExtensions(config.extensions, workspace.resolve(), tuple(root.resolve() for root in roots) if config.skills["enabled"] else (),
                         tuple(config.skills["preload"]) if config.skills["enabled"] else (),
                         tuple(config.skills["disabled"]), config.raw.get("mcpServers", {}))
