"""提供 CSV 演示工具；读取复用 coding 工具的工作区与权限边界，计算保留为本地纯函数。"""

import csv
from decimal import Decimal, localcontext
import io
from pathlib import Path
import re
from typing import Any

from p_ai.security.policy import AccessKind, PermissionPolicy
from p_ai.tools.executor import Tool, ToolError, ToolExecutor
from p_ai.common.validation import object_schema
from p_ai.tools.workspace import Workspace


def make_data_tools(workspace: Path, *, protected_paths: tuple[Path, ...] = ()) -> ToolExecutor:
    """与 coding 工具共用路径规则，演示本身仍只注册读取与 CSV 计算。"""
    permissions = PermissionPolicy(workspace, protected_paths=protected_paths)
    files = Workspace(permissions)

    async def read_text(arguments: dict[str, Any]) -> dict[str, str]:
        """读取演示所需的有界 UTF-8 文本，不再维护第二套文件安全实现。"""
        relative = files.path(arguments["path"])
        return {"path": relative.as_posix(), "text": files.read(relative.as_posix(), limit=8192).text()}

    async def csv_total(arguments: dict[str, Any]) -> dict[str, Any]:
        """严格解析 CSV 和十进制数，拒绝缺列、坏行和被静默跳过的异常值。"""
        try:
            reader = csv.DictReader(io.StringIO(arguments["text"]),
                                    delimiter=arguments["delimiter"], strict=True)
            fields = reader.fieldnames
            column = arguments["column"]
            if not fields or len(set(fields)) != len(fields) or column not in fields:
                raise ToolError("column_missing", "CSV 缺少指定列或表头重复，请核对分隔符和列名")
            # 此上限覆盖 1024 行、每行 12 位整数与 6 位小数，不受宿主 Decimal 设置影响。
            with localcontext() as context:
                context.prec = 32
                total = Decimal(0)
                count = 0
                for row in reader:
                    count += 1
                    if count > 1024 or None in row or any(value is None for value in row.values()):
                        raise ToolError("invalid_csv", "CSV 行数超限或字段数量不一致")
                    value = row[column].strip()
                    if re.fullmatch(r"[-+]?\d{1,12}(?:\.\d{1,6})?", value, re.ASCII) is None:
                        raise ToolError("invalid_number", "目标列必须包含有限的十进制数")
                    total += Decimal(value)
            if count == 0:
                raise ToolError("empty_csv", "CSV 没有可统计的数据行")
            return {"column": column, "row_count": count, "total": format(total, "f")}
        except csv.Error as exc:
            raise ToolError("invalid_csv", "CSV 格式无效") from exc

    return ToolExecutor([
        Tool("read_text", "读取工作目录内 UTF-8 普通文件，最多 8192 字节。",
             object_schema({"path": {"type": "string", "minLength": 1, "maxLength": 512}}, ["path"]),
             read_text, AccessKind.READ),
        Tool("csv_total", "对 CSV 指定列进行精确十进制求和；先核对真实文本中的分隔符。",
             object_schema({"text": {"type": "string", "minLength": 1, "maxLength": 8192},
                            "column": {"type": "string", "minLength": 1, "maxLength": 64},
                            "delimiter": {"enum": [",", ";", "\t", "|"]}},
                           ["text", "column", "delimiter"]), csv_total),
    ], permissions=permissions)
