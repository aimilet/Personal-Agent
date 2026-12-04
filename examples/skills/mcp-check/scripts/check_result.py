"""校验 mcp-check Skill 生成的 JSON；只读取指定文件，实际 MCP 调用证据由 Harness 保存。"""

import argparse
import json
from pathlib import Path


def unique_fields(pairs):
    """重复字段会让不同解析器产生歧义，检查文件时直接拒绝。"""
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("结果文件包含重复字段")
        result[name] = value
    return result


def verify(path: Path) -> None:
    """读取有界 UTF-8 JSON，检查精确字段、整数类型和真实算术关系。"""
    with path.open("rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("结果文件超过 4 KiB")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    if type(data) is not dict or set(data) != {"left", "right", "sum"}:
        raise ValueError("结果文件必须只包含 left、right、sum")
    if any(type(value) is not int for value in data.values()):
        raise ValueError("三个字段必须都是整数")
    if any(abs(data[key]) > 1_000_000_000 for key in ("left", "right")):
        raise ValueError("输入整数超出示例范围")
    if data["sum"] != data["left"] + data["right"]:
        raise ValueError("文件中的和与输入不一致")


def main() -> int:
    """返回可供 run_command 和用户核对的退出码，不输出原始异常或文件正文。"""
    parser = argparse.ArgumentParser(description="核对 MCP 算术结果文件")
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        verify(args.file)
    except (OSError, ValueError, UnicodeError, RecursionError):
        print("校验失败：请核对结果文件是否可读、格式正确且算术一致。")
        return 1
    print("校验通过：文件格式和算术结果一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
