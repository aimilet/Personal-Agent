"""维持终端会话和异步模型回顾；复用唯一输入代理，回顾不阻塞用户继续工作。"""

import asyncio
from collections import deque

from p_ai.common.validation import HarnessError, bounded_text
from p_ai.runtime.conversation import conversation_facts
from p_ai.runtime.types import RunStatus, Task
from p_ai.sessions.journal import SessionError


class Conversation:
    """主会话接收普通输入；活动轮次收到补充，已完成轮次收到下一项任务。"""

    def __init__(self, loop, settings):
        """独立管理展示回顾和任务输入，关闭会话前收敛尚未结束的回顾请求。"""
        self.loop, self.settings = loop, settings
        self.broker = loop.tasks.broker
        self.pending = deque()
        self.wake = asyncio.Event()
        self.exiting = False
        self.compacting = False
        self.recap_task = None
        self.recap_error = None
        self.recapped = False

    def eof(self):
        """EOF 结束输入，不批准任何请求；活动操作沿已有生命周期安全收敛。"""
        self.exiting = True
        self.cancel_recap()
        self.wake.set()

    def dispatch(self, line):
        """只拦截会话指令，原有答复、审批与只读代理视图继续走同一个输入代理。"""
        if line and line != "/recap":
            self.cancel_recap()
        parts = line.split(maxsplit=2)
        if (len(parts) == 3 and parts[0] == "/answer" and (not self.loop._active or self.compacting)
                and self.loop.state.status == RunStatus.WAITING_INPUT):
            if self.broker.view_id != "main":
                self.broker.show("只读视图", {"reason": "请先 /agent main"})
            else:
                self.enqueue("identified_answer", (parts[1], parts[2]))
            return True
        if line in ("/exit", "/quit"):
            self.exiting = True
            self.loop.cancel()
            self.wake.set()
            return True
        if line == "/recap":
            self.start_recap()
            return True
        if line == "/compact":
            if self.broker.view_id != "main":
                self.broker.show("只读视图", {"reason": "请先 /agent main，再主动压缩主会话"})
            elif self.compacting or any(kind == "compact" for kind, _ in self.pending):
                self.broker.show("压缩请求", {"status": "pending", "notice": "已有压缩请求，请等待结果"})
            else:
                self.enqueue("compact", None)
                if self.loop._active:
                    self.broker.show("压缩已排队", {"notice": "当前轮暂停或结束后执行；正在进行的工具交互保持完整"})
            return True
        if line == "/resume":
            if self.loop._active and not self.compacting or self.loop.state.status == RunStatus.COMPLETED:
                self.broker.show("输入拒绝", {"reason": "只有暂停的未完成轮次需要 /resume；完成后可直接输入新任务。"})
            else:
                self.enqueue("resume", None)
            return True
        if not line or line.startswith("/") and not line.startswith("/message "):
            return False
        message = line[len("/message "):] if line.startswith("/message ") else line
        try:
            bounded_text(message, "用户输入", 32_768)
            if self.broker.view_id != "main":
                raise HarnessError("agent_read_only", "子代理视图只读，请先 /agent main")
            state = self.loop.state
            if state.status == RunStatus.COMPLETED:
                self.enqueue("next", message)
            elif state.status == RunStatus.WAITING_INPUT:
                self.enqueue("answer", message)
            elif self.loop._active and not self.compacting:
                from p_ai.cli.agent_view import root_message
                questions = [key for key, item in self.loop.tasks.records.questions.items() if item["status"] == "pending"]
                if len(questions) == 1:
                    if len(self.broker.answers) >= 16:
                        raise HarnessError("answer_limit", "待处理答复达到上限")
                    self.broker.answers.append((questions[0], message))
                    self.loop.tasks.wake.set()
                else:
                    root_message(self.broker, message)
            else:
                raise HarnessError("turn_unfinished", "本轮尚未完成，请先 /resume；待审批须使用 /approve。")
        except HarnessError as exc:
            self.broker.show("输入拒绝", {"code": exc.code, "reason": str(exc)})
        return True

    def enqueue(self, kind, message):
        """有界排队防止输入洪泛；只有真实用户提交才会启动下一轮。"""
        if len(self.pending) >= 16:
            self.broker.show("输入拒绝", {"reason": "待处理输入达到上限"})
            return
        self.pending.append((kind, message))
        self.wake.set()

    def start_recap(self):
        """一份回顾使用一个独立异步请求，重复命令不产生并发推理。"""
        self.recapped = True
        self.wake.set()
        if self.broker.view_id != "main":
            self.broker.show("只读视图", {"reason": "请先 /agent main，再生成主会话回顾"})
            return
        if self.recap_task is not None and not self.recap_task.done():
            self.broker.show("回顾生成中", {"notice": "已有回顾请求，继续输入即可工作"})
            return
        self.broker.show("回顾生成中", {"notice": "正在回顾近期工作，继续输入即可工作"})
        self.recap_task = asyncio.create_task(self.generate_recap())

    def cancel_recap(self):
        """用户继续操作或退出时取消尚未完成的展示请求，避免旧回顾阻塞或覆盖新工作。"""
        if self.recap_task is not None and not self.recap_task.done():
            self.recap_task.cancel()

    async def generate_recap(self):
        """正文经过原 Broker 脱敏和终端转义；模型失败只影响回顾，存储失败仍停止宿主。"""
        try:
            outcome = await self.loop.recap(self.settings.recap_turns)
            self.broker.show("会话回顾（不压缩模型上下文）", {"recap": outcome["recap"]})
        except asyncio.CancelledError:
            return
        except HarnessError as exc:
            if self.loop._storage_failed or exc.code == "event_sink_error":
                self.recap_error = exc
                self.loop.cancel()
                self.wake.set()
            else:
                self.broker.show("回顾未完成", {"code": exc.code, "reason": str(exc)})
        except Exception:
            self.recap_error = HarnessError("recap_display_error", "会话回顾展示失败")
            self.loop.cancel()
            self.wake.set()

    async def close_recap(self):
        """开始下一项操作或释放模型连接之前，等待回顾请求响应取消并退出。"""
        self.cancel_recap()
        if self.recap_task is not None:
            outcome, = await asyncio.gather(self.recap_task, return_exceptions=True)
            self.recap_task = None
            if isinstance(outcome, Exception):
                raise outcome

    async def compact(self):
        """手动压缩是独立维护操作；失败显示自身原因，不把上一轮交付改成失败。"""
        self.compacting = True
        try:
            outcome = await self.loop.compact()
            self.broker.show("上下文压缩", outcome)
        except SessionError:
            raise
        except HarnessError as exc:
            if self.loop._storage_failed or exc.code == "event_sink_error":
                raise
            self.broker.show("压缩未完成", {"code": exc.code, "reason": str(exc), "notice": "原任务状态和上下文记录保留"})
        finally:
            self.compacting = False

    def show_result(self):
        """每轮交付立即可见，后续仍持有模型连接、扩展和会话文件锁。"""
        state = self.loop.state
        self.broker.show(f"第 {self.loop.conversation.number} 轮", {
            "status": state.status.value, "answer": state.final_answer,
            "question": state.pending_question, "stop_reason": state.stop_reason,
            "model_calls": state.model_calls, "compactions": state.context_compactions,
            "session_totals": conversation_facts(self.loop, 1)["totals"]})
        print("> 输入后继续；/recap 回顾，/compact 压缩，/exit 保存并退出。", file=self.broker.destination, flush=True)

    async def wait_input(self):
        """每次待输入周期最多自动生成一次回顾，模型完成后不再次触发计时。"""
        self.broker.start(self.loop.tasks)
        if not self.broker.connected:
            return None
        self.recapped = self.recap_task is not None
        while not self.pending and not self.exiting and self.recap_error is None:
            self.wake.clear()
            timeout = self.settings.recap_idle_seconds if self.settings.auto_recap and not self.recapped else None
            try:
                await asyncio.wait_for(self.wake.wait(), timeout)
            except TimeoutError:
                self.start_recap()
        if self.recap_error is not None:
            raise self.recap_error
        return self.pending.popleft() if self.pending and not self.exiting else None

    async def serve(self, first):
        """一个会话可有多个完成轮次，异常和审批继续使用原执行规则。"""
        self.broker.conversation = self
        self.broker.show("持续会话", {"session": str(self.loop.session.journal.path),
            "input": "直接输入即可对话；运行中补充当前要求，完成后开始下一轮。",
            "commands": ["/recap", "/compact", "/resume", "/agents", "/agent main|名称", "/answer ID 内容", "/approve ID yes|no", "/cancel", "/exit"]})
        operation = first
        show_task = True
        try:
            while True:
                try:
                    await operation()
                    if self.recap_error is not None:
                        raise self.recap_error
                except SessionError:
                    raise
                except HarnessError as exc:
                    if self.loop._storage_failed or exc.code == "event_sink_error" or self.loop.state is None:
                        raise
                    self.broker.show("本轮暂停", {"code": exc.code, "reason": str(exc)})
                except (ValueError, RuntimeError) as exc:
                    self.broker.show("输入拒绝", {"reason": "当前状态不接受此答复或恢复请求，请核对问题 ID 和轮次状态。"})
                    if self.loop.state is None:
                        raise HarnessError("conversation_start_failed", "会话无法开始") from exc
                if show_task:
                    self.show_result()
                incoming = await self.wait_input() if not self.exiting else None
                if incoming is None:
                    break
                await self.close_recap()
                kind, message = incoming
                show_task = kind != "compact"
                if kind == "next":
                    operation = lambda: self.loop.next_turn(Task(message))
                elif kind == "answer":
                    operation = lambda: self.loop.resume(message)
                elif kind == "identified_answer":
                    operation = lambda: self.loop.resume(message[1], question_id=message[0])
                elif kind == "compact":
                    operation = self.compact
                else:
                    operation = self.loop.resume
            return self.loop.state
        finally:
            try:
                await self.close_recap()
            finally:
                self.broker.conversation = None
                self.broker.close()


async def run_conversation(loop, first, args, settings):
    """交互终端默认保持会话；管道与 --once 保持一次运行的脚本语义。"""
    broker = loop.tasks.broker if loop.tasks else None
    if getattr(args, "once", False) or broker is None or not broker.source.isatty():
        return await first()
    args.state_displayed = True
    return await Conversation(loop, settings).serve(first)
