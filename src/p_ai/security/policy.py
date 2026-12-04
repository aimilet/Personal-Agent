"""定义三档审批和一次性访问范围；文件服务与进程后端共享实际路径授权。"""

from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
import fnmatch
import json
from pathlib import Path, PurePosixPath
import stat
from typing import Any, Iterator

from p_ai.common.validation import HarnessError


class AccessKind(StrEnum):
    """访问类别由宿主注册，模型不能通过参数修改。"""
    LOCAL = "local"
    READ = "read"
    WRITE = "write"
    COMMAND = "command"
    MCP = "mcp"
    PROCESS = "process"
    PATCH = "patch"
    REMOTE = "remote"


class PermissionMode(StrEnum):
    """审批策略与 OS 沙箱分开；只有 full 取消二者。"""
    REVIEW = "review"
    DEFAULT = "default"
    FULL = "full"


class AccessDenied(HarnessError):
    """可以公开的访问拒绝，不携带文件正文或认证数据。"""


@dataclass(frozen=True)
class PermissionRequest:
    """批准绑定规范路径、完整参数和网络/挂载范围，不跟随命令中的 cd 扩大。"""
    tool: str
    kind: AccessKind
    path: str
    argv: tuple[str, ...] = ()
    timeout: int = 30
    resolved_path: str = ""
    directory: bool = False
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    network: bool = False
    mode: PermissionMode = PermissionMode.DEFAULT
    arguments_json: str = "{}"


@dataclass(frozen=True)
class PermissionDecision:
    """allow/deny/ask；ask 也可作为尚未得到用户回答的持久状态。"""
    action: str
    code: str = "allowed"
    message: str = "权限检查通过"


ApprovalHandler = Callable[[PermissionRequest], Awaitable[bool | None]]


class PermissionPolicy:
    """固定工作区边界，默认自动执行范围内操作，额外范围必须单独批准。"""
    SENSITIVE_NAMES = frozenset({".ssh", ".aws", ".azure", ".gnupg", ".kube",
                                 ".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials.json",
                                 "credentials", "secrets.json", "secrets.yaml", "secrets.yml",
                                 "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"})
    SENSITIVE_PATTERNS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", ".p-ai-write-*")

    def __init__(self, workspace: Path, *, protected_paths: tuple[Path, ...] = (),
                 mode: PermissionMode | str = PermissionMode.DEFAULT) -> None:
        """模型配置和当前会话属于宿主私有路径，review/default 不向工具开放。"""
        self.mode = PermissionMode(mode)
        self.root = workspace.resolve(strict=True)
        if not self.root.is_dir() or (self.root == Path("/") and self.mode != PermissionMode.FULL):
            raise ValueError("工作区必须是现有目录；受限模式不接受文件系统根目录")
        self.protected = tuple(dict.fromkeys(path.resolve() for path in protected_paths))
        self._scope: ContextVar[tuple[PermissionRequest, bool] | None] = ContextVar("p_ai_access_scope", default=None)
        self._aliases: ContextVar[dict[tuple[int, int], str] | None] = ContextVar("p_ai_inode_scope", default=None)

    def resolve(self, value: str) -> Path:
        """解析相对或绝对 Linux 路径，启动工作区不随 cwd 或 cd 改变。"""
        try:
            valid = (type(value) is str and bool(value) and len(value.encode("utf-8")) <= 4096
                     and not any(ord(char) < 32 or ord(char) == 127 for char in value))
        except UnicodeError:
            valid = False
        if not valid or "\\" in value:
            raise AccessDenied("invalid_path", "路径必须是有界的 Linux UTF-8 路径，不能包含控制字符")
        path = Path(value).expanduser()
        if len(path.parts) > 64:
            raise AccessDenied("invalid_path", "路径层级超过上限")
        try:
            return (path if path.is_absolute() else self.root / path).resolve()
        except (OSError, RuntimeError) as exc:
            raise AccessDenied("invalid_path", "路径无法规范化或包含循环链接") from exc

    def private(self, target: Path) -> bool:
        """宿主私有文件保护独立于搜索过滤，full 模式按用户要求不启用该限制。"""
        return self.mode != PermissionMode.FULL and any(target == item or item in target.parents for item in self.protected)

    def private_inode(self, info: Any) -> bool:
        """阻止私有配置通过工作区中的硬链接别名暴露。"""
        if self.mode == PermissionMode.FULL:
            return False
        for path in self.protected:
            try:
                protected = path.stat()
            except FileNotFoundError:
                continue
            if (info.st_dev, info.st_ino) == (protected.st_dev, protected.st_ino):
                return True
        return self.inode_risk(info) == "private"

    def inode_risk(self, info: Any) -> str | None:
        """一次调用内共享元数据扫描，普通单链接文件无需遍历项目。"""
        if self.mode == PermissionMode.FULL or not stat.S_ISREG(info.st_mode) or info.st_nlink <= 1:
            return None
        from p_ai.security.aliases import linked_risks
        risks = self._aliases.get()
        if risks is None:
            risks = linked_risks(self)
            if self._scope.get() is not None:
                self._aliases.set(risks)
        return risks.get((info.st_dev, info.st_ino))

    def target_risk(self, target: Path) -> str | None:
        """规范路径还需核对 inode，敏感文件不能通过普通名称的硬链接绕过审批。"""
        try:
            return self.inode_risk(target.stat())
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise AccessDenied("unsafe_path", "无法检查目标文件元数据") from exc

    def check_inode(self, info: Any) -> None:
        """打开后再核对实际 inode，批准前后的链接替换不能泄露受保护正文。"""
        risk = self.inode_risk(info)
        if self.private_inode(info):
            raise AccessDenied("protected_file", "文件是宿主私有数据的链接别名")
        active = self._scope.get()
        if risk == "sensitive" and not (active and active[1]):
            raise AccessDenied("approval_required", "敏感文件的硬链接需要当前操作的明确批准")

    def sensitive(self, target: Path) -> bool:
        """常见敏感路径需要显式申请；它们的名称仍可在目录列表中看到。"""
        parts = target.relative_to(self.root).parts if target.is_relative_to(self.root) else target.parts
        return any(part.lower() in self.SENSITIVE_NAMES or any(fnmatch.fnmatchcase(part.lower(), pattern)
                    for pattern in self.SENSITIVE_PATTERNS) for part in parts)

    @staticmethod
    def _covers(target: Path, root: str, directory: bool = True) -> bool:
        """目录授权覆盖后代，文件授权只覆盖对应文件。"""
        path = Path(root)
        return target == path or (directory and path in target.parents)

    def check(self, value: str, *, write: bool = False) -> Path:
        """实际 I/O 前再次核对规范路径和当前授权，链接变化不能沿用旧批准。"""
        target = self.resolve(value)
        if self.mode == PermissionMode.FULL:
            return target
        if self.private(target):
            raise AccessDenied("protected_file", "宿主模型配置或当前会话文件不向受限工具开放")
        risk = self.target_risk(target)
        if risk == "private":
            raise AccessDenied("protected_file", "文件是宿主私有数据的链接别名")
        sensitive = self.sensitive(target) or risk == "sensitive"
        active = self._scope.get()
        if active is not None:
            scope, explicit = active
            roots = scope.write_paths if write else (*scope.read_paths, *scope.write_paths)
            if scope.kind == AccessKind.COMMAND and not sensitive:
                roots = (*roots, str(self.root))
            if any(self._covers(target, root, Path(root).is_dir()) for root in roots):
                return target
            if scope.kind in (AccessKind.READ, AccessKind.WRITE) and (not write or scope.kind == AccessKind.WRITE):
                if self._covers(target, scope.resolved_path, scope.directory) and (explicit or not sensitive):
                    return target
        if target.is_relative_to(self.root) and not sensitive:
            if not write or self.mode == PermissionMode.DEFAULT:
                return target
        raise AccessDenied("approval_required", "访问需要当前操作的明确批准")

    def path(self, value: str, *, write: bool = False) -> PurePosixPath:
        """返回工作区相对路径或已批准的绝对路径，供文件服务使用。"""
        target = self.check(value, write=write)
        return PurePosixPath(target.relative_to(self.root) if target.is_relative_to(self.root) else target)

    def visible(self, value: str) -> bool:
        """目录发现仅隐藏宿主私有路径，不因依赖目录或搜索偏好隐藏其他条目。"""
        try:
            return not self.private(self.resolve(value))
        except AccessDenied:
            return False

    @contextmanager
    def activate(self, request: PermissionRequest, explicit: bool = False) -> Iterator[None]:
        """只在已批准调用的异步上下文内授予能力，结束后立即撤销。"""
        token = self._scope.set((request, explicit))
        aliases_token = self._aliases.set(None)
        try:
            yield
        finally:
            self._aliases.reset(aliases_token)
            self._scope.reset(token)

    def command_scope(self, argv: tuple[str, ...], cwd: str, options: dict[str, Any]) -> PermissionRequest:
        """进程后端只使用执行器已经批准的范围；直接调用仍受当前模式约束。"""
        active = self._scope.get()
        if active is not None and active[0].kind == AccessKind.COMMAND:
            request = active[0]
            if request.argv != argv or request.resolved_path != str(self.resolve(cwd)):
                raise AccessDenied("permission_changed", "后端命令与获准操作不一致")
            return request
        request, decision = self.inspect("exec_command", AccessKind.COMMAND, {"argv": list(argv), "cwd": cwd, **options})
        if decision.action != "allow":
            raise AccessDenied(decision.code, decision.message)
        return request

    def inspect(self, tool: str, kind: AccessKind, arguments: dict[str, Any]) -> tuple[PermissionRequest, PermissionDecision]:
        """生成具体可审阅请求，工作区外或网络授权由宿主回答，不能由模型伪造。"""
        if kind == AccessKind.MCP:
            from p_ai.security.mcp import inspect_mcp
            return inspect_mcp(self, tool, arguments)
        if kind == AccessKind.REMOTE:
            from p_ai.security.remote import inspect_remote
            return inspect_remote(self, tool, arguments)
        if kind == AccessKind.PATCH:
            requests = [self.inspect(tool, AccessKind.WRITE, {"path": path}) for path in arguments["paths"]]
            paths = tuple(request.resolved_path for request, _ in requests)
            request = PermissionRequest(tool, kind, ".", resolved_path=str(self.root), write_paths=paths,
                                        mode=self.mode, arguments_json=json.dumps(arguments, ensure_ascii=False, sort_keys=True))
            decision = next((decision for _, decision in requests if decision.action == "deny"), None)
            if decision is None:
                decision = next((decision for _, decision in requests if decision.action == "ask"), PermissionDecision("allow"))
            return request, decision
        if kind == AccessKind.PROCESS:
            request, decision = self.inspect(tool, AccessKind.COMMAND, arguments)
            if decision.action != "deny":
                ask = self.mode == PermissionMode.REVIEW and arguments["control"] == "input"
                decision = PermissionDecision("ask", "approval_required", "等待本次进程输入批准") if ask else PermissionDecision("allow")
            return request, decision
        raw = arguments.get("cwd", ".") if kind == AccessKind.COMMAND else arguments.get("path", ".")
        try:
            target = self.resolve(raw)
            risk = self.target_risk(target)
            read_paths = tuple(str(self.resolve(path)) for path in arguments.get("read_paths", ()))
            write_paths = tuple(str(self.resolve(path)) for path in arguments.get("write_paths", ()))
            if kind == AccessKind.COMMAND and not target.is_relative_to(self.root):
                write_paths = tuple(dict.fromkeys((*write_paths, str(target))))
            request = PermissionRequest(tool, kind, raw, tuple(arguments.get("argv", ())), int(arguments.get("timeout", 30)),
                                        str(target), target.is_dir(), read_paths, write_paths,
                                        bool(arguments.get("network", False)) or self.mode == PermissionMode.FULL,
                                        self.mode, json.dumps(arguments, ensure_ascii=False, sort_keys=True))
            if self.private(target) or risk == "private" or any(self.private(Path(path)) for path in (*read_paths, *write_paths)):
                return request, PermissionDecision("deny", "protected_file", "宿主模型配置或当前会话文件不向受限工具开放")
        except AccessDenied as exc:
            return PermissionRequest(tool, kind, raw), PermissionDecision("deny", exc.code, str(exc))
        if kind == AccessKind.COMMAND and (not request.argv or not request.argv[0].strip() or len(request.argv) > 64
                or any(type(arg) is not str or "\x00" in arg or len(arg.encode("utf-8")) > 8192 for arg in request.argv)
                or sum(len(arg.encode("utf-8")) for arg in request.argv) > 16_384):
            return request, PermissionDecision("deny", "invalid_command", "命令参数无效或超过长度上限")
        if self.mode == PermissionMode.FULL:
            return request, PermissionDecision("allow")
        extra = (not target.is_relative_to(self.root) or self.sensitive(target) or risk == "sensitive"
                 or bool(read_paths or write_paths) or request.network)
        ask = extra or (self.mode == PermissionMode.REVIEW and kind in (AccessKind.WRITE, AccessKind.COMMAND))
        return request, PermissionDecision("ask", "approval_required", "等待当前操作批准") if ask else PermissionDecision("allow")
