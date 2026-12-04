"""独立图工作进程的有界 JSON 行协议；固定命令、私有配置和错误码，不开放任意方法或查询语言。"""

import argparse
import asyncio
from contextlib import AsyncExitStack
import logging
from pathlib import Path
import sys

from p_ai.common.validation import HarnessError, json_object
from p_ai.models.http import create_model
from personal_assistant.config import checked_path
from personal_assistant.contracts import encode
from personal_assistant.memory.graph_contracts import identifier
from assistant_graph.clients import MeteredEmbedder, MeteredLLM
from assistant_graph.config import load_config
from assistant_graph.ledger import Ledger
from assistant_graph.service import GraphService

MAX_WIRE_BYTES = 1048576
LOGGER = logging.getLogger(__name__)


async def dispatch(service, value):
    """外部输入只能执行固定的图领域命令；版本和字段不符合协议时不产生任何图动作。"""
    if (type(value) is not dict or set(value) != {"version", "id", "method", "params"}
            or type(value["version"]) is not int or value["version"] != 1 or type(value["params"]) is not dict):
        raise HarnessError("graph_protocol", "图进程请求格式无效")
    identifier(value["id"], "图请求标识")
    params, method = value["params"], value["method"]
    if method == "index" and set(params) == {"memory"}:
        return await service.index(value["id"], params["memory"])
    if method == "search":
        return await service.search(value["id"], params)
    if method == "source_view" and set(params) == {"memory_id", "version"}:
        return await service.source_view(params["memory_id"], params["version"])
    if method == "forget" and set(params) == {"source_ids"}:
        return await service.rebuild(value["id"], source_ids=params["source_ids"])
    if method == "rebuild" and not params:
        return await service.rebuild(value["id"])
    if method == "status" and not params:
        return {**service.store.state(), "usage": service.ledger.summary()}
    raise HarnessError("graph_protocol", "图命令或参数无效")


async def serve(config_path: Path):
    """请求串行执行，模型内部并发由客户端限额控制，所有网络连接在退出时回收。"""
    def asynchronous_error(loop, context):
        """第三方后台错误只记录异常类型，不将模型或数据库参数写到日志。"""
        LOGGER.error("graph.async_failure type=%s", type(context.get("exception")).__name__)
    asyncio.get_running_loop().set_exception_handler(asynchronous_error)
    config = load_config(config_path)
    model_config = config.model()
    ledger = Ledger(Path(config.state_directory), model_limit=config.daily_model_calls,
                    embedding_limit=config.daily_embedding_calls)
    embedder = service = None
    try:
        async with AsyncExitStack() as stack:
            http_model = await stack.enter_async_context(create_model(model_config, max_tokens=config.output_tokens,
                                                                      timeout=config.model_timeout))
            model = MeteredLLM(http_model, model_config.model, ledger, max_tokens=config.output_tokens)
            embedder = MeteredEmbedder(model_config.chat_url[:-len("/chat/completions")] + "/embeddings",
                                      model_config.api_key, config.embedding_model, config.embedding_dimensions, ledger)
            service = GraphService(config, model, embedder, ledger)
            await service.initialize()
            while True:
                line = await asyncio.to_thread(sys.stdin.buffer.readline, MAX_WIRE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_WIRE_BYTES or not line.endswith(b"\n"):
                    raise HarnessError("graph_protocol_limit", "图请求超过长度或缺少完整边界")
                request_id = None
                restart = False
                try:
                    value = json_object(line.decode("utf-8"), limit=MAX_WIRE_BYTES)
                    request_id = identifier(value.get("id"), "图请求标识")
                    async with asyncio.timeout(900):
                        result = await dispatch(service, value)
                    response = {"version": 1, "id": request_id, "ok": True, "result": result}
                except (HarnessError, UnicodeError, TimeoutError) as exc:
                    code = getattr(exc, "code", "graph_request_timeout" if isinstance(exc, TimeoutError) else "graph_protocol")
                    LOGGER.warning("graph.request_failed code=%s", code)
                    restart = service.store.state()["state"] != "ready"
                    response = {"version": 1, "id": request_id, "ok": False, "error": {"code": code, "restart": restart}}
                body = encode(response).encode("utf-8")
                if len(body) > MAX_WIRE_BYTES:
                    raise HarnessError("graph_protocol_limit", "图返回超过协议长度上限")
                sys.stdout.buffer.write(body + b"\n")
                sys.stdout.buffer.flush()
                if restart:
                    # gather 异常后可能仍有上游子任务；错误写入后结束进程，再由新进程对账并重建。
                    return
    finally:
        try:
            if service is not None:
                await service.close()
        finally:
            try:
                if embedder is not None:
                    await embedder.close()
            finally:
                ledger.close()


def main():
    """只接受配置路径，凭据不进入命令参数或标准输出。"""
    parser = argparse.ArgumentParser(description="个人助理图记忆工作进程")
    parser.add_argument("--config", type=checked_path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    # 第三方异常可能带出节点正文，只输出本模块的有界错误码。
    for name in ("graphiti_core", "neo4j", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    try:
        asyncio.run(serve(args.config))
    except HarnessError as exc:
        print("图记忆进程停止：" + exc.code, file=sys.stderr)
        raise SystemExit(2) from None
    except Exception as exc:
        print("图记忆进程停止：graph_internal_failure（" + type(exc).__name__ + "）", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
