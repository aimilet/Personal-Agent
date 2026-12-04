"""把 Skill 目录、激活和配套文件读取注册为普通工具，所有读取继续经过执行器授权。"""

from p_ai.security.policy import AccessKind
from p_ai.skills.registry import SkillRegistry
from p_ai.tools.executor import Tool
from p_ai.common.validation import object_schema


def skill_tools(registry: SkillRegistry, selected: tuple[str, ...]) -> list[Tool]:
    """无技能时不占用工具目录；绑定清单及用户显式选择用于会话恢复校验。"""
    if not registry.skills:
        return []
    # 名称由 registry 查验；不把整份安装目录重复塞进每个工具的固定 schema。
    names = {"type": "string", "minLength": 1, "maxLength": 64}
    offset = {"type": "integer", "minimum": 0, "maximum": 1_048_576}
    limit = {"type": "integer", "minimum": 1, "maximum": 4000}
    fields = {"name": names, "offset": offset, "limit": limit, "refresh": {"type": "boolean"}}
    binding = {"skills": registry.digest, "selected": list(selected)}

    async def listing(arguments):
        """返回元信息页，不展开任何 Skill 正文。"""
        return registry.catalog(int(arguments.get("offset", 0)))

    async def load(arguments):
        """以标准文件页返回技能说明，next_offset 为空才表示读取结束。"""
        return registry.load(arguments)

    async def asset(arguments):
        """使用已激活技能的相对路径取得配套文本。"""
        return registry.read_asset(arguments)

    return [
        Tool("list_skills", "分页发现可用 Skill 的名称与用途，不加载正文。", object_schema({"offset": offset}, []),
             listing, binding=binding),
        Tool("load_skill", "按名称加载 SKILL.md。任务匹配时先读完整说明；有 next_offset 则继续加载。脚本仍走 exec_command 和权限检查。",
             object_schema(fields, ["name"]), load, AccessKind.READ, scope=registry.scope, binding=binding),
        Tool("read_skill_file", "读取已完整加载 Skill 内的配套文本，例如 references/、scripts/、assets/；不会执行其中代码。",
             object_schema({**fields, "file": {"type": "string", "minLength": 1, "maxLength": 512}}, ["name", "file"]),
             asset, AccessKind.READ, scope=registry.scope, binding=binding),
    ]
