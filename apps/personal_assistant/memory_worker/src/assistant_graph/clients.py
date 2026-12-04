"""将 Graphiti 的抽取与 embedding 接到显式模型配置和持久额度；关闭库内隐式重试及生成式重排。"""

import asyncio
import math

import httpx
from pydantic import ValidationError
from graphiti_core.llm_client.client import LLMClient
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.embedder.client import EmbedderClient, EmbedderConfig
from graphiti_core.cross_encoder.client import CrossEncoderClient

from p_ai.common.validation import HarnessError, ProtocolError, bounded_text, json_object
from p_ai.models.base import ModelRejectedResponse
from p_ai.runtime.types import Message


class MeteredLLM(LLMClient):
    """Graphiti 保留其提示和响应模型，HTTP 协议、错误与 usage 复用 p-ai。"""

    def __init__(self, client, model_name, ledger, *, max_tokens=8192):
        """请求并发在传输层统一限制，避免 Graphiti 的嵌套 gather 放大并发。"""
        super().__init__(LLMConfig(model=model_name, small_model=model_name, max_tokens=max_tokens))
        self.client, self.ledger = client, ledger
        self.operation_id = "startup"
        self.gate = asyncio.Semaphore(2)

    async def _generate_response_with_retry(self, messages, response_model=None, max_tokens=None, model_size=None, *, model=None):
        """只给结构错误一次明确重试，每次实际请求独立计量；不启用上游 tenacity 的隐藏退避。"""
        for attempt in range(2):
            try:
                return await self._generate_response(messages, response_model, max_tokens, model_size, model=model)
            except (ValidationError, ModelRejectedResponse, ProtocolError) as exc:
                if attempt:
                    raise HarnessError("graph_model_schema", "图抽取连续两次未满足响应结构") from exc
                messages = [item.model_copy(deep=True) for item in messages]
                messages[-1].content += "\n上一回复不符合指定结构，请只返回符合 schema 的 JSON 对象，不要添加解释。"

    async def _generate_response(self, messages, response_model=None, max_tokens=None, model_size=None, *, model=None):
        """保存请求的计量事实后再校验响应，异常不把原文带入日志或上层错误。"""
        if model is not None and model != self.model:
            raise HarnessError("graph_model_override", "图组件不能切换宿主绑定的模型")
        payload = tuple(Message(item.role, item.content) for item in messages)
        if sum(len(item.content.encode()) for item in payload) > 131072:
            raise HarnessError("graph_input_limit", "图抽取输入超过 128 KiB 上限")
        async with self.gate:
            identifier = self.ledger.reserve(self.operation_id, "model", self.model)
            try:
                response = await self.client.complete(payload)
            except ModelRejectedResponse as exc:
                self.ledger.settle(identifier, input_tokens=exc.response.usage.input_tokens,
                                   output_tokens=exc.response.usage.output_tokens, error_code=exc.code, response=True)
                raise
            except BaseException as exc:
                self.ledger.settle(identifier, error_code=getattr(exc, "code", "graph_model_transport"))
                raise
            self.ledger.settle(identifier, input_tokens=response.usage.input_tokens,
                               output_tokens=response.usage.output_tokens, response=True)
        value = json_object(response.text)
        return response_model.model_validate(value).model_dump(mode="json") if response_model else value


class MeteredEmbedder(EmbedderClient):
    """显式中文向量模型；验证数量、顺序、维度和有限值，不采用 Graphiti 默认外部客户端。"""

    def __init__(self, url, api_key, model, dimensions, ledger, *, timeout=60):
        """调用地址由宿主配置提供，构造器不执行任何请求。"""
        self.config = EmbedderConfig(embedding_dim=dimensions)
        self.url, self.model, self.dimensions, self.ledger = url, model, dimensions, ledger
        self.http = httpx.AsyncClient(headers={"Authorization": "Bearer " + api_key}, timeout=timeout, follow_redirects=False)
        self.operation_id = "startup"
        self.gate = asyncio.Semaphore(2)

    async def create(self, input_data):
        """Graphiti 查询使用单元素文本列表；整数 token 和多条列表应使用独立的批量契约。"""
        if type(input_data) is list and len(input_data) == 1:
            input_data = input_data[0]
        if type(input_data) is not str:
            raise HarnessError("graph_embedding_input", "图向量入口只接受文本")
        return (await self.create_batch([input_data]))[0]

    async def create_batch(self, input_data_list):
        """每次至多十条文本；批量拆分后的每个 HTTP 请求都单独占用额度。"""
        if type(input_data_list) is not list or len(input_data_list) > 256:
            raise HarnessError("graph_embedding_input", "图向量批量上限为 256 条")
        for text in input_data_list:
            bounded_text(text, "向量文本", 32768)
        vectors = []
        for start in range(0, len(input_data_list), 10):
            batch = input_data_list[start:start + 10]
            async with self.gate:
                call = self.ledger.reserve(self.operation_id, "embedding", self.model)
                try:
                    async with self.http.stream("POST", self.url, json={"model": self.model, "input": batch,
                            "dimensions": self.dimensions, "encoding_format": "float"}) as response:
                        if response.status_code != 200:
                            raise HarnessError("graph_embedding_http", "图向量接口返回非成功状态")
                        raw = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(raw) + len(chunk) > 4 * 1024 * 1024:
                                raise HarnessError("graph_embedding_limit", "图向量响应超过 4 MiB")
                            raw.extend(chunk)
                    body = json_object(raw.decode("utf-8"), limit=4 * 1024 * 1024)
                    data, usage = body.get("data"), body.get("usage", {})
                    if type(usage) is not dict:
                        raise HarnessError("graph_embedding_usage", "图向量用量格式无效")
                    self.ledger.settle(call, input_tokens=usage.get("prompt_tokens"), output_tokens=0, response=True)
                except BaseException as exc:
                    self.ledger.settle(call, error_code=getattr(exc, "code", "graph_embedding_response"))
                    raise
            if (type(data) is not list or len(data) != len(batch)
                    or any(type(item) is not dict or type(item.get("index")) is not int for item in data)
                    or {item["index"] for item in data} != set(range(len(batch)))):
                raise HarnessError("graph_embedding_shape", "图向量响应数量或顺序标识不匹配")
            for item in sorted(data, key=lambda item: item["index"]):
                vector = item.get("embedding")
                if (type(vector) is not list or len(vector) != self.dimensions
                        or any(type(v) not in (int, float) or not math.isfinite(v) for v in vector)):
                    raise HarnessError("graph_embedding_shape", "图向量维度或数值无效")
                vectors.append(vector)
        return vectors

    async def close(self):
        """关闭宿主创建的 HTTP 连接池。"""
        await self.http.aclose()


class NoGeneratedReranker(CrossEncoderClient):
    """检索固定为 RRF；框架若意外请求生成式重排，明确拒绝而不启动隐式模型调用。"""

    async def rank(self, query, passages):
        """配置越界立即失败，不伪造相关性分数。"""
        raise HarnessError("graph_reranker_disabled", "图检索只允许非生成式 RRF 融合")
