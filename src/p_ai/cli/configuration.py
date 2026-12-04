"""合并 CLI 与应用配置，恢复时只采用会话保存的执行范围和显式预算增加。"""

from dataclasses import asdict, replace
import os
from pathlib import Path
import re

from p_ai.app.config import AppConfig
from p_ai.app.paths import UserPaths
from p_ai.context.manager import ContextLimits
from p_ai.extensions.config import ExtensionConfig, path_list
from p_ai.runtime.types import RunLimits
from p_ai.sessions.journal import SessionError
from p_ai.common.validation import HarnessError, bounded_text


def absolute(path: Path) -> Path:
    """以启动目录解释显式 CLI 路径，文件 I/O 仍逐级拒绝链接。"""
    value = str(path)
    bounded_text(value, "应用路径", 4096)
    if "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise HarnessError("invalid_app_path", "应用路径不能包含控制字符或反斜杠")
    return Path(os.path.abspath(path.expanduser()))


def limits_for_run(args, settings: AppConfig) -> tuple[RunLimits, ContextLimits]:
    """只有实际提供的 CLI 选项覆盖配置，不让 argparse 默认值遮住用户设置。"""
    runtime = {"max_model_calls": "max_calls", "total_timeout": "timeout", "tool_timeout": "tool_timeout", "model_retries": "model_retries"}
    context = {"window_tokens": "context_window", "output_reserve": "max_output_tokens", "trigger_ratio": "compact_trigger",
               "target_ratio": "compact_target", "keep_recent_turns": "keep_recent_turns"}
    try:
        return tuple(cls(**{**asdict(base), **{key: getattr(args, arg) for key, arg in mapping.items()
                     if getattr(args, arg, None) is not None}})
                     for cls, base, mapping in ((RunLimits, settings.runtime, runtime), (ContextLimits, settings.context, context)))
    except ValueError as exc:
        raise HarnessError("invalid_limits", "命令行覆盖后的预算无效") from exc


def limits_for_resume(args, saved: RunLimits) -> RunLimits:
    """继承最新检查点的累计预算，只允许用户显式增加总次数和活动时间。"""
    try:
        return replace(saved, max_model_calls=args.max_calls if args.max_calls is not None else saved.max_model_calls,
                       total_timeout=args.timeout if args.timeout is not None else saved.total_timeout)
    except ValueError as exc:
        raise HarnessError("invalid_limits", "恢复预算无效") from exc


def extensions_for_run(args, settings: AppConfig, paths: UserPaths, workspace: Path):
    """项目技能优先，其后为用户目录与配置中的附加目录；CLI 可显式替换搜索范围。"""
    if args.no_skills:
        if args.skill or args.skills_dir:
            raise HarnessError("invalid_skill_options", "--no-skills 不能与 --skill/--skills-dir 同时使用")
        return settings.extensions, (), [], []
    enabled = settings.skills["enabled"] or args.skill is not None or args.skills_dir is not None
    if not enabled:
        return settings.extensions, (), [], []
    raw = ([str(path) for path in args.skills_dir] if args.skills_dir is not None else
           [str(workspace / ".agents" / "skills"), str(paths.skills), *settings.skills["directories"]])
    roots = tuple(Path(path) for path in path_list(raw, "Skill 目录", workspace))
    return settings.extensions, roots, args.skill if args.skill is not None else settings.skills["preload"], settings.skills["disabled"]


def extensions_for_resume(settings: AppConfig, metadata: dict, workspace: Path):
    """恢复仅装配会话声明的扩展和技能选择，实际服务器定义还需通过工具契约核对。"""
    saved = metadata.get("extensions")
    if saved is None:
        return ExtensionConfig(None, (), ()), (), [], []
    if (type(saved) is not dict or not {"config", "skill_roots", "selected_skills"}.issubset(saved)
            or not set(saved).issubset({"config", "skill_roots", "selected_skills", "disabled_skills"})
            or saved["config"] is not None and type(saved["config"]) is not str
            or type(saved["selected_skills"]) is not list or len(saved["selected_skills"]) > 4
            or any(type(name) is not str or not 1 <= len(name) <= 64 for name in saved["selected_skills"])
            or type(saved.get("disabled_skills", [])) is not list or len(saved.get("disabled_skills", [])) > 256
            or any(type(name) is not str or not 1 <= len(name) <= 64 for name in saved.get("disabled_skills", []))):
        raise SessionError("session_corrupt", "会话扩展设置无效")
    roots = path_list(saved["skill_roots"], "会话 Skill 目录", workspace)
    return settings.extensions, tuple(Path(path) for path in roots), saved["selected_skills"], saved.get("disabled_skills", [])


def application_metadata(metadata: dict) -> dict | None:
    """新会话额外绑定统一配置位置与模型端点；旧会话仍只使用它已经保存的契约。"""
    value = metadata.get("application")
    if value is not None and (type(value) is not dict or set(value) != {"version", "config", "model_binding"}
            or type(value["version"]) is not int or value["version"] != 1
            or type(value["config"]) is not str or not Path(value["config"]).is_absolute()
            or len(value["config"]) > 4096 or type(value["model_binding"]) is not str
            or re.fullmatch(r"[0-9a-f]{64}", value["model_binding"]) is None):
        raise SessionError("session_corrupt", "会话中的应用配置绑定无效")
    return value
