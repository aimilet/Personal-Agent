"""安全解析 Agent Skills 的 YAML frontmatter，向目录发现提供经过校验的元信息。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any
import unicodedata

import yaml

from p_ai.common.validation import HarnessError, bounded_text, json_snapshot


class UniqueSafeLoader(yaml.SafeLoader):
    """保持 SafeLoader 的标签白名单，另外拒绝重复键和过深结构。"""

    def __init__(self, stream):
        """计数在实际构建对象前生效，YAML 别名不会触发无界树展开。"""
        super().__init__(stream)
        self.nodes = self.depth = 0

    def compose_node(self, parent, index):
        """限制前置信息复杂度，不尝试执行自定义 YAML 对象。"""
        self.nodes += 1
        self.depth += 1
        if self.nodes > 512 or self.depth > 12:
            raise yaml.YAMLError("frontmatter complexity limit")
        try:
            return super().compose_node(parent, index)
        finally:
            self.depth -= 1

    def construct_mapping(self, node, deep=False):
        """重复字段不能以末值覆盖方式改变技能名称或权限提示。"""
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if type(key) is not str or key in result:
                raise yaml.YAMLError("duplicate or non-string key")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


@dataclass(frozen=True)
class SkillMetadata:
    """只包含可发现信息，正文不会被批量注入模型前缀。"""
    name: str
    description: str
    license: str | None = None
    compatibility: str | None = None
    metadata: dict[str, str] | None = None
    allowed_tools: str | None = None


def parse_skill(text: str, directory: Path) -> SkillMetadata:
    """按标准校验名称和字段；allowed-tools 只保存为声明，不授予宿主权限。"""
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise HarnessError("invalid_skill", "SKILL.md 必须以 YAML frontmatter 开始")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise HarnessError("invalid_skill", "SKILL.md 缺少 frontmatter 结束标记") from exc
    header = "\n".join(lines[1:end])
    bounded_text(header, "Skill 元信息", 16_384)
    try:
        value = yaml.load(header, Loader=UniqueSafeLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise HarnessError("invalid_skill", "Skill YAML 无效、含重复字段或超出结构限制") from exc
    allowed = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
    if type(value) is not dict or not {"name", "description"}.issubset(value) or not set(value).issubset(allowed):
        raise HarnessError("invalid_skill", "Skill 缺少 name/description 或包含不支持的字段")
    name = value["name"]
    if (type(name) is not str or not 1 <= len(name) <= 64 or name != name.lower()
            or name != unicodedata.normalize("NFC", name) or name.startswith("-") or name.endswith("-")
            or "--" in name or any(not (char.isalnum() or char == "-") for char in name) or name != directory.name):
        raise HarnessError("invalid_skill", "Skill 名称须为匹配目录的 1 到 64 个小写字母、数字或单连字符")
    for key, limit in (("description", 1024), ("compatibility", 500), ("license", 1024), ("allowed-tools", 2048)):
        if key in value:
            if type(value[key]) is not str or not value[key].strip() or len(value[key]) > limit:
                raise HarnessError("invalid_skill", f"Skill {key} 类型或长度无效")
            bounded_text(value[key], "Skill 字段", limit * 4)
    metadata: Any = value.get("metadata")
    if metadata is not None and (type(metadata) is not dict or len(metadata) > 32
                                 or any(type(k) is not str or type(v) is not str for k, v in metadata.items())):
        raise HarnessError("invalid_skill", "Skill metadata 必须是字符串到字符串的映射")
    json_snapshot(value, 16_384)
    return SkillMetadata(name, value["description"], value.get("license"), value.get("compatibility"), metadata, value.get("allowed-tools"))
