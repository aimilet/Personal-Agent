"""首次运行创建默认配置；显式导入补齐未设置部分，已有非默认设置冲突时停止。"""

import os
from pathlib import Path

from p_ai.app.config import default_config, parse_config
from p_ai.app.paths import UserPaths
from p_ai.app.storage import directory, file_lock, open_file, publish_json, read_json, revision
from p_ai.common.validation import HarnessError
from p_ai.extensions.config import parse_extensions, path_list
from p_ai.models.config import parse_model_config


def imported_config(source: Path, workspace: Path) -> dict:
    """旧字段只在这个显式迁移入口出现，普通运行不保留格式猜测。"""
    data = read_json(source, private=False)
    if "version" in data:
        parse_config(data, source.absolute(), workspace=workspace)
        # 迁移后附加 Skill 目录仍指向原始位置。
        skills = data.get("skills", {})
        if "directories" in skills:
            data["skills"] = {**skills, "directories": list(path_list(skills["directories"], "导入 Skill 目录", source.absolute().parent))}
        permission = data.get("permissions", {})
        if "protected_paths" in permission:
            data["permissions"] = {**permission, "protected_paths": list(path_list(permission["protected_paths"], "导入私有路径", source.parent))}
        return data
    names = {"model": "name", "api-key": "api_key", "protocol": "protocol", "chat-base-url": "chat_url",
             "response-base-url": "response_url", "anthropic-base-url": "anthropic_url"}
    if not {"model", "api-key"}.issubset(data) or not set(data).issubset(names):
        raise HarnessError("invalid_config_import", "导入源不是支持的旧模型配置或统一配置")
    model = {names[key]: value for key, value in data.items()}
    parse_model_config(model)
    return {"version": 1, "model": model}


def merge_import(existing: dict, incoming: dict) -> dict:
    """只补空项、默认值或完全相同的值；MCP 同名定义不能被导入静默替换。"""
    defaults = default_config()
    result = dict(existing)
    for key, value in incoming.items():
        if key == "version":
            result[key] = 1
            continue
        if key == "model":
            if existing.get(key) not in (None, value):
                raise HarnessError("config_exists", "已有模型配置与导入内容冲突，本次没有覆盖")
            result[key] = value
            continue
        current = existing.get(key, {})
        merged = dict(current)
        for name, item in value.items():
            default = defaults[key].get(name)
            previous = current.get(name, default)
            if key == "permissions" and name == "protected_paths":
                merged[name] = list(dict.fromkeys([*previous, *item]))
                continue
            if previous != item and previous != default:
                raise HarnessError("config_exists", "已有配置与导入内容冲突，本次没有覆盖")
            merged[name] = item
        result[key] = merged
    return result


def initialize(paths: UserPaths, *, target: Path | None = None, model_source: Path | None = None,
               extension_source: Path | None = None, workspace: Path | None = None) -> bool:
    """重复运行安全；文件先完整写入再发布，配置有内容时禁止导入覆盖。"""
    paths.initialize()
    target = Path(os.path.abspath((target or paths.config).expanduser()))
    model_source = Path(os.path.abspath(model_source.expanduser())) if model_source else None
    extension_source = Path(os.path.abspath(extension_source.expanduser())) if extension_source else None
    workspace = (workspace or Path.cwd()).resolve()
    data = imported_config(model_source, workspace) if model_source else {"version": 1}
    if extension_source:
        raw = read_json(extension_source, private=False, limit=65_536)
        extensions = parse_extensions(raw, workspace, path=extension_source)
        data["mcpServers"] = raw.get("mcpServers", {})
        if extensions.skill_directories is not None:
            data["skills"] = {**data.get("skills", {}), "directories": list(extensions.skill_directories)}
    sources = [str(path) for path in (model_source, extension_source) if path is not None and path != target]
    if sources:
        permission = data.get("permissions", {})
        data["permissions"] = {**permission, "protected_paths": list(dict.fromkeys([*permission.get("protected_paths", []), *sources]))}
    parse_config(data, target, workspace=workspace)
    importing = model_source is not None or extension_source is not None
    with directory(paths.root, private=True) as parent, file_lock(parent, ".init.lock"):
        if target.exists() or target.is_symlink():
            if not importing:
                with directory(target.parent) as target_parent, open_file(target_parent, target.name, os.O_RDONLY):
                    return False
            existing = read_json(target)
            parse_config(existing, target, workspace=workspace)
            merged = merge_import(existing, data)
            parse_config(merged, target, workspace=workspace)
            if existing == merged:
                return False
            return publish_json(target, merged, expected=revision(existing))
        return publish_json(target, merge_import(default_config(), data))
