"""定义 CLI 的显式覆盖参数；未指定值由统一配置补齐，恢复预算取已有会话。"""

import argparse
from pathlib import Path

from p_ai.models.config import ModelProtocol
from p_ai.security.policy import PermissionMode


def build_parser() -> argparse.ArgumentParser:
    """运行时选择三档权限；恢复只能显式增加累计预算，不能重置历史。"""
    parser = argparse.ArgumentParser(description="p-ai：Plan/ReAct Agent Harness")
    commands = parser.add_subparsers(dest="command", required=True)
    migration = commands.add_parser("migrate-session", help="离线将版本 3 会话转换到新版本 4 文件，保留原文件及预算")
    migration.add_argument("source", type=Path)
    migration.add_argument("target", type=Path)
    init = commands.add_parser("init", help="初始化用户目录，可显式导入已有模型/扩展配置")
    init.add_argument("--config", type=Path, help="统一配置的目标文件，默认 ~/.p-ai/config.json")
    init.add_argument("--import-config", type=Path, help="导入旧模型配置或已有统一配置，保留源文件")
    init.add_argument("--import-extensions", type=Path, help="将旧 MCP/Skill 配置合入统一文件")
    init.add_argument("--workspace", type=Path, default=Path.cwd(), help="导入旧 Skill 相对目录时使用的原工作区")
    demo = commands.add_parser("demo", help="临时 CSV 示例，默认使用离线脚本")
    demo.add_argument("--live", action="store_true", help="使用配置中的真实模型")
    evaluation = commands.add_parser("eval", help="列出稳定性案例；--live 使用配置模型运行独立验收")
    evaluation.add_argument("--live", action="store_true", help="实际调用配置服务，运行有界编码案例")
    evaluation.add_argument("--case", action="append", choices=["followup", "context", "agents"], help="选择场景，可重复；默认全部")
    evaluation.add_argument("--repeat", type=int, default=1, help="每个场景独立重复 1 至 10 次，不取最好结果")
    evaluation.add_argument("--output", type=Path, help="新评测目录；默认 ~/.p-ai/evaluations/<id>")
    run = commands.add_parser("run", help="在真实工作区执行任务并保存完整会话")
    run.add_argument("task", help="用户任务")
    run.add_argument("--workspace", type=Path, default=Path.cwd(), help="启动时固定的工作区")
    run.add_argument("--mode", choices=[m.value for m in PermissionMode], help="覆盖权限模式：review/default/full")
    run.add_argument("--session", type=Path, help="新会话 JSONL 文件；默认位于 ~/.p-ai/sessions")
    run.add_argument("--tool-timeout", type=float, help="覆盖单次工具活动时间上限，不含人工等待")
    run.add_argument("--skills-dir", type=Path, action="append", help="Skill 搜索目录，可重复；覆盖默认项目/用户目录")
    run.add_argument("--skill", action="append", help="覆盖配置中的预加载 Skill，可重复；也可在任务中使用 $skill-name")
    run.add_argument("--no-skills", action="store_true", help="本次任务禁用 Skill 发现")
    resume = commands.add_parser("resume", help="加载并继续同一个 JSONL 会话")
    resume.add_argument("session", type=Path, help="已有会话 JSONL 路径")
    resume.add_argument("--answer", help="补充用户答复，写入当前会话")
    resume.add_argument("--message", help="向已完成会话追加新一轮任务；交互终端也可直接输入")
    resume.add_argument("--question-id", help="答复多个异步问题中的指定问题，例如 q1；配合 --answer")
    resume.add_argument("--acknowledge-unknown", action="store_true", help="明确确认已检查未知操作的本地/外部现场，允许继续")
    compact = commands.add_parser("compact", help="主动压缩已有主会话的模型上下文，不推进任务")
    compact.add_argument("session", type=Path, help="已有会话 JSONL 路径")
    compact.set_defaults(answer=None, message=None, question_id=None, acknowledge_unknown=False, once=True)
    for command in (run, resume):
        command.add_argument("--once", action="store_true", help="完成或暂停后退出；非交互输入默认如此")
    for command in (demo, run, resume, compact, evaluation):
        command.add_argument("--config", type=Path, help="统一配置；默认 ~/.p-ai/config.json，恢复默认用会话原路径")
        command.add_argument("--protocol", choices=[p.value for p in ModelProtocol], help="模型协议覆盖：chat、responses 或 anthropic")
        command.add_argument("--max-calls", type=int, help="覆盖累计模型调用上限；恢复时只能增加")
        command.add_argument("--timeout", type=float, help="覆盖累计活动秒数上限；等待与离线时间不计")
    for command in (demo, run):
        command.add_argument("--context-window", type=int, help="覆盖上下文 token 窗口")
        command.add_argument("--max-output-tokens", type=int, help="覆盖模型输出上限及输出预留")
        command.add_argument("--compact-trigger", type=float, help="覆盖压缩触发阈值占输入预算的比例")
        command.add_argument("--compact-target", type=float, help="覆盖压缩后整份输入的目标比例")
        command.add_argument("--keep-recent-turns", type=int, help="覆盖优先保留的最近完整回合数")
        command.add_argument("--model-retries", type=int, help="覆盖每个模型请求的临时失败重试上限")
    return parser
