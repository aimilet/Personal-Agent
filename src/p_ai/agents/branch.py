"""从父检查点创建独立的有效上下文和资源视图；不复制续跑位置、进程或一次性授权。"""

from collections import OrderedDict
from copy import deepcopy

from p_ai.runtime.types import Task
from p_ai.sessions.journal import SessionError
from p_ai.extensions.state import restore_extensions


def initialize_branch(supervisor, child, record):
    """以已经落盘的分叉位置初始化子任务，剔除尚未闭合的分派调用。"""
    root_store = supervisor.root.session
    root_store.codec.nodes = 0
    snapshot = root_store.codec.decode({"ref": record["fork_checkpoint"]})
    from p_ai.sessions.state import SessionSnapshot
    if not isinstance(snapshot, SessionSnapshot) or snapshot.state.id != record["parent_id"]:
        raise SessionError("agent_fork_invalid", "分叉引用没有匹配的父会话快照")
    saved, source = snapshot.resources, snapshot.context
    child.initialize(Task(record["prompt"], snapshot.state.task.constraints, tuple(record["acceptance_criteria"])), persist=False,
                     reference_context=snapshot.state.pending_reference or snapshot.state.reference_context)
    child.agent_link.inherited_reference_revision = child.reference_context.revision if child.reference_context else 0
    context, resources = child.context, child.tools.resources
    context.prefix = source.prefix
    context.history = deepcopy([turn for turn in source.history if turn.closed])
    context.archive = deepcopy(source.archive)
    context.checkpoints = deepcopy(source.checkpoints)
    context._next_turn = source.next_turn
    # 保留整段公共前缀，分派追加到历史末尾；当前子任务还会常驻宿主 control，压缩不会丢失。
    context.record_task_event({"type": "delegated_task", "agent_id": record["id"],
        "task": {"prompt": record["prompt"], "constraints": list(snapshot.state.task.constraints),
                 "acceptance_criteria": record["acceptance_criteria"]},
        "instruction": "你负责此子任务，继承的主对话作为背景。创建自己的计划，不执行旧调用；保留用户约束。"
                       "不能创建或控制其他代理，问题交主代理。交付说明修改或产物、验证证据和遗留问题。"})
    resources.outputs = {item.id: item for item in saved.outputs}
    resources.observations = deepcopy(saved.observations)
    resources.files = OrderedDict(((item["path"], item["revision"], item["offset"], item["end_offset"]), deepcopy(item))
                                  for item in saved.files)
    resources.extensions, document_bytes = restore_extensions(
        root_store.journal.get(record["extensions_ref"]), resources.max_output_bytes)
    resources.epoch, resources.evicted_file_records = saved.epoch, saved.evicted_file_records
    resources._used = sum(len(item.stdout) + len(item.stderr) + 512 for item in saved.outputs)
    resources._used += document_bytes
    if child.session.journal.header is None:
        child.session.start(child)
    else:
        child.session.save(child, "agent.initialized")


def validate_branch_file(child, record, root_path):
    """子文件的来源和实际运行任务必须匹配主目录，不能替换成任意其他会话。"""
    expected = {"id": record["id"], "parent_session": str(root_path), "parent_id": record["parent_id"],
                "fork_checkpoint": record["fork_checkpoint"]}
    if child.session.metadata.get("agent") != expected:
        raise SessionError("agent_session_mismatch", "子会话的父级或分叉位置不匹配")
    if child.state.task.prompt != record["prompt"] or list(child.state.task.acceptance_criteria) != record["acceptance_criteria"]:
        raise SessionError("agent_session_mismatch", "子会话任务与分派记录不匹配")
