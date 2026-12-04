"""应用与独立图进程共享的数据边界；只传有来源的记忆及有界查询，不提供 Cypher 或连接覆盖。"""

import re

from p_ai.common.validation import HarnessError, bounded_text, json_snapshot
from personal_assistant.contracts import parse_time, timestamp

MEMORY_FIELDS = {"id", "version", "source_id", "source_hash", "kind", "subject", "scope", "content",
                 "confirmation", "recorded_at", "valid_until"}


def identifier(value, label="图对象标识") -> str:
    """限制协议身份的字符与字节数，不把它当作文件名或数据库标识符执行。"""
    bounded_text(value, label, 128)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value) is None:
        raise HarnessError("invalid_graph_identifier", label + "格式无效")
    return value


def memory_input(value: dict) -> dict:
    """类型、时间、来源及版本全部校验后才准许进入图抽取。"""
    if type(value) is not dict or set(value) != MEMORY_FIELDS:
        raise HarnessError("invalid_graph_memory", "图记忆字段不完整或含未知字段")
    value = json_snapshot(value, limit=24576)
    identifier(value["id"])
    identifier(value["source_id"])
    if type(value["version"]) is not int or not 1 <= value["version"] <= 2147483647:
        raise HarnessError("invalid_graph_memory", "图记忆版本须为正整数")
    if type(value["source_hash"]) is not str or re.fullmatch(r"[0-9a-f]{64}", value["source_hash"]) is None:
        raise HarnessError("invalid_graph_memory", "图来源摘要无效")
    if value["kind"] not in ("episodic", "semantic", "procedural") or value["subject"] not in ("user", "other", "unknown"):
        raise HarnessError("invalid_graph_memory", "图记忆类型或主体无效")
    if value["confirmation"] not in ("confirmed", "candidate"):
        raise HarnessError("invalid_graph_memory", "图推断不能产生用户确认")
    bounded_text(value["scope"], "图记忆范围", 512)
    bounded_text(value["content"], "图记忆正文", 16384)
    value["recorded_at"] = timestamp(parse_time(value["recorded_at"]))
    if value["valid_until"] is not None:
        value["valid_until"] = timestamp(parse_time(value["valid_until"]))
    return value


def query_input(value: dict) -> dict:
    """查询只开放正文、范围、历史时刻和数量；权限和连接均来自宿主。"""
    if type(value) is not dict or not set(value).issubset({"query", "scopes", "as_of", "limit"}) or "query" not in value:
        raise HarnessError("invalid_graph_query", "图查询字段无效")
    value = json_snapshot(value)
    bounded_text(value["query"], "图查询", 4096)
    value.setdefault("limit", 16)
    value.setdefault("scopes", [])
    value.setdefault("as_of", None)
    if type(value["limit"]) is not int or not 1 <= value["limit"] <= 64:
        raise HarnessError("invalid_graph_query", "图查询最多返回 64 项")
    if type(value["scopes"]) is not list or len(value["scopes"]) > 32:
        raise HarnessError("invalid_graph_query", "图查询范围数量无效")
    for item in value["scopes"]:
        bounded_text(item, "图查询范围", 512)
    if value["as_of"] is not None:
        value["as_of"] = timestamp(parse_time(value["as_of"]))
    return value
