"""按原始字节游标补读活跃输出；与 OutputBuffer 的有界首尾保留策略保持一致。"""

import json

from p_ai.context.resources import OutputBuffer
from p_ai.tools.executor import ToolError


def page(data: bytes, total: int, omitted: int, head_limit: int, offset: int, limit: int) -> tuple[bytes, int, int]:
    """跨保留缺口时显式返回遗漏数，游标始终指向原始流而非插入的提示文本。"""
    if not 0 <= offset <= total:
        raise ToolError("invalid_cursor", "输出游标超过当前流的范围")
    if not omitted:
        value = data[offset:offset + limit]
        return value, offset + len(value), 0
    marker = f"\n[输出超过保留上限，中间省略 {omitted} 字节]\n".encode()
    head = data[:head_limit]
    tail = data[head_limit + len(marker):]
    ranges = ((0, head), (total - len(tail), tail))
    result, skipped, cursor = bytearray(), 0, offset
    for start, segment in ranges:
        if cursor >= start + len(segment) or len(result) >= limit:
            continue
        if cursor < start:
            skipped += start - cursor
            cursor = start
        part = segment[cursor - start:cursor - start + limit - len(result)]
        result.extend(part)
        cursor += len(part)
    return bytes(result), cursor, skipped


def buffer_page(buffer: OutputBuffer, offset: int, limit: int) -> tuple[bytes, int, int]:
    """只在查询时组装保留内容，高频管道读取不复制整段历史。"""
    return bounded_page(buffer.value(), buffer.total, buffer.omitted_bytes, buffer.limit // 2, offset, limit)


def bounded_page(data, total, omitted, head_limit, offset, limit):
    """控制字符在 JSON 中会膨胀，缩小原始字节页并同步游标，不能执行后因结果过大丢页。"""
    size = int(limit)
    while True:
        result = page(data, total, omitted, head_limit, int(offset), size)
        encoded = json.dumps(result[0].decode("utf-8", errors="replace"), ensure_ascii=False).encode()
        if len(encoded) <= limit + 8 or size <= 1:
            return result
        size = max(1, size // 2)
