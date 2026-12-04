"""确定安装后的用户数据目录并初始化子目录；项目工作区仍由 CLI 单独确定。"""

from dataclasses import dataclass
import os
from pathlib import Path

from p_ai.app.storage import directory
from p_ai.common.validation import HarnessError, bounded_text


@dataclass(frozen=True)
class UserPaths:
    """配置、会话、日志和技能共用一个根目录；Skill 不被整体私有路径遮蔽。"""
    root: Path

    @classmethod
    def discover(cls) -> 'UserPaths':
        """默认使用 ~/.p-ai；P_AI_HOME 用于明确切换一份独立应用数据，不改 HOME。"""
        value = os.environ.get("P_AI_HOME", str(Path.home() / ".p-ai"))
        bounded_text(value, "P_AI_HOME", 4096)
        root = Path(value).expanduser()
        if (not root.is_absolute() or ".." in root.parts or len(root.parts) > 64 or root == Path("/")
                or "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise HarnessError("invalid_app_path", "P_AI_HOME 必须是非根目录的绝对 Linux 路径")
        return cls(root)

    @property
    def config(self) -> Path:
        """唯一的默认配置入口。"""
        return self.root / "config.json"

    @property
    def sessions(self) -> Path:
        """每个会话保持一个 JSONL 文件。"""
        return self.root / "sessions"

    @property
    def logs(self) -> Path:
        """运行日志与对话文件分开，目录整体受到私有保护。"""
        return self.root / "logs"

    @property
    def skills(self) -> Path:
        """用户安装的标准技能包目录。"""
        return self.root / "skills"

    def initialize(self) -> None:
        """首次创建目录；已有目录只检查，不覆盖文件或放宽权限。"""
        for path in (self.root, self.sessions, self.logs, self.skills):
            with directory(path, create=True, private=True):
                pass

    def protected(self, config: Path) -> tuple[Path, ...]:
        """私有保护精确覆盖配置与运行数据，保留 Skill 的受控读取能力。"""
        return self.config, config, self.sessions, self.logs, self.root / ".init.lock"
