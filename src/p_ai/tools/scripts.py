"""声明 JavaScript 编排及等待工具；可选 Node 后端由配置明确启用，子调用继续使用统一权限。"""

from p_ai.common.validation import object_schema
from p_ai.runtime.cells import CellManager
from p_ai.tools.executor import Tool


def script_tools(runtime):
    """注册小型编排接口，不提供跨 cell 变量、递归脚本或宿主 Python 执行入口。"""
    runtime.cells = CellManager(runtime)
    wait = {"type": "integer", "minimum": 0, "maximum": 60_000}
    budget = {"type": "integer", "minimum": 1, "maximum": 4000}
    common = {"yield_time_ms": wait, "max_output_tokens": budget}
    return [Tool("exec_script", "在隔离 Node.js 中运行 JavaScript：await tools.<工具>(参数)、text(结果)、Promise.all。返回 running 时用 wait_script。每个子调用独立授权；禁止嵌套编排。",
        object_schema({**common, "source": {"type": "string", "minLength": 1, "maxLength": 12_288},
                       "timeout_ms": {"type": "integer", "minimum": 100, "maximum": 86_400_000}}, ["source"]), runtime.cells.start),
        Tool("wait_script", "读取尚未结束的 cell 的新输出和最终状态，不重跑源码。terminate=true 取消该脚本及其尚未完成的子调用。",
        object_schema({**common, "cell_id": {"type": "string", "pattern": "^k_[0-9a-f]{32}$"},
                       "terminate": {"type": "boolean"}}, ["cell_id"]), runtime.cells.wait)]
