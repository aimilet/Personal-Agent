"""解析宿主提供的扩展声明；统一配置文件由 app 读取，认证仅从指定环境变量取出。"""

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

from p_ai.common.validation import HarnessError, bounded_text, json_snapshot


def fingerprint(value: Any) -> str:
    """用稳定摘要绑定扩展声明，配置正文和凭据不进入工具目录。"""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def string_map(value: Any, label: str, *, environment: bool = False) -> dict[str, str]:
    """限制配置映射的数量、字段类型与控制字符，拒绝注入环境或 HTTP 报文结构。"""
    if type(value) is not dict or len(value) > 32:
        raise HarnessError("invalid_extensions", f"{label}必须是最多 32 项的对象")
    for key, item in value.items():
        pattern = r"[A-Za-z_][A-Za-z0-9_]{0,63}" if environment else r"[A-Za-z][A-Za-z0-9-]{0,63}"
        if type(key) is not str or re.fullmatch(pattern, key) is None:
            raise HarnessError("invalid_extensions", f"{label}名称格式无效")
        bounded_text(item, label, 8192, empty=True)
        if any(char in item for char in ("\0", "\r", "\n")):
            raise HarnessError("invalid_extensions", f"{label}不能包含 NUL 或换行")
    return dict(value)


def path_list(value: Any, label: str, root: Path) -> tuple[str, ...]:
    """路径由宿主配置，不从服务器回复推导挂载或技能目录。"""
    if type(value) is not list or len(value) > 16:
        raise HarnessError("invalid_extensions", f"{label}必须是最多 16 项的路径列表")
    result = []
    for item in value:
        bounded_text(item, label, 4096)
        if any(ord(char) < 32 or ord(char) == 127 for char in item) or "\\" in item:
            raise HarnessError("invalid_extensions", f"{label}不是有效 Linux 路径")
        path = Path(item).expanduser()
        result.append(str((path if path.is_absolute() else root / path).resolve()))
    return tuple(dict.fromkeys(result))


@dataclass(frozen=True)
class ServerConfig:
    """一个受信任的服务器启动/连接声明，私有环境和地址不参与 repr。"""
    name: str
    transport: str
    description: str
    argv: tuple[str, ...] = ()
    cwd: str = "."
    network: bool = False
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    timeout: int = 30
    url: str = field(default="", repr=False)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    env_from_env: dict[str, str] = field(default_factory=dict, repr=False)
    headers_from_env: dict[str, str] = field(default_factory=dict, repr=False)
    environment: dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    @property
    def digest(self) -> str:
        """凭据值可轮换，服务器位置、启动参数和凭据来源必须保持相同。"""
        return fingerprint({key: value for key, value in self.__dict__.items() if key != "environment"})

    @property
    def secrets(self) -> tuple[str, ...]:
        """只把显式声明的认证来源作为秘密；普通环境开关不是待脱敏凭据。"""
        values = [self.environment[name] for name in (*self.env_from_env.values(), *self.headers_from_env.values())
                  if self.environment.get(name)]
        values.extend(value[7:] for value in tuple(values) if value.lower().startswith("bearer "))
        return tuple(dict.fromkeys(values))

    def credentials(self) -> tuple[dict[str, str], dict[str, str]]:
        """仅使用启动时捕获的环境，不让批准等待期间的环境变化替换认证。"""
        def resolve(mapping):
            """只展开配置声明的变量，缺失或异常认证值不能进入传输层。"""
            result = {}
            for target, variable in mapping.items():
                if not self.environment.get(variable):
                    raise HarnessError("missing_extension_env", f"请设置 MCP 环境变量 {variable}")
                value = self.environment[variable]
                bounded_text(value, "MCP 环境值", 8192)
                if any(char in value for char in ("\0", "\r", "\n")):
                    raise HarnessError("invalid_extension_env", "MCP 环境值不能含控制换行")
                result[target] = value
            return result
        return {**self.env, **resolve(self.env_from_env)}, resolve(self.headers_from_env)

    def scope(self, method: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """生成冻结审批材料；不展示认证值，也不接受模型提供的网络或挂载声明。"""
        return {"server": self.name, "transport": self.transport, "method": method, "parameters": arguments,
                "binding": self.digest, "argv": list(self.argv), "cwd": self.cwd, "network": self.network,
                "read_paths": list(self.read_paths), "write_paths": list(self.write_paths), "timeout": self.timeout,
                "endpoint": self.url, "environment_names": sorted(set(self.env) | set(self.env_from_env)),
                "credential_header_names": sorted(self.headers_from_env),
                "process_lifetime": "当前运行直到暂停或退出" if self.transport == "stdio" else None}


@dataclass(frozen=True)
class ExtensionConfig:
    """配置文件位置仅供宿主保护；无文件时也可发现本地 Agent Skills。"""
    path: Path | None
    skill_directories: tuple[str, ...] | None
    servers: tuple[ServerConfig, ...]

    @property
    def secrets(self) -> tuple[str, ...]:
        """供单文件会话统一脱敏，不将认证复制为模型可见信息。"""
        return tuple(secret for server in self.servers for secret in server.secrets)


def parse_extensions(value: dict, workspace: Path, *, path: Path | None = None) -> ExtensionConfig:
    """从内存声明构造扩展；MCP 相对路径继续固定到启动工作区，不另读配置文件。"""
    data = json_snapshot(value, 131_072)
    if type(data) is not dict or not set(data).issubset({"skills", "mcpServers"}):
        raise HarnessError("invalid_extensions", "扩展配置含未知字段")
    skills, servers = data.get("skills", {}), data.get("mcpServers", {})
    if type(skills) is not dict or not set(skills).issubset({"directories"}):
        raise HarnessError("invalid_extensions", "skills 配置只接受 directories")
    if type(servers) is not dict or len(servers) > 16:
        raise HarnessError("invalid_extensions", "mcpServers 必须是最多 16 项的对象")
    roots = path_list(skills["directories"], "Skill 目录", workspace) if "directories" in skills else None
    return ExtensionConfig(path.absolute() if path else None, roots, tuple(parse_server(name, value, workspace) for name, value in servers.items()))


def parse_server(name: str, value: Any, root: Path) -> ServerConfig:
    """支持标准 stdio 和 Streamable HTTP，认证不在配置中内联为 HTTP 头。"""
    if type(name) is not str or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) is None:
        raise HarnessError("invalid_extensions", "MCP 服务器名称格式无效")
    value = json_snapshot(value, 32_768)
    if type(value) is not dict:
        raise HarnessError("invalid_extensions", "MCP 服务器配置必须是对象")
    transport = value.get("transport", "stdio" if "command" in value else "streamable_http")
    common = {"transport", "description", "timeout"}
    allowed = common | ({"command", "args", "cwd", "network", "read_paths", "write_paths", "env", "env_from_env"}
                        if transport == "stdio" else {"url", "headers_from_env"})
    if transport not in ("stdio", "streamable_http") or not set(value).issubset(allowed):
        raise HarnessError("invalid_extensions", "MCP 传输类型或配置字段无效")
    description = bounded_text(value.get("description", name), "MCP 描述", 2048)
    timeout = value.get("timeout", 30)
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise HarnessError("invalid_extensions", "MCP timeout 必须是 1 到 120 秒的整数")
    if transport == "stdio":
        command = bounded_text(value.get("command"), "MCP 命令", 2048)
        args = value.get("args", [])
        if type(args) is not list or len(args) > 63:
            raise HarnessError("invalid_extensions", "MCP args 必须是最多 63 项的列表")
        for argument in [command, *args]:
            bounded_text(argument, "MCP 命令参数", 2048, empty=True)
            if "\0" in argument:
                raise HarnessError("invalid_extensions", "MCP 命令参数不能含 NUL")
        if type(value.get("network", False)) is not bool:
            raise HarnessError("invalid_extensions", "MCP network 必须是布尔值")
        env = string_map(value.get("env", {}), "MCP env", environment=True)
        sources = string_map(value.get("env_from_env", {}), "MCP env_from_env", environment=True)
        for variable in sources.values():
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", variable) is None:
                raise HarnessError("invalid_extensions", "MCP 环境变量来源名称无效")
        return ServerConfig(name, transport, description, (command, *args),
            path_list([value.get("cwd", ".")], "MCP cwd", root)[0], value.get("network", False),
            path_list(value.get("read_paths", []), "MCP read_paths", root),
            path_list(value.get("write_paths", []), "MCP write_paths", root), timeout,
            env=env, env_from_env=sources,
            environment={name: os.environ[name] for name in sources.values() if name in os.environ})
    url = bounded_text(value.get("url"), "MCP URL", 4096)
    try:
        parsed = urlsplit(url)
        valid = (parsed.hostname and (parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}))
                 and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
                 and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\" for char in url))
        parsed.port
    except ValueError:
        valid = False
    if not valid:
        raise HarnessError("invalid_extensions", "MCP URL 必须是无内联凭据的 HTTPS 地址，或本机 HTTP 地址")
    headers = string_map(value.get("headers_from_env", {}), "MCP headers_from_env")
    forbidden = {"host", "origin", "accept", "content-type", "content-length", "connection", "transfer-encoding", "last-event-id"}
    if (len({key.lower() for key in headers}) != len(headers)
            or any(key.lower() in forbidden or key.lower().startswith("mcp-") for key in headers)
            or any(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) is None for name in headers.values())):
        raise HarnessError("invalid_extensions", "MCP 认证头重复、覆盖协议头或来源变量无效")
    return ServerConfig(name, transport, description, cwd=str(root), network=True, timeout=timeout,
                        url=url, headers_from_env=headers,
                        environment={name: os.environ[name] for name in headers.values() if name in os.environ})
