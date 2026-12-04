"""解析严格的文本补丁子集；只生成变更描述，不访问文件或替调用方授予权限。"""

from dataclasses import dataclass

from p_ai.tools.executor import ToolError


@dataclass(frozen=True)
class FilePatch:
    """一个目标文件的操作及补丁行；路径仍需经过 Workspace 的实际路径检查。"""
    operation: str
    path: str
    lines: tuple[str, ...]


def parse_patch(text: str) -> list[FilePatch]:
    """完整解析再执行；拒绝重复路径、未知标记、二进制内容和不完整封装。"""
    if not isinstance(text, str) or len(text.encode()) > 12_288 or "\0" in text:
        raise ToolError("invalid_patch", "补丁必须是最多 12 KiB 的 UTF-8 文本")
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    lines = [line.removesuffix("\r") for line in lines]
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ToolError("invalid_patch", "补丁必须包含完整的 Begin Patch 与 End Patch")
    patches, index = [], 1
    headers = {"*** Add File: ": "add", "*** Update File: ": "update", "*** Delete File: ": "delete"}
    while index < len(lines) - 1:
        line = lines[index]
        prefix = next((item for item in headers if line.startswith(item)), None)
        if prefix is None:
            raise ToolError("invalid_patch", "仅支持 Add File、Update File 和 Delete File")
        path = line[len(prefix):]
        if not path or len(path.encode()) > 512 or any(ord(char) < 32 for char in path):
            raise ToolError("invalid_patch", "补丁路径无效")
        index += 1
        body = []
        while index < len(lines) - 1 and not any(lines[index].startswith(item) for item in headers):
            item = lines[index]
            if item.startswith("***") and item != "*** End of File":
                raise ToolError("invalid_patch", "补丁包含不支持的操作标记")
            body.append(item)
            index += 1
        operation = headers[prefix]
        if (operation == "delete" and body or operation == "add" and any(not item.startswith("+") for item in body)
                or operation == "update" and (not body or not body[0].startswith("@@"))):
            raise ToolError("invalid_patch", "文件操作与补丁正文不匹配")
        patches.append(FilePatch(operation, path, tuple(body)))
    if not 1 <= len(patches) <= 16 or len({item.path for item in patches}) != len(patches):
        raise ToolError("invalid_patch", "补丁需要 1–16 个不同目标文件")
    return patches


def apply_hunks(original: str, patch: FilePatch) -> str:
    """精确匹配上下文且拒绝歧义，保留已有文件的换行风格与末尾换行状态。"""
    if patch.operation == "add":
        return "".join(item[1:] + "\n" for item in patch.lines)
    normalized = original.replace("\r\n", "\n")
    if "\r" in normalized or "\r\n" in original and "\n" in original.replace("\r\n", ""):
        raise ToolError("unsupported_newlines", "补丁要求统一 LF 或 CRLF，不能隐式归一化混合换行；请用精确编辑工具修改")
    source = normalized.split("\n")
    if source[-1] == "":
        source.pop()
    result, cursor, index = [], 0, 0
    lines = patch.lines
    while index < len(lines):
        if not lines[index].startswith("@@"):
            raise ToolError("invalid_patch", "每个修改块必须以 @@ 开始")
        index += 1
        old, new, at_end = [], [], False
        while index < len(lines) and not lines[index].startswith("@@"):
            item = lines[index]
            index += 1
            if item == "*** End of File":
                at_end = True
                if index != len(lines):
                    raise ToolError("invalid_patch", "End of File 必须位于文件补丁末尾")
                break
            if not item or item[0] not in " +-":
                raise ToolError("invalid_patch", "修改行必须以空格、+ 或 - 开头")
            if item[0] != "+":
                old.append(item[1:])
            if item[0] != "-":
                new.append(item[1:])
        matches = [pos for pos in range(cursor, len(source) - len(old) + 1)
                   if source[pos:pos + len(old)] == old and (not at_end or pos + len(old) == len(source))]
        if len(matches) != 1:
            raise ToolError("patch_conflict", "补丁上下文没有唯一精确匹配，请重新读取文件")
        start = matches[0]
        result.extend(source[cursor:start])
        result.extend(new)
        cursor = start + len(old)
    result.extend(source[cursor:])
    newline = "\r\n" if "\r\n" in original and "\n" not in original.replace("\r\n", "") else "\n"
    return newline.join(result) + (newline if result and (not original or original.endswith("\n")) else "")
