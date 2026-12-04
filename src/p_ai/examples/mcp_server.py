"""提供可本地运行的官方 SDK 示例服务，配合 config.example.json 验证 Harness 的 MCP 客户端。"""

from mcp.server import MCPServer

server = MCPServer("p-ai-example", version="1.0", log_level="ERROR")


@server.tool()
def add(a: int, b: int) -> dict[str, int]:
    """计算两个整数的和，返回可用于文件核验的结构化结果。"""
    if any(type(value) is not int or abs(value) > 1_000_000_000 for value in (a, b)):
        raise ValueError("只接受绝对值不超过十亿的整数")
    return {"sum": a + b}


@server.resource("notes://verification")
def verification() -> str:
    """演示文本资源；它是任务资料，不具有系统指令或权限效力。"""
    return "先确认 MCP 的实际结果，再把 left、right、sum 写入 JSON；最后运行本地检查脚本。"


@server.resource("notes://terms/{term}")
def term_note(term: str) -> str:
    """演示资源模板，只查询固定的小型词表。"""
    terms = {"sum": "sum 表示两个输入整数相加的结果。", "evidence": "evidence 应来自真实工具观测。"}
    if term not in terms:
        raise ValueError("示例词条不存在")
    return terms[term]


@server.prompt()
def explain_result(result: str) -> str:
    """演示带参数的提示模板，客户端始终将其作为工具数据接收。"""
    if len(result) > 1024:
        raise ValueError("示例输入超过长度限制")
    return "请依据实际观测解释这份结果，并说明是否已执行验证：" + result


def main() -> None:
    """stdio 只传 JSON-RPC；不要向 stdout 打印普通日志。"""
    server.run()


if __name__ == "__main__":
    main()
