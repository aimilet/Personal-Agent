"""向统一模型接口注册五个代理工具；权限、数量和角色判断仍在宿主 Supervisor。"""

from p_ai.agents.types import AGENT_TOOLS
from p_ai.common.validation import object_schema
from p_ai.tools.executor import Tool


IDENTIFIER = {"type": "string", "pattern": "^a_[0-9a-f]{32}$"}
MESSAGE = {"type": "string", "minLength": 1, "maxLength": 4096, "pattern": r"\S"}


def agent_tools(supervisor, runtime):
    """保持父子工具目录相同，实际子代理管理请求始终由身份边界拒绝。"""
    item = object_schema({"name": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$"},
        "prompt": MESSAGE, "acceptance_criteria": {"type": "array", "minItems": 1, "maxItems": 8,
        "items": {"type": "string", "minLength": 1, "maxLength": 512}}}, ["name", "prompt", "acceptance_criteria"])
    specs = {
        "spawn_agents": ("主代理显式分派 1 至 5 个独立上下文子代理，立即返回句柄。每项给出任务、修改范围和完成标准；共享工作区，子代理不能再分派。",
                         object_schema({"agents": {"type": "array", "minItems": 1, "maxItems": 5, "items": item}}, ["agents"])),
        "list_agents": ("主代理查询所有子代理的状态、阻塞与简略报告；分页返回，原始子历史不进入主上下文。",
                        object_schema({"offset": {"type": "integer", "minimum": 0, "maximum": 256}}, [])),
        "wait_agents": ("主代理等待指定代理出现状态变化或结束，不重跑任务。必要审批仍由用户处理，无独立工作时可等待；返回有界报告。",
                        object_schema({"agent_ids": {"type": "array", "minItems": 1, "maxItems": 5, "uniqueItems": True, "items": IDENTIFIER},
                            "timeout_ms": {"type": "integer", "minimum": 0, "maximum": 60000}}, ["agent_ids"])),
        "update_agent": ("主代理向未结束子代理追加任务要求，旧的未执行行动失效。子代理提问可用 question_id 答复；此工具不能批准操作。",
                         object_schema({"agent_id": IDENTIFIER, "message": MESSAGE,
                            "question_id": {"type": "string", "pattern": "^q[0-9]{1,2}$"}}, ["agent_id", "message"])),
        "cancel_agent": ("主代理停止一个子代理及所属进程，保留已经产生的文件修改和记录，取消不代表任务成功。",
                         object_schema({"agent_id": IDENTIFIER}, ["agent_id"])),
    }
    result = []
    for name, (description, schema) in specs.items():
        async def run(arguments, selected=name):
            """名称通过闭包冻结，调用方不能选择所属代理。"""
            return await supervisor.invoke(runtime, selected, arguments)
        result.append(Tool(name, description, schema, run))
    assert set(specs) == AGENT_TOOLS
    return result
