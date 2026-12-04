"""提供持续会话的唯一终端输入读取者，分别关联问题答复、冻结审批和取消事件。"""

import asyncio
from collections import deque
from dataclasses import asdict
import json
import os
import sys

from p_ai.tools.executor import ToolError
from p_ai.tools.interaction import answer_question
from p_ai.common.validation import HarnessError


class InteractionBroker:
    """一个 broker 只管理一个终端运行，不能让多个审批函数争抢同一个 stdin reader。"""

    def __init__(self, source=None, destination=None):
        """输入流可由真实 PTY 测试注入；非终端保持持久等待而不猜测批准。"""
        self.source, self.destination = source or sys.stdin, destination or sys.stderr
        self.connected = False
        self.runtime = None
        self.buffer = bytearray()
        self.pending, self.answers, self.shown = {}, deque(), set()
        self.pending_sources = {}
        self.counter = 0
        self.view_id, self.view_count = "main", 0
        self.conversation = None

    def start(self, runtime):
        """绑定输入代理并展示恢复后的未答问题。"""
        self.runtime, runtime.broker = runtime, self
        self.connected = self.source.isatty()
        if self.connected:
            asyncio.get_running_loop().add_reader(self.source.fileno(), self.readable)
        self.show_questions(runtime)

    def show(self, label, payload):
        """JSON 转义阻止控制字符伪造 UI，已知凭据按会话规则脱敏。"""
        if self.runtime and self.runtime.loop and self.runtime.loop.session:
            payload = self.runtime.loop.session.journal.clean(payload)
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        print(f"\n+-- {label} --+\n{text}\n+----------------+", file=self.destination, flush=True)

    def show_questions(self, runtime):
        """同一运行中每个问题只展示一次，恢复会重新展示尚未回答的记录。"""
        for identifier, record in runtime.records.questions.items():
            if record["status"] == "pending" and identifier not in self.shown:
                self.shown.add(identifier)
                self.show("用户问题", {"question_id": identifier, "title": record["title"], "options": record["options"],
                                      "reply": f"/answer {identifier} 答复内容"})

    async def approve(self, request):
        """批准 ID 与一个冻结请求绑定，提问答复不可能满足审批 future。"""
        return await self.approve_for(self.runtime, request, "main")

    async def approve_for(self, runtime, request, agent_id):
        """主子共享一个批准序号，展示来源和冻结参数，返回值只交原请求。"""
        if not self.connected:
            return None
        self.counter += 1
        identifier = f"a{self.counter}"
        future = asyncio.get_running_loop().create_future()
        self.pending[identifier] = future
        self.pending_sources[identifier] = runtime
        details = asdict(request)
        details["arguments"] = json.loads(details.pop("arguments_json"))
        self.show("操作审批", {"approval_id": identifier, "agent_id": agent_id, "call_id": runtime.current[0], "request": details,
                               "reply": f"/approve {identifier} yes|no"})
        try:
            return await future
        finally:
            self.pending.pop(identifier, None)
            self.pending_sources.pop(identifier, None)

    def invalidate(self, runtime):
        """新任务指令使旧审批不再适用，返回未答而非批准，执行器随后检查输入版本。"""
        for identifier, future in self.pending.items():
            if self.pending_sources.get(identifier) is runtime and not future.done():
                future.set_result(None)

    def readable(self):
        """只读取并分发有界文本，不在文件描述符回调中执行工具。"""
        try:
            data = os.read(self.source.fileno(), 4096)
        except OSError:
            self.show("终端输入关闭", {"reason": "读取失败，未答审批仍保持等待"})
            self.close()
            if self.conversation is not None:
                self.conversation.eof()
            return
        if not data:
            self.close()
            if self.conversation is not None:
                self.conversation.eof()
            return
        self.buffer.extend(data)
        if len(self.buffer) > 32_768:
            self.buffer.clear()
            self.show("输入拒绝", {"reason": "输入行超过上限"})
            return
        while b"\n" in self.buffer:
            line, _, tail = self.buffer.partition(b"\n")
            self.buffer = bytearray(tail)
            try:
                self.dispatch(line.decode("utf-8").strip())
            except UnicodeError:
                self.show("输入拒绝", {"reason": "输入必须是 UTF-8"})

    def dispatch(self, line):
        """命令空间显式区分答案和审批，空行/未知 ID 不产生任何批准。"""
        if self.conversation is not None and self.conversation.dispatch(line):
            return
        parts = line.split(maxsplit=2)
        if line == "/cancel":
            self.runtime.loop.cancel()
        elif line == "/agents" or len(parts) in (2, 3) and parts[0] == "/agent":
            from p_ai.cli.agent_view import select_view, show_agents
            try:
                show_agents(self) if line == "/agents" else select_view(self, parts[1], parts[2] if len(parts) == 3 else None)
            except HarnessError as exc:
                self.show("视图拒绝", {"code": exc.code, "reason": str(exc)})
        elif len(parts) == 3 and parts[0] == "/approve":
            future = self.pending.get(parts[1])
            if future is not None and not future.done() and parts[2] in ("yes", "no"):
                future.set_result(parts[2] == "yes")
            else:
                self.show("输入拒绝", {"reason": "审批 ID 或 yes/no 无效"})
        elif len(parts) == 3 and parts[0] == "/answer":
            if self.view_id != "main":
                self.show("只读视图", {"reason": "请切回 /agent main 与主代理对话；子代理只接收主代理下发的信息"})
                return
            if len(self.answers) >= 16:
                self.show("输入拒绝", {"reason": "待处理答复达到上限"})
                return
            self.answers.append((parts[1], parts[2]))
            self.runtime.wake.set()
        elif line.startswith("/message "):
            from p_ai.cli.agent_view import root_message
            try:
                if self.view_id != "main":
                    raise ToolError("agent_read_only", "子代理视图只读，请先 /agent main")
                root_message(self, line[len("/message "):])
            except HarnessError as exc:
                self.show("输入拒绝", {"code": exc.code, "reason": str(exc)})
        elif line:
            self.show("输入格式", {"commands": ["/answer q1 内容", "/approve a1 yes|no", "/agents", "/agent main|名称", "/message 补充要求", "/cancel"]})

    def activity(self, loop, reason):
        """只有显式打开的子视图接收新增记录，不污染根模型上下文。"""
        from p_ai.cli.agent_view import activity
        activity(self, loop, reason)

    def deliver(self, runtime):
        """主运行时在安全边界把输入写入原始对话，然后才派发新的行动。"""
        while self.answers:
            identifier, answer = self.answers.popleft()
            try:
                answer_question(runtime, identifier, answer)
            except HarnessError as exc:
                self.show("答复拒绝", {"code": exc.code, "reason": str(exc)})

    def close(self):
        """EOF 和退出使等待审批保持未答，不自动批准或拒绝。"""
        if self.connected:
            asyncio.get_running_loop().remove_reader(self.source.fileno())
        self.connected = False
        for future in self.pending.values():
            if not future.done():
                future.set_result(None)
        if self.runtime is not None:
            self.runtime.wake.set()
