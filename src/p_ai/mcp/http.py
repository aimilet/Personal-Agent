"""为官方 Streamable HTTP 增加固定目的地、大小边界和密钥环境隔离。"""

from contextlib import asynccontextmanager

import httpx2
from mcp.client.streamable_http import streamable_http_client

from p_ai.common.validation import HarnessError, json_object
from p_ai.mcp.logging import install_log_filters

MAX_HTTP_BYTES = 2_097_152


class LimitedStream(httpx2.AsyncByteStream):
    """限制单次响应流，SSE 单事件还由 SDK 独立限制。"""

    def __init__(self, stream):
        """接管底层流的关闭责任，不复制完整响应。"""
        self.stream = stream

    async def __aiter__(self):
        """大小超限时停止读取；中断不等于远端没有产生效果。"""
        total = 0
        async for chunk in self.stream:
            total += len(chunk)
            if total > MAX_HTTP_BYTES:
                raise HarnessError("mcp_response_too_large", "MCP HTTP 响应超过保留上限")
            yield chunk

    async def aclose(self):
        """关闭连接，不能在容量错误后留下后台流。"""
        await self.stream.aclose()


class BoundedHTTPTransport(httpx2.AsyncBaseTransport):
    """认证只发往配置的精确 URL，不跟随服务器重定向扩展权限范围。"""

    def __init__(self, url: str):
        """重试由上层运行器管理；MCP 工具请求本身不自动重发。"""
        self.url = httpx2.URL(url)
        self.inner = httpx2.AsyncHTTPTransport(retries=0, trust_env=False)
        install_log_filters()

    async def handle_async_request(self, request):
        """限制报文和解码路径，拒绝跨端点、重定向与压缩响应绕过大小检查。"""
        if request.url != self.url or request.method not in {"GET", "POST", "DELETE"}:
            raise HarnessError("mcp_destination_changed", "MCP 请求目的地超出已配置范围")
        request.headers["Accept-Encoding"] = "identity"
        response = await self.inner.handle_async_request(request)
        if 300 <= response.status_code < 400:
            await response.aclose()
            raise HarnessError("mcp_redirect_denied", "MCP 端点发生重定向，请在配置中明确使用最终地址")
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise HarnessError("mcp_encoded_response", "MCP 端点必须提供未压缩的有界响应")
        stream = LimitedStream(response.stream)
        headers = response.headers
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json":
            try:
                chunks = [chunk async for chunk in stream]
                content = b"".join(chunks)
                if content or response.status_code not in (202, 204):
                    json_object(content.decode("utf-8"), MAX_HTTP_BYTES)
            finally:
                await stream.aclose()
            return httpx2.Response(response.status_code, headers=headers, content=content, extensions=response.extensions)
        return httpx2.Response(response.status_code, headers=headers, stream=stream, extensions=response.extensions)

    async def aclose(self):
        """释放连接池，不保留认证会话。"""
        await self.inner.aclose()


@asynccontextmanager
async def http_transport(url: str, headers: dict[str, str], timeout: int):
    """仅使用宿主选择的认证头；SDK 处理协议头、会话及 SSE，不启用 OAuth 交互。"""
    async with httpx2.AsyncClient(headers=headers, transport=BoundedHTTPTransport(url), timeout=timeout,
                                  follow_redirects=False, trust_env=False) as client:
        async with streamable_http_client(url, http_client=client, max_sse_event_size=1_048_576) as streams:
            yield streams
