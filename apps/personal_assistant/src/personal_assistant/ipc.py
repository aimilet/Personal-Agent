"""宿主与本地客户端共用的有界 Unix socket 协议；只传 JSON，检查私有目录、socket 权限和对端 UID。"""

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import stat
import struct
from uuid import uuid4

from p_ai.app.storage import directory
from p_ai.common.validation import HarnessError, json_object, json_snapshot

VERSION = 1
REQUEST_LIMIT = 65536
RESPONSE_LIMIT = 1048576
SOCKET_NAME = "host.sock"


class IPCError(HarnessError):
    """区分请求尚未发送与回执丢失，客户端不得把通信失败当作业务未执行。"""

    def __init__(self, code, message, *, request_id=None, uncertain=False):
        """消息只包含固定说明和关联身份，不回显请求正文。"""
        super().__init__(code, message)
        self.request_id, self.uncertain = request_id, uncertain


def request_id():
    """每次用户操作使用独立稳定身份；显式重试同一操作时保留它。"""
    return "rpc_" + uuid4().hex


@contextmanager
def socket_directory(root: Path):
    """逐级拒绝链接与非私有目录；持有目录 FD，路径重命名不会改变本次访问对象。"""
    if not root.is_absolute() or root == Path("/") or ".." in root.parts:
        raise IPCError("invalid_host_path", "宿主数据目录必须为规范绝对路径")
    with directory(root, private=True), directory(root / "state", private=True) as descriptor:
        yield descriptor


def socket_address(descriptor):
    """通过已核对目录的 FD 访问固定端点，同时避免 Linux Unix socket 的长路径限制。"""
    if not hasattr(socket, "SO_PEERCRED") or not Path("/proc/self/fd").is_dir():
        raise IPCError("host_platform", "本地宿主目前仅支持 Linux／WSL")
    return f"/proc/self/fd/{descriptor}/{SOCKET_NAME}"


def socket_identity(descriptor):
    """不能把普通文件、链接或其他用户的端点当作助理宿主。"""
    value = os.stat(SOCKET_NAME, dir_fd=descriptor, follow_symlinks=False)
    if not stat.S_ISSOCK(value.st_mode) or value.st_uid != os.getuid() or stat.S_IMODE(value.st_mode) != 0o600:
        raise IPCError("host_socket_private", "宿主端点必须是当前用户的私有 socket")
    return value.st_dev, value.st_ino


def check_peer(writer):
    """双方都核对内核返回的 UID，不信任 JSON 中声明的账号或进程身份。"""
    channel = writer.get_extra_info("socket")
    _, uid, _ = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    if uid != os.getuid():
        raise IPCError("host_peer_denied", "只允许当前本机用户连接助理宿主")


async def read_frame(reader, limit):
    """先检查四字节长度再读取正文，拒绝超限、重复字段和非标准 JSON。"""
    length = struct.unpack("!I", await reader.readexactly(4))[0]
    if not 1 <= length <= limit:
        raise IPCError("host_frame_limit", "本地通信数据超出允许范围")
    try:
        return json_object((await reader.readexactly(length)).decode("utf-8"), limit=limit)
    except (UnicodeError, HarnessError):
        raise IPCError("host_frame_invalid", "本地通信必须使用有效 UTF-8 JSON 对象") from None


async def write_frame(writer, value, limit):
    """输出也按同一字节和 JSON 边界检查，不能无限积压到慢客户端。"""
    payload = json.dumps(json_snapshot(value, limit), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > limit:
        raise IPCError("host_frame_limit", "本地通信数据超出允许范围")
    writer.write(struct.pack("!I", len(payload)) + payload)
    await writer.drain()


class Client:
    """无数据库访问的异步客户端；一次连接承载一个请求，不自动重放任何业务命令。"""

    def __init__(self, root: Path, *, timeout=35):
        """宿主代次来自 hello；每个客户端的监听游标由监听调用方单独保存。"""
        self.root, self.timeout = Path(root), timeout
        self.instance = None

    async def call(self, method, params=None, *, identity=None, timeout=None):
        """连接断开后只报告不确定性；同一输入需要重试时由调用方显式提供原 identity。"""
        identity = request_id() if identity is None else identity
        packet = {"version": VERSION, "id": identity, "instance": self.instance, "method": method, "params": {} if params is None else params}
        packet = json_snapshot(packet, REQUEST_LIMIT)
        writer, sent = None, False
        try:
            async with asyncio.timeout(self.timeout if timeout is None else timeout):
                with socket_directory(self.root) as descriptor:
                    socket_identity(descriptor)
                    reader, writer = await asyncio.open_unix_connection(socket_address(descriptor), limit=65536)
                    check_peer(writer)
                    sent = True
                    await write_frame(writer, packet, REQUEST_LIMIT)
                    reply = await read_frame(reader, RESPONSE_LIMIT)
                expected = {"version", "id", "ok", "instance", "revision", "result" if reply.get("ok") is True else "error"}
                if (set(reply) != expected or type(reply.get("version")) is not int or reply.get("version") != VERSION
                        or reply.get("id") != identity or type(reply.get("ok")) is not bool
                        or type(reply.get("instance")) is not str or type(reply.get("revision")) is not int
                        or not 0 <= reply["revision"] <= 9007199254740991):
                    raise IPCError("host_response_invalid", "宿主回执与当前请求不一致", request_id=identity, uncertain=sent)
                self.instance = reply["instance"]
                if not reply["ok"]:
                    error = reply.get("error")
                    if type(error) is not dict or set(error) != {"code", "message"} or any(type(v) is not str for v in error.values()):
                        raise IPCError("host_response_invalid", "宿主错误回执无效", request_id=identity, uncertain=sent)
                    raise IPCError(error["code"], error["message"], request_id=identity)
                return reply["result"]
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            raise IPCError("host_response_unknown" if sent else "host_unavailable",
                "宿主回执未确认，请刷新状态后再决定是否重试原操作" if sent else "助理宿主尚未启动或暂时不可连接",
                request_id=identity, uncertain=sent) from None
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    # 关闭已断开的通道不改变上面已收到的业务回执。
                    writer.transport.abort()

    async def connect(self):
        """只读握手不会触发模型、来源同步或业务操作。"""
        return await self.call("hello")

    async def watch(self, instance, after):
        """有界长轮询仅返回变化游标；重连换代时要求视图重新读取当前数据。"""
        return await self.call("watch", {"instance": instance, "after": after})
