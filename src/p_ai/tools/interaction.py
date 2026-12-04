"""登记异步问题和待答依赖；人类答复由 CLI 输入代理或宿主 API 注入，不由模型伪造。"""

from p_ai.common.validation import bounded_text, object_schema
from p_ai.tools.executor import Tool, ToolError


def answer_question(runtime, identifier, answer):
    """保存原始答复并推进输入版本；普通答复不能消费权限批准。"""
    bounded_text(answer, "用户答复", 16_384)
    question = runtime.records.questions.get(identifier)
    if question is None or question["status"] != "pending":
        raise ToolError("question_not_pending", "问题不存在或已经答复")
    if runtime.loop is not None and len(runtime.loop.state.user_answers) >= 16:
        raise ToolError("answer_limit", "用户答复数量已经达到上限")
    question.update(status="answered", answer=answer)
    runtime.waiting = False
    if runtime.loop is not None:
        from p_ai.runtime.references import advance_input
        advance_input(runtime.loop)
        runtime.loop.state.user_answers.append(answer)
        context = runtime.loop.context
        context.record_task_event({"question_id": identifier}, user_text=answer)
    runtime.checkpoint("question.answered")
    runtime.wake.set()


def question_tool(runtime):
    """选项只是展示，默认必要问题未答不能完成；blocks 限制依赖步骤的工具行动。"""
    async def ask(args):
        """全部验证后登记问题，返回句柄而不等待人类。"""
        if len(runtime.records.questions) + len(args["questions"]) > 16:
            raise ToolError("question_limit", "单会话最多登记 16 个问题")
        blocks = args.get("blocks", [runtime.current[1]] if runtime.current[1] and args.get("required", True) else [])
        if runtime.loop is not None and not set(blocks).issubset({step.id for step in runtime.loop.state.plan}):
            raise ToolError("invalid_question_dependency", "问题依赖的计划步骤不存在")
        result = []
        for item in args["questions"]:
            number = runtime.loop.conversation.number if runtime.loop is not None else 1
            prefix = "" if number == 1 else f"t{number}_"
            identifier = f"{prefix}q{len(runtime.records.questions) + 1}"
            record = {"title": item["title"], "options": item.get("options", []), "status": "pending",
                      "answer": None, "blocks": blocks, "required": args.get("required", True)}
            runtime.records.questions[identifier] = record
            result.append({"question_id": identifier, "status": "pending"})
        runtime.checkpoint("question.created")
        if runtime.broker is not None:
            runtime.broker.show_questions(runtime)
        return {"questions": result}
    item = object_schema({"title": {"type": "string", "minLength": 1, "maxLength": 2048},
        "options": {"type": "array", "minItems": 1, "maxItems": 3, "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1, "maxLength": 256}}}, ["title"])
    return Tool("request_user_input_async", "向用户登记问题并立即返回。可以继续不依赖答案的步骤；必要问题未答不能完成。blocks 默认当前步骤；没有可推进工作时使用 request_input 等待。",
                object_schema({"questions": {"type": "array", "minItems": 1, "maxItems": 3, "items": item},
                    "blocks": {"type": "array", "maxItems": 32, "uniqueItems": True,
                               "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"}},
                    "required": {"type": "boolean"}}, ["questions"]), ask)
