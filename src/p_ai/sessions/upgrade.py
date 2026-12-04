"""版本 3 JSONL 的显式离线格式转换与历史只读解码；保留源文件、原调用和 unknown，不执行任何工具。

普通恢复只接受版本 4；应用迁移可在本模块复制格式后进一步验证自己的交付及参考契约。
"""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re

from p_ai.app.storage import directory, publish_json
from p_ai.sessions.codec import StateCodec
from p_ai.sessions.journal import SessionError, SessionJournal

V3_RUN_FIELDS = {"task", "id", "status", "phase", "criteria", "plan", "retired_steps", "observations", "messages",
    "user_answers", "model_calls", "active_seconds", "feedback", "pending_question", "final_answer", "stop_code",
    "stop_reason", "plan_revision", "context_compactions", "tool_tasks"}
V3_TASK_FIELDS = {"jobs", "calls", "questions", "patches", "observations", "call_count", "input_version"}


def file_digest(journal) -> str:
    """对已锁定文件求完整摘要；不一次加载整个日志，也不截去未提交尾部。"""
    value, offset = hashlib.sha256(), 0
    while chunk := os.pread(journal.fd, 1_048_576, offset):
        value.update(chunk)
        offset += len(chunk)
    return value.hexdigest()


class MemoryBlocks:
    """只读历史解码所需的临时块视图；不会改写旧文件或把它变为可执行会话。"""

    def __init__(self, source):
        """旧块只读，新字段转换在内存中按摘要去重。"""
        self.source, self.blocks = source, {}

    def get(self, key):
        """返回独立 JSON，调用者不能修改源日志的块。"""
        return json.loads(SessionJournal._encode(self.blocks[key])) if key in self.blocks else self.source.get(key)

    def put(self, value):
        """使用与会话一致的规范哈希，但不写文件。"""
        key = hashlib.sha256(SessionJournal._encode(value)).hexdigest()
        self.blocks[key] = value
        return key


class V3Converter:
    """只识别固定旧版数据结构；模型载荷由 map 标签包裹，不能被当成宿主对象转换。"""

    def __init__(self, source, target, *, rewrite_forks=True):
        """转换缓存按引用和输入版本区分，避免共享旧块被错误绑定到另一个轮次。"""
        self.source, self.target, self.rewrite_forks = source, target, rewrite_forks
        self.cache, self.nodes = {}, 0

    def reference(self, key, input_version=0):
        """检查点自行提供当时的输入版本；分叉引用也转换为相应的版本 4 检查点。"""
        raw = self.source.get(key)
        if type(raw) is dict and raw.get("type") == "SessionSnapshot":
            try:
                tasks = self.source.get(raw["fields"]["tasks"]["ref"])
                input_version = tasks["fields"]["input_version"]
            except (KeyError, TypeError) as exc:
                raise SessionError("session_corrupt", "旧检查点缺少完整工具输入版本") from exc
        cache_key = key, input_version
        if cache_key not in self.cache:
            self.cache[cache_key] = self.target.put(self.convert(raw, input_version))
        return self.cache[cache_key]

    def convert(self, value, input_version=0, depth=0):
        """递归转换显式 codec 标签；旧字段集合不符时拒绝，不猜测遗失字段。"""
        self.nodes += 1
        if depth > 64 or self.nodes > 2_000_000:
            raise SessionError("session_corrupt", "旧会话转换超过结构上限")
        if type(value) is not dict:
            return value
        if set(value) == {"ref"}:
            return {"ref": self.reference(value["ref"], input_version)}
        if set(value) == {"type", "fields"}:
            kind, values = value["type"], value["fields"]
            if type(kind) is not str or type(values) is not dict:
                raise SessionError("session_corrupt", "旧会话类型或字段标签无效")
            if kind == "RunState" and set(values) != V3_RUN_FIELDS:
                raise SessionError("session_corrupt", "版本 3 运行状态字段不完整")
            if kind == "TaskRecords" and set(values) != V3_TASK_FIELDS:
                raise SessionError("session_corrupt", "版本 3 工具记录字段不完整")
            result = {key: self.convert(item, input_version, depth + 1) for key, item in values.items()}
            if kind == "RunState":
                if type(input_version) is not int or not 0 <= input_version <= 16:
                    raise SessionError("session_corrupt", "旧输入版本超出原协议范围")
                result.update(input_version=input_version, reference_context=None, pending_reference=None)
            elif kind == "TaskRecords":
                result.pop("input_version")
            elif kind == "AgentLink":
                if set(values) != {"id", "applied_updates", "tree"}:
                    raise SessionError("session_corrupt", "旧代理身份字段无效")
                result["inherited_reference_revision"] = 0
            elif kind == "AgentRecords" and self.rewrite_forks:
                # 只有宿主代理目录中的字段才是分叉指针；工具输出中的同名 JSON 一律保留。
                children = result.get("children")
                if type(children) is not dict or set(children) != {"map"} or type(children["map"]) is not dict:
                    raise SessionError("session_corrupt", "旧代理目录结构无效")
                for record in children["map"].values():
                    if type(record) is not dict or set(record) != {"map"} or "fork_checkpoint" not in record["map"]:
                        raise SessionError("session_corrupt", "旧代理记录缺少分叉检查点")
                    record["map"]["fork_checkpoint"] = self.reference(record["map"]["fork_checkpoint"])
            return {"type": kind, "fields": result}
        if set(value) == {"map"}:
            if type(value["map"]) is not dict:
                raise SessionError("session_corrupt", "旧会话字典标签无效")
            result = {key: self.convert(item, input_version, depth + 1) for key, item in value["map"].items()}
            return {"map": result}
        for tag in ("list", "tuple", "set"):
            if set(value) == {tag}:
                if type(value[tag]) is not list:
                    raise SessionError("session_corrupt", "旧会话序列标签无效")
                return {tag: [self.convert(item, input_version, depth + 1) for item in value[tag]]}
        return value


def read_v3_snapshot(source):
    """仅供显式迁移和历史展示读取；执行性恢复仍必须通过版本 4 的宿主契约检查。"""
    from p_ai.sessions.state import CLASSES, SessionSnapshot
    if source.header is None or source.header["version"] != 3 or source.latest is None:
        raise SessionError("session_version", "需要具有完整检查点的版本 3 会话")
    blocks = MemoryBlocks(source)
    converter = V3Converter(source, blocks, rewrite_forks=False)
    snapshot = StateCodec(blocks, CLASSES).decode({"ref": converter.reference(source.latest["state"])})
    if not isinstance(snapshot, SessionSnapshot):
        raise SessionError("session_corrupt", "旧检查点没有完整运行状态")
    return snapshot


def copy_log(source, target, *, contract=None, metadata=None):
    """保留原始块与事件，再转换每个检查点；调用者在目标完整校验之后才允许更新执行绑定。"""
    if source.header is None or source.latest is None or target.header is not None:
        raise SessionError("session_incomplete", "迁移需要完整源日志和全新目标")
    converter = V3Converter(source, target) if source.header["version"] == 3 else None
    target.append("header", {"version": 4, "contract": contract or source.header["contract"],
                             "metadata": metadata or source.header["metadata"]})
    with os.fdopen(os.dup(source.fd), "rb") as stream:
        stream.seek(0)
        for line in stream:
            if not line.endswith(b"\n"):
                break
            record = json.loads(line)
            kind, data = record["kind"], record["data"]
            if kind == "header":
                continue
            if converter is not None and kind == "checkpoint":
                data = {key: converter.reference(value) if key in ("state", "conversation", "manual_compaction") else value
                        for key, value in data.items()}
            elif converter is not None and kind == "extensions":
                data = {**data, "snapshot": converter.reference(data["snapshot"])}
            target.append(kind, data)
    return converter


def upgrade_session(source_path: Path, target_path: Path) -> dict:
    """离线复制主会话与已有子文件，输出迁移清单；源目录保留，失败目标不自动成为执行入口。"""
    from p_ai.sessions.state import SessionStore
    source_path, target_path = source_path.absolute(), target_path.absolute()
    if source_path == target_path or os.path.lexists(target_path) or os.path.lexists(target_path.with_suffix(".agents")):
        raise SessionError("migration_target_exists", "迁移目标必须是全新文件及代理目录，不能覆盖源会话")
    with ExitStack() as stack:
        stack.enter_context(directory(source_path.parent))
        stack.enter_context(directory(target_path.parent, create=True))
        source = stack.enter_context(SessionJournal(source_path, create=False, readonly=True))
        if source.header is None or source.header["version"] != 3:
            raise SessionError("session_version", "此离线入口只转换版本 3；版本 4 无需升级")
        original = read_v3_snapshot(source)
        source_hash = file_digest(source)
        target = stack.enter_context(SessionJournal(target_path, create=True))
        converter = copy_log(source, target)
        converted = SessionStore(target).read_snapshot()
        mappings = []
        tree = original.agent.tree
        records = tree.children if tree else {}
        for identifier, record in records.items():
            if re.fullmatch(r"a_[0-9a-f]{32}", identifier) is None or record.get("parent_id") != original.state.id:
                raise SessionError("agent_session_corrupt", "旧代理身份或父会话不匹配")
            old_file = source_path.with_suffix(".agents") / (identifier + ".jsonl")
            if not old_file.exists() and record["status"] == "prepared":
                continue
            child = stack.enter_context(SessionJournal(old_file, create=False, readonly=True))
            metadata = json.loads(json.dumps(child.header["metadata"]))
            expected = {"id": identifier, "parent_session": str(source_path), "parent_id": record["parent_id"],
                        "fork_checkpoint": record["fork_checkpoint"]}
            if metadata.get("agent") != expected:
                raise SessionError("agent_session_corrupt", "旧子文件并不属于这项分派")
            metadata["agent"]["parent_session"] = str(target_path)
            metadata["agent"]["fork_checkpoint"] = converter.reference(record["fork_checkpoint"])
            parent = target_path.with_suffix(".agents")
            with directory(parent, create=True, private=True):
                pass
            new_file = parent / old_file.name
            output = stack.enter_context(SessionJournal(new_file, create=True))
            copy_log(child, output, metadata=metadata)
            SessionStore(output).read_snapshot()
            mappings.append({"source": str(old_file), "target": str(new_file), "source_sha256": file_digest(child),
                             "target_sha256": file_digest(output)})
        if (original.state.model_calls != converted.state.model_calls or original.state.active_seconds != converted.state.active_seconds
                or original.state.usage != converted.state.usage or original.limits != converted.limits
                or file_digest(source) != source_hash):
            raise SessionError("migration_invariant", "迁移前后的预算、用量或源文件发生变化")
        report = {"source": str(source_path), "target": str(target_path), "source_sha256": source_hash,
                  "target_sha256": file_digest(target), "children": mappings, "model_calls": converted.state.model_calls,
                  "version": 4}
        manifest = target_path.with_suffix(".migration.json")
        if not publish_json(manifest, report):
            raise SessionError("migration_target_exists", "迁移清单文件已经存在，未覆盖")
        return {**report, "manifest": str(manifest)}
