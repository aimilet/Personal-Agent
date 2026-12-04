"""保存任务内的有界输出与文件加载登记；工具按引用补读，上下文压缩只改变可见性。"""

from collections import OrderedDict, deque
from dataclasses import dataclass
import json
from typing import Any
from uuid import uuid4

from p_ai.common.validation import HarnessError, json_snapshot


def output_preview(text: str, limit: int = 1200, *, reader: str = "read_output") -> tuple[str, bool]:
    """预览同时保留开头与结尾，按 JSON 转义后大小限制进入模型的内容。"""
    size = min(limit, len(text))
    while True:
        truncated = len(text) > size
        value = (text[:size // 2] + f"\n[预览省略，可用 {reader} 补读]\n" + text[-size // 2:]
                 if truncated else text)
        if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) <= 6000:
            return value, truncated
        size = max(1, size // 2)


class ResourceError(HarnessError):
    """引用不存在或任务存储额度不足，错误可安全返回模型。"""


class OutputBuffer:
    """流式保存前后两段；额度内保留全部字节，超额时明确记录中间缺口。"""

    def __init__(self, limit: int) -> None:
        """上限由宿主分配，尾部使用队列避免长输出造成反复大块复制。"""
        if type(limit) is not int or limit < 1024:
            raise ValueError("输出缓冲至少需要 1024 字节")
        self.limit, self.total = limit, 0
        self._head = bytearray()
        self._tail: deque[bytes] = deque()
        self._tail_bytes = 0

    def append(self, chunk: bytes) -> None:
        """持续接收管道数据，仅保留给定额度，模型可从元数据得知是否有不可补读缺口。"""
        self.total += len(chunk)
        head_space = max(0, self.limit // 2 - len(self._head))
        self._head.extend(chunk[:head_space])
        remainder = chunk[head_space:]
        if remainder:
            self._tail.append(remainder)
            self._tail_bytes += len(remainder)
        tail_limit = self.limit - self.limit // 2
        while self._tail_bytes > tail_limit:
            first = self._tail.popleft()
            removed = min(len(first), self._tail_bytes - tail_limit)
            self._tail_bytes -= removed
            if removed < len(first):
                self._tail.appendleft(first[removed:])

    @property
    def retained_bytes(self) -> int:
        """计算实际占用额度，不把总输出量误当成仍可读取的字节数。"""
        return len(self._head) + self._tail_bytes

    @property
    def omitted_bytes(self) -> int:
        """只有超过存储硬上限时才有永久省略，正常预览截短不影响补读。"""
        return self.total - self.retained_bytes

    def value(self) -> bytes:
        """额度内返回原始字节；超额保留两端并插入明确的缺口说明。"""
        tail = b"".join(self._tail)
        if self.omitted_bytes:
            marker = f"\n[输出超过保留上限，中间省略 {self.omitted_bytes} 字节]\n".encode("utf-8")
            return bytes(self._head) + marker + tail
        return bytes(self._head) + tail


@dataclass(frozen=True)
class SavedOutput:
    """一个命令的两路输出与退出事实，引用只在所属工具执行器的当前任务内有效。"""

    id: str
    stdout: bytes
    stderr: bytes
    stdout_total: int
    stderr_total: int
    stdout_omitted: int
    stderr_omitted: int
    exit_code: int
    timed_out: bool

    def metadata(self) -> dict[str, Any]:
        """公开容量与完成状态，完整正文通过独立补读工具取得。"""
        return {"output_id": self.id, "exit_code": self.exit_code, "timed_out": self.timed_out,
                "stdout_total_bytes": self.stdout_total, "stderr_total_bytes": self.stderr_total,
                "stdout_omitted_bytes": self.stdout_omitted, "stderr_omitted_bytes": self.stderr_omitted,
                "retention_truncated": bool(self.stdout_omitted or self.stderr_omitted)}


class TaskResources:
    """任务运行时的资源视图；sessions 模块在阶段边界把保留内容写入私有会话。"""

    def __init__(self, *, max_output_bytes: int = 16_777_216, per_stream_bytes: int = 1_048_576,
                 max_file_records: int = 256) -> None:
        """宿主配置总体额度和单路输出额度，任何工具参数都不能扩大它们。"""
        if (type(max_output_bytes) is not int or not 4096 <= max_output_bytes <= 67_108_864
                or type(per_stream_bytes) is not int or not 1024 <= per_stream_bytes <= 8_388_608
                or type(max_file_records) is not int or not 1 <= max_file_records <= 2048):
            raise ValueError("任务资源额度无效")
        self.max_output_bytes, self.per_stream_bytes = max_output_bytes, per_stream_bytes
        self.max_file_records = max_file_records
        self._owner: object | None = None
        self.pool = None
        self.reset()

    def acquire(self, owner: object) -> None:
        """一个资源实例只服务一个活动或等待中的 Loop，防止跨任务重置与读取混用。"""
        if self._owner is not None and self._owner is not owner:
            raise RuntimeError("工具执行器不能被多个未结束任务共享，请为另一个任务创建独立工具实例")
        self._owner = owner

    def release(self, owner: object) -> None:
        """运行结束后解除归属，保留结果供宿主检查；等待输入时仍保留原归属。"""
        if self._owner is owner:
            self._owner = None

    def reset(self) -> None:
        """新任务清空旧引用；resume 不调用此方法，不能跨任务读取先前输出。"""
        self.generation = object()
        self.extensions: dict[str, Any] = {}
        self.outputs: dict[str, SavedOutput] = {}
        self.observations: dict[str, str] = {}
        self.files: OrderedDict[tuple[str, str, int, int], dict[str, Any]] = OrderedDict()
        self._leases: dict[object, int] = {}
        self._used = 0
        self.epoch = 0
        self.evicted_file_records = 0

    def reserve_output(self) -> tuple[object, int]:
        """执行命令前预留两路输出额度，容量耗尽时在副作用发生前拒绝执行。"""
        remaining = self.max_output_bytes - self._used - sum(self._leases.values())
        if self.pool is not None:
            remaining = min(remaining, self.pool.remaining())
        # 每条记录留少量空间表示中间缺口，不能因标记文本使额度悄悄超限。
        limit = min(self.per_stream_bytes, (remaining - 1024) // 2)
        if limit < 1024:
            raise ResourceError("output_store_full", "任务输出存储额度已满，本次工具未执行")
        lease = object()
        self._leases[lease] = limit * 2 + 1024
        return lease, limit

    def release_output(self, lease: object) -> None:
        """取消、启动失败或保存成功后释放尚未占用的预留额度。"""
        self._leases.pop(lease, None)

    def save_output(self, lease: object, *, stdout: bytes, stderr: bytes,
                    stdout_total: int, stderr_total: int, stdout_omitted: int, stderr_omitted: int,
                    exit_code: int, timed_out: bool) -> SavedOutput:
        """原子保存已退出命令的结果，不在保存失败后重新执行命令。"""
        reserved = self._leases.pop(lease, None)
        # 空输出也占用记录额度，防止大量无输出命令绕过存储上限。
        size = len(stdout) + len(stderr) + 512
        if reserved is None or size > reserved:
            raise HarnessError("invalid_output_reservation", "输出记录与宿主预留额度不一致")
        record = SavedOutput("o_" + uuid4().hex, stdout, stderr, stdout_total, stderr_total,
                             stdout_omitted, stderr_omitted, exit_code, timed_out)
        self.outputs[record.id] = record
        self._used += size
        return record

    def output(self, output_id: str) -> SavedOutput:
        """只能读取当前任务已经签发的引用，拒绝路径、猜测 ID 和其他任务的输出。"""
        if type(output_id) is not str or output_id not in self.outputs:
            raise ResourceError("output_not_found", "当前任务没有这个输出引用")
        return self.outputs[output_id]

    def document_capacity(self) -> int:
        """协议正文与命令共享总体额度，正文另限 4 MiB，避免把整个会话挤满。"""
        documents = self.extensions.get("documents", {})
        used = sum(len(item["text"].encode("utf-8")) + 512 for item in documents.values())
        return max(0, min(4_194_304, self.max_output_bytes) - used)

    def reserve_document(self) -> tuple[object, int]:
        """业务 RPC 前预留正文及扩展 JSON 空间，容量不足不能在远端写完后才发现。"""
        capacity = self.document_capacity()
        if capacity < 2048:
            raise ResourceError("document_store_full", "协议正文额度不足，本次 MCP 业务请求未发送")
        lease, capture = self.reserve_output()
        limit = min(capture, capacity - 1024)
        identifier = "d_" + "0" * 32
        # 预留 UTF-8 边界替换和截断标记；NUL 的 JSON 编码覆盖最坏的六倍转义。
        placeholder = {"document_id": identifier, "text": "\0" * (limit + 256),
                       "total_bytes": 67_108_864, "retained_bytes": limit + 256, "truncated": True}
        candidate = {**self.extensions, "documents": {**self.extensions.get("documents", {}), identifier: placeholder}}
        try:
            json_snapshot(candidate, 25_165_824)
        except HarnessError as exc:
            self.release_output(lease)
            raise ResourceError("document_store_full", "扩展快照额度不足，本次 MCP 业务请求未发送") from exc
        return lease, limit

    def save_document(self, lease: object, text: str, *, total_bytes: int, truncated: bool) -> dict[str, Any]:
        """保存非进程结果，不为 MCP 结果编造进程退出码。"""
        size = len(text.encode("utf-8")) + 512
        reserved = self._leases.pop(lease, None)
        if reserved is None or size > reserved or size > self.document_capacity():
            raise ResourceError("document_store_full", "协议正文超出已预留的任务额度")
        identifier = "d_" + uuid4().hex
        record = {"document_id": identifier, "text": text, "total_bytes": total_bytes,
                  "retained_bytes": size - 512, "truncated": truncated}
        self.extensions.setdefault("documents", {})[identifier] = record
        self._used += size
        return {key: value for key, value in record.items() if key != "text"}

    def document(self, identifier: str) -> dict[str, Any]:
        """只读取当前任务已经保存的协议正文，补读不会重新请求 MCP 服务。"""
        documents = self.extensions.get("documents", {})
        if type(identifier) is not str or identifier not in documents:
            raise ResourceError("document_not_found", "当前会话没有这个协议正文引用")
        return dict(documents[identifier])

    def record_observation(self, observation: dict[str, Any]) -> None:
        """只有 Loop 写入已完成的真实观测，压缩不会删除这份事实记录。"""
        snapshot = json_snapshot(observation)
        self.observations[snapshot["call_id"]] = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))

    def observation(self, call_id: str) -> str:
        """补读压缩前的证据；读取记录不会重新执行原始工具。"""
        if call_id not in self.observations:
            raise ResourceError("observation_not_found", "当前任务没有这个观测引用")
        return self.observations[call_id]

    def register_file(self, path: str, revision: str, page: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        """按实际读取版本和范围去重，仅省略当前上下文仍可见的同一片段。"""
        end = int(page["offset"]) + len(str(page["text"]))
        key = (path, revision, int(page["offset"]), end)
        previous = self.files.get(key)
        duplicate = previous is not None and previous["epoch"] == self.epoch and not force
        previous_revision = next((item["revision"] for item in reversed(self.files.values())
                                  if item["path"] == path and item["revision"] != revision), None)
        record = {"reference_id": previous["reference_id"] if duplicate else "r_" + uuid4().hex,
                  "path": path, "revision": revision, "offset": page["offset"], "end_offset": end,
                  "epoch": self.epoch}
        self.files[key] = record
        self.files.move_to_end(key)
        while len(self.files) > self.max_file_records:
            self.files.popitem(last=False)
            self.evicted_file_records += 1
        result = {"path": path, "revision": revision, "reference_id": record["reference_id"],
                  "already_loaded": duplicate, **{k: v for k, v in page.items() if k != "text" or not duplicate}}
        if previous_revision is not None:
            result["previous_revision"] = previous_revision
        return result

    def invalidate_file(self, path: str) -> None:
        """编辑后让同路径片段重新加载；旧历史仍保留原始版本供追溯。"""
        for record in self.files.values():
            if record["path"] == path:
                record["epoch"] = -1

    def after_compaction(self, retained_references: frozenset[str] = frozenset()) -> None:
        """只保留能确认原文仍在固定前缀或近期窗口的登记，摘要引用不能冒充原文。"""
        previous = self.epoch
        self.epoch += 1
        for record in self.files.values():
            if record["epoch"] == previous and record["reference_id"] in retained_references:
                record["epoch"] = self.epoch

    def loaded_files(self) -> list[dict[str, Any]]:
        """返回登记元数据快照；版本表示上次实际读取结果，不能当作当前文件仍未变化的证明。"""
        return [{**{key: value for key, value in item.items() if key != "epoch"},
                 "visible_in_context": item["epoch"] == self.epoch} for item in self.files.values()]
