"""独立 QQ 邮箱 MCP stdio 入口；SDK 负责协议，固定 schema 与只读后端负责业务边界。"""

import argparse
import asyncio
import json
import logging
from pathlib import Path

import mcp_types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from p_ai.app.storage import read_json
from p_ai.common.validation import HarnessError, object_schema, validate_schema
from personal_assistant.connectors.contracts import MailAccount, MailError
from personal_assistant.connectors.mailbox import ImapMailbox

TOKEN = {"type": "string", "minLength": 1, "maxLength": 2048, "pattern": "^[A-Za-z0-9_-]+$"}
PAGING = object_schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": TOKEN}, [])
SCHEMAS = {"mail_status": object_schema({}, []), "mail_list_messages": PAGING,
           "mail_sync": PAGING, "mail_read_message": object_schema({"message_id": TOKEN}, ["message_id"])}
DESCRIPTIONS = {"mail_status": "验证绑定 QQ 账号的只读连接，不返回授权码。",
                "mail_list_messages": "分页读取绑定文件夹的邮件头，不改变已读标记。",
                "mail_read_message": "读取当前账号与 UID 世代中的指定邮件；附件只返回元数据。",
                "mail_sync": "读取一页新增邮件及游标；首次历史快照不会授权创建工作。"}


def build_server(mailbox):
    """原始参数先按固定 JSON Schema 校验，不接受 SDK 类型转换或额外字段。"""
    async def list_tools(context, params):
        """只有四个固定只读工具，没有设置账号、发送邮件或任意服务器配置工具。"""
        return mcp_types.ListToolsResult(tools=[mcp_types.Tool(name=name, description=DESCRIPTIONS[name],
            inputSchema=schema, annotations=mcp_types.ToolAnnotations(readOnlyHint=True, destructiveHint=False))
            for name, schema in SCHEMAS.items()])

    async def call_tool(context, params):
        """MCP 错误明确返回 isError；错误正文只包含固定说明，不回显参数或凭据。"""
        try:
            if params.name not in SCHEMAS:
                raise MailError("mail_tool_unknown", "未注册的邮箱工具")
            arguments = params.arguments or {}
            validate_schema(arguments, SCHEMAS[params.name], "邮箱工具参数")
            method = {"mail_status": mailbox.status, "mail_list_messages": mailbox.list_messages,
                      "mail_read_message": mailbox.read, "mail_sync": mailbox.sync}[params.name]
            value = await asyncio.to_thread(method, **arguments)
            failed = False
        except HarnessError as exc:
            value, failed = {"ok": False, "error": {"code": exc.code, "message": "QQ 邮箱请求被拒绝或未取得有效结果"}}, True
        content = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=content)],
                                       structuredContent=value, isError=failed)

    return Server("personal-assistant-qq-mail", version="1.0", on_list_tools=list_tools, on_call_tool=call_tool)


async def serve(mailbox):
    """stdout 只发送 SDK JSON-RPC，服务器配置始终由启动宿主固定。"""
    server = build_server(mailbox)
    async with stdio_server() as (incoming, outgoing):
        await server.run(incoming, outgoing, server.create_initialization_options())


def main():
    """账号文件必须是受保护的私有 JSON；命令行仅接受文件路径。"""
    parser = argparse.ArgumentParser(description="QQ 邮箱只读 MCP stdio 服务")
    parser.add_argument("--account-file", required=True, type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.ERROR)
    try:
        account = MailAccount.from_dict(read_json(args.account_file.absolute(), limit=4096))
        asyncio.run(serve(ImapMailbox(account)))
    except (HarnessError, OSError):
        raise SystemExit("QQ 邮箱私有配置或服务启动失败") from None


if __name__ == "__main__":
    main()
