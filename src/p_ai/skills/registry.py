"""发现并固定 Skill 清单，按请求读取正文与配套文件；激活记录保存在任务资源中。"""

from dataclasses import dataclass
from itertools import islice
import os
from pathlib import Path
import re
import stat
from typing import Any

from p_ai.context.resources import TaskResources
from p_ai.extensions.config import fingerprint
from p_ai.security.policy import AccessKind, PermissionPolicy
from p_ai.skills.parser import SkillMetadata, parse_skill
from p_ai.tools.executor import ToolError
from p_ai.tools.workspace import FileData, Workspace, text_page
from p_ai.common.validation import HarnessError

MAX_SKILL_BYTES = 65_536


@dataclass(frozen=True)
class Skill:
    """发现时固定规范路径与内容版本，后续修改不能沿用原激活定义。"""
    metadata: SkillMetadata
    path: Path
    revision: str


class SkillRegistry:
    """项目目录优先于用户目录；同名项按目录顺序选择，并公开遮蔽信息。"""

    def __init__(self, policy: PermissionPolicy, resources: TaskResources, roots: tuple[Path, ...],
                 *, disabled: tuple[str, ...] = ()) -> None:
        """只把名称和描述放入目录，文件内容由激活或显式用户选择加载。"""
        self.policy, self.resources, self.files = policy, resources, Workspace(policy)
        self.roots = tuple(dict.fromkeys(root.resolve() for root in roots))
        self.skills: dict[str, Skill] = {}
        self.shadowed: list[str] = []
        for root in self.roots:
            if not root.exists():
                continue
            if not root.is_dir():
                raise HarnessError("invalid_skill_directory", "Skill 搜索根必须是目录")
            directories = [root] if (root / "SKILL.md").exists() else sorted(islice(root.iterdir(), 257))
            if len(directories) > 256:
                raise HarnessError("skill_catalog_limit", "Skill 目录超过 256 项，请缩小搜索范围")
            for directory in directories:
                path = directory / "SKILL.md"
                if not directory.is_dir() or not path.is_file():
                    continue
                if not path.resolve().is_relative_to(directory.resolve()):
                    raise HarnessError("skill_path_escape", "SKILL.md 不能通过文件链接跳出技能目录")
                content = self._catalog_file(path)
                metadata = parse_skill(content.text(), directory)
                if metadata.name in disabled:
                    continue
                item = Skill(metadata, path.resolve(), content.revision)
                if metadata.name in self.skills:
                    self.shadowed.append(metadata.name)
                else:
                    self.skills[metadata.name] = item
                if len(self.skills) > 256:
                    raise HarnessError("skill_catalog_limit", "Skill 清单超过 256 项")

    def _catalog_file(self, path: Path) -> FileData:
        """安装目录按宿主设置读取元信息和摘要，私有路径与链接别名仍不得进入清单。"""
        target = path.resolve()
        if self.policy.private(target):
            raise HarnessError("protected_skill", "Skill 清单不能引用宿主私有文件")
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or self.policy.private_inode(info):
                raise HarnessError("protected_skill", "Skill 必须是非私有的普通文件")
            content = stream.read(MAX_SKILL_BYTES + 1)
            after = os.fstat(stream.fileno())
        if len(content) > MAX_SKILL_BYTES:
            raise HarnessError("skill_too_large", "SKILL.md 超过 64 KiB，请拆分到配套文档")
        if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise HarnessError("skill_changed", "发现 Skill 时文件发生变化")
        return FileData(content, stat.S_IMODE(info.st_mode))

    @property
    def digest(self) -> str:
        """会话绑定完整技能版本，而不只绑定可伪造的名称。"""
        return fingerprint([(name, str(skill.path), skill.revision) for name, skill in sorted(self.skills.items())])

    def get(self, name: str) -> Skill:
        """只允许当前发现清单中的名称，不把模型输入拼接成任意目录。"""
        if name not in self.skills:
            raise ToolError("skill_not_found", "当前没有这个 Skill")
        return self.skills[name]

    def catalog(self, offset: int = 0, limit: int = 12) -> dict[str, Any]:
        """按 JSON 大小分页，启动不展开全部 Skill 说明。"""
        items = [skill for _, skill in sorted(self.skills.items())]
        if offset > len(items):
            raise ToolError("invalid_offset", "Skill 目录偏移超过条目数量")
        page, used = [], 0
        for item in items[offset:offset + limit]:
            value = {"name": item.metadata.name, "description": item.metadata.description}
            size = len(str(value).encode())
            if page and used + size > 6000:
                break
            page.append(value)
            used += size
        end = offset + len(page)
        return {"skills": page, "total": len(items), "next_offset": end if end < len(items) else None,
                "shadowed_names": self.shadowed[:32]}

    def selected_names(self, explicit: list[str], prompt: str) -> tuple[str, ...]:
        """CLI 参数与已知的 $skill-name 提及属于用户选择，未知变量不被当作技能。"""
        names = list(explicit)
        for name in self.skills:
            if re.search(r"(?<![\w`\"'])\$" + re.escape(name) + r"(?![\w-])", prompt):
                names.append(name)
        names = list(dict.fromkeys(names))
        if len(names) > 4:
            raise HarnessError("skill_selection_limit", "显式选择最多 4 个 Skill")
        for name in names:
            self.get(name)
        return tuple(names)

    def scope(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """模型只选名称和逻辑文件名，实际访问路径由宿主生成并加入审批。"""
        skill = self.get(arguments["name"])
        path = self.asset(skill, arguments["file"]) if "file" in arguments else skill.path
        return {**arguments, "path": str(path), "skill_revision": skill.revision}

    @staticmethod
    def asset(skill: Skill, value: str) -> Path:
        """配套文件只能在该 Skill 内解析，绝对路径和链接不能逃离包目录。"""
        relative = Path(value)
        target = (skill.path.parent / relative).resolve()
        if relative.is_absolute() or not target.is_relative_to(skill.path.parent) or "\0" in value:
            raise ToolError("skill_path_escape", "Skill 配套文件必须位于同一个技能目录内")
        return target

    def load(self, arguments: dict[str, Any], *, explicit: bool = False) -> dict[str, Any]:
        """正文按真实文件版本分页；选择 Skill 不会执行脚本或授予新权限。"""
        skill = self.get(arguments["name"])
        content = self.files.read(str(skill.path), limit=MAX_SKILL_BYTES)
        if content.revision != skill.revision:
            raise ToolError("skill_changed", "SKILL.md 已变化，请重新启动任务发现新版本")
        text = content.text()
        page = text_page(text, arguments.get("offset", 0), arguments.get("limit", 4000))
        result = self.resources.register_file(self.files.path(str(skill.path)).as_posix(), content.revision,
                                              page, force=arguments.get("refresh", False))
        active = self.resources.extensions.setdefault("skills", {})
        previous = active.get(skill.metadata.name, {})
        ranges = previous.get("ranges", []) + [[page["offset"], page["offset"] + len(page["text"])]]
        merged = []
        for start, stop in sorted(ranges):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], stop)
            else:
                merged.append([start, stop])
        complete = bool(merged and merged[0] == [0, len(text)])
        active[skill.metadata.name] = {"path": str(skill.path), "revision": skill.revision, "ranges": merged,
                                      "complete": complete, "explicit": explicit or previous.get("explicit", False)}
        return {**result, "skill": skill.metadata.name, "skill_directory": str(skill.path.parent), "fully_loaded": complete,
                "notice": "配套文件按需读取；脚本须使用 exec_command，权限仍由宿主决定。allowed-tools 不授予额外权限。"}

    def read_asset(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """配套内容通过同一文件服务读取，普通文件登记与压缩可见性规则保持一致。"""
        skill = self.get(arguments["name"])
        if not self.resources.extensions.get("skills", {}).get(skill.metadata.name, {}).get("complete"):
            raise ToolError("skill_not_loaded", "先完整加载 SKILL.md 再读取配套文件")
        path = self.asset(skill, arguments["file"])
        content = self.files.read(str(path))
        return self.resources.register_file(self.files.path(str(path)).as_posix(), content.revision,
            text_page(content.text(), arguments.get("offset", 0), arguments.get("limit", 4000)), force=arguments.get("refresh", False))

    def preload(self, name: str) -> dict[str, Any]:
        """用户显式选择授权读取该技能文件；私有文件拒绝规则仍优先于选择。"""
        arguments = {"name": name, "offset": 0, "limit": MAX_SKILL_BYTES, "refresh": True}
        request, decision = self.policy.inspect("load_skill", AccessKind.READ, self.scope(arguments))
        if decision.action == "deny":
            raise HarnessError(decision.code, decision.message)
        with self.policy.activate(request, explicit=True):
            # 初始选择需要完整正文；普通工具分页的 7000 字节限制不能截断显式技能。
            skill = self.get(name)
            content = self.files.read(str(skill.path), limit=MAX_SKILL_BYTES)
            if content.revision != skill.revision:
                raise HarnessError("skill_changed", "显式 Skill 在加载前发生变化")
            text = content.text()
            page = {"text": text, "offset": 0, "next_offset": None, "total_characters": len(text)}
            loaded = self.resources.register_file(self.files.path(str(skill.path)).as_posix(), skill.revision, page, force=True)
            self.resources.extensions.setdefault("skills", {})[name] = {
                "path": str(skill.path), "revision": skill.revision, "ranges": [[0, len(text)]], "complete": True, "explicit": True}
            return {**loaded, "skill": name, "skill_directory": str(skill.path.parent)}
