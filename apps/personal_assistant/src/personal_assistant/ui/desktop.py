"""个人助理原生窗口；Tk 只在主线程运行，宿主和网络等待留在独立进程与通信线程。"""

import asyncio
import logging
import queue

from p_ai.common.validation import HarnessError

try:
    import tkinter as tk
    from tkinter import font, messagebox, ttk
except ImportError:
    raise HarnessError("desktop_tk_missing", "当前 Python 缺少 Tk，请先安装与该解释器匹配的 Tk 支持") from None

from personal_assistant.host_lifecycle import ensure_service
from personal_assistant.ui.bridge import Bridge
from personal_assistant.ui.pages import ConnectionsPage, InboxPage, MemoryPage
from personal_assistant.ui.widgets import STATES, set_text, text_view
from personal_assistant.ui.work import WorkPage
from personal_assistant.ui.settings import SettingsPage

LOGGER = logging.getLogger(__name__)


class ChatPage(ttk.Frame):
    """持续对话与已有话题切换；只读历史不会触发新工作，也不清空正在编辑的草稿。"""

    def __init__(self, parent, owner):
        """话题选择使用稳定 ID，名称只用于展示。"""
        super().__init__(parent, padding=12)
        self.owner, self.epoch, self.conversations = owner, 0, []
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        toolbar = ttk.Frame(self)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(toolbar, text="对话", style="Heading.TLabel").pack(side="left", padx=(0, 16))
        self.topics = ttk.Combobox(toolbar, state="readonly", width=42)
        self.topics.pack(side="left", fill="x", expand=True)
        self.topics.bind("<<ComboboxSelected>>", self.change_topic)
        frame, self.history = text_view(self, height=18)
        frame.grid(row=1, column=0, sticky="nsew")
        set_text(self.history, "可以直接聊天、查看建议，或明确委托助理完成一件事。")

    def refresh(self):
        """列表和历史分别查询；当前话题变更时迟到的旧历史被丢弃。"""
        self.epoch += 1
        epoch, selected = self.epoch, self.owner.conversation_id

        def topics(values):
            """刷新名称不改变用户选择的会话身份。"""
            if epoch != self.epoch: return
            self.conversations = values
            self.topics.configure(values=[item["title"] for item in values])
            for index, item in enumerate(values):
                if item["id"] == self.owner.conversation_id:
                    self.topics.current(index)
                    self.owner.recipient.configure(text="发送到：" + item["title"])
                    break

        def conversation(value):
            """原始消息、助手答复与工作成果清楚区分，不把来源撤回显示成新成功。"""
            if epoch != self.epoch or selected != self.owner.conversation_id: return
            parts = []
            if value["omitted"]: parts.append("部分较早消息未在当前视图展开。\n")
            for item in value["messages"]:
                if "work_result" in item:
                    parts.append("工作成果\n" + (item["work_result"] or "成果已撤回。"))
                else:
                    parts.append("你\n" + item["text"])
                    if item["reply"]: parts.append("助理\n" + item["reply"])
                    elif item["state"] not in ("applied", "excluded"):
                        parts.append("助理 · " + STATES.get(item["state"], item["state"]))
            set_text(self.history, "\n\n".join(parts) or "从一条消息开始。只有明确委托之后，助理才会建立后台工作。", follow=True)

        self.owner.query("conversations", {}, topics)
        self.owner.query("conversation", {"conversation_id": selected}, conversation)

    def change_topic(self, event=None):
        """不同话题保留各自未发送的草稿。"""
        index = self.topics.current()
        if 0 <= index < len(self.conversations):
            self.owner.open_conversation(self.conversations[index]["id"])


class Window:
    """原生窗口控制器；通信结果按队列回到 Tk，关闭窗口和退出宿主是两项明确操作。"""

    def __init__(self, root, data_dir, info, *, no_model=False):
        """只持有客户端状态及视图，数据库、模型及邮箱授权码均留在宿主。"""
        self.root, self.data_dir, self.info = root, data_dir, info
        self.closed, self.connected, self.refresh_timer = False, True, None
        self.conversation_id, self.drafts, self.callback_errors = "main", {}, []
        self.current_page, self.sending, self.exiting = "chat", False, False
        self.bridge = Bridge(data_dir, no_model=no_model, instance=info["instance"])
        root.title("个人助理")
        root.geometry("1120x780")
        root.minsize(920, 650)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self.callback_error
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)
        self.heading_font = font.nametofont("TkDefaultFont", root=root).copy()
        self.heading_font.configure(size=13, weight="bold")
        ttk.Style(root).configure("Heading.TLabel", font=self.heading_font)
        header = ttk.Frame(root, padding=(16, 12))
        header.grid(row=0, column=0, sticky="ew")
        ttk.Label(header, text="个人助理", style="Heading.TLabel").pack(side="left")
        self.connection = ttk.Label(header, text="", padding=(18, 0))
        self.connection.pack(side="left", fill="x", expand=True)
        ttk.Button(header, text="刷新", command=self.refresh).pack(side="left", padx=4)
        ttk.Button(header, text="启动／连接", command=self.reconnect).pack(side="left", padx=4)
        ttk.Button(header, text="退出助理", command=self.shutdown).pack(side="left", padx=(4, 0))
        body = ttk.Frame(root)
        body.grid(row=1, column=0, sticky="nsew", padx=12)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        self.navigation = ttk.Treeview(body, show="tree", selectmode="browse", height=6)
        self.navigation.column("#0", width=138, minwidth=138, stretch=False)
        self.navigation.grid(row=0, column=0, sticky="ns", padx=(0, 8))
        container = ttk.Frame(body)
        container.grid(row=0, column=1, sticky="nsew")
        container.columnconfigure(0, weight=1)
        container.rowconfigure(0, weight=1)
        self.pages = {"chat": ChatPage(container, self), "inbox": InboxPage(container, self),
            "work": WorkPage(container, self), "memory": MemoryPage(container, self), "connections": ConnectionsPage(container, self),
            "settings": SettingsPage(container, self)}
        for key, label in (("chat", "对话"), ("inbox", "收件箱"), ("work", "委托与工作"), ("memory", "记忆"), ("connections", "连接"), ("settings", "设置")):
            self.navigation.insert("", "end", iid=key, text=label)
            self.pages[key].grid(row=0, column=0, sticky="nsew")
        composer = ttk.Frame(root, padding=(16, 8))
        composer.grid(row=2, column=0, sticky="ew")
        composer.columnconfigure(0, weight=1)
        self.recipient = ttk.Label(composer, text="发送到：日常对话")
        self.recipient.grid(row=0, column=0, sticky="w", pady=(0, 4))
        self.input = tk.Text(composer, height=3, wrap="word", undo=True, padx=8, pady=6)
        self.input.grid(row=1, column=0, sticky="ew")
        self.input.bind("<Control-Return>", self.send)
        actions = ttk.Frame(composer, padding=(10, 0))
        actions.grid(row=1, column=1, sticky="ns")
        self.send_button = ttk.Button(actions, text="发送", command=self.send)
        self.send_button.pack(fill="x", pady=(0, 6))
        ttk.Label(actions, text="Ctrl + Enter").pack()
        self.status = ttk.Label(root, text="", padding=(16, 3), wraplength=1050)
        self.status.grid(row=3, column=0, sticky="ew")
        ttk.Label(root, text="关闭窗口后，后台继续；“退出助理”会保存进度并停止运行。", padding=(16, 4)).grid(row=4, column=0, sticky="w")
        self.navigation.bind("<<TreeviewSelect>>", self.navigate)
        self.navigation.selection_set("chat")
        self.pages["chat"].tkraise()
        self.set_connected(info)
        self.poll_timer = root.after(50, self.poll)
        self.schedule_refresh()

    def set_connected(self, info):
        """只在收到宿主握手后显示已连接，模型未启用时禁止发送新对话。"""
        self.connected, self.info = True, info
        self.connection.configure(text="已连接 · " + ("对话可用" if info["model_enabled"] else "未启用模型"))
        self.send_button.state(["!disabled"] if info["model_enabled"] and not self.sending else ["disabled"])

    def poll(self):
        """所有跨线程回调在这里执行，工作线程没有 Tk 控件引用。"""
        if self.closed: return
        for _ in range(64):
            try: item = self.bridge.events.get_nowait()
            except queue.Empty: break
            if item[0] == "result": self.bridge.result(item)
            elif item[0] == "connected":
                self.set_connected(item[1])
                self.schedule_refresh()
            elif item[0] == "changed": self.schedule_refresh()
            elif item[0] == "disconnected":
                self.connected = False
                self.connection.configure(text="已断开")
                self.send_button.state(["disabled"])
                self.status.configure(text=item[1])
            if self.closed: return  # 退出回执可以在本次回调中关闭窗口，后续排队结果不再触碰控件。
        if not self.closed: self.poll_timer = self.root.after(50, self.poll)

    def query(self, method, params, received):
        """只读响应回到当前页面，错误明确显示，不伪造空数据为成功。"""
        def done(value, error):
            """回调只在主线程调用，关闭窗口之后不再操作控件。"""
            if self.closed: return
            if error is not None: self.status.configure(text=str(error))
            else: received(value)
        try: self.bridge.request(method, params, done)
        except HarnessError as exc: self.status.configure(text=str(exc))

    def command(self, method, params, *, done=None, quiet=False):
        """保存失败时保留原输入和版本；不会在恢复连接后自动重放控制。"""
        def finished(value, error):
            """只有真实回执才能显示已保存；随后刷新对应的业务状态。"""
            if self.closed: return
            if not quiet: self.status.configure(text=str(error) if error else "已保存。")
            if done is not None: done(value, error)
            if error is None: self.schedule_refresh()
        if not self.connected:
            finished(None, HarnessError("host_unavailable", "请先连接助理；输入尚未提交"))
            return
        try: self.bridge.request(method, params, finished, mutation=True)
        except HarnessError as exc: finished(None, exc)

    def schedule_refresh(self):
        """合并短时间内的提交通知，避免模型处理期间频繁重建整个窗口。"""
        if not self.closed and self.refresh_timer is None:
            self.refresh_timer = self.root.after(180, self.refresh)

    def refresh(self):
        """保持当前页面、选择和草稿；连接状态由独立订阅负责核对。"""
        if self.closed: return
        if self.refresh_timer is not None:
            self.root.after_cancel(self.refresh_timer)
            self.refresh_timer = None
        if self.connected:
            self.pages[self.current_page].refresh()

    def navigate(self, event=None):
        """切换页面不提交消息、反馈或委托。"""
        selected = self.navigation.selection()
        if selected:
            self.current_page = selected[0]
            self.pages[self.current_page].tkraise()
            self.refresh()

    def open_conversation(self, key):
        """不同话题分别保留未发送草稿，打开建议本身不会发送该草稿。"""
        self.drafts[self.conversation_id] = self.input.get("1.0", "end-1c")
        self.conversation_id = key
        self.input.delete("1.0", "end")
        self.input.insert("1.0", self.drafts.get(key, ""))
        self.navigation.selection_set("chat")
        self.current_page = "chat"
        self.pages["chat"].tkraise()
        self.refresh()

    def open_job(self, key):
        """从收件箱定位原工作，只读跳转不消耗工作预算。"""
        self.navigation.selection_set("work")
        self.current_page = "work"
        self.pages["work"].tkraise()
        self.pages["work"].show_job(key)

    def send(self, event=None):
        """接收回执与模型答复分开显示；提交时继续编辑的后续文字不会被迟到回执清除。"""
        if self.sending or not self.connected or not self.info["model_enabled"]: return "break"
        text, conversation = self.input.get("1.0", "end-1c").strip(), self.conversation_id
        if not text: return "break"
        self.sending = True
        self.send_button.state(["disabled"])

        def received(value, error):
            """仅清理确实已接收的那份草稿，其他话题或新输入保持原样。"""
            self.sending = False
            if self.connected and self.info["model_enabled"]: self.send_button.state(["!disabled"])
            if error is None:
                if conversation == self.conversation_id and self.input.get("1.0", "end-1c").strip() == text:
                    self.input.delete("1.0", "end")
                    self.drafts[conversation] = ""
                self.status.configure(text="消息已接收，答复会显示在对话中。")

        self.command("send", {"text": text, "conversation_id": conversation}, done=received)
        return "break"

    def reconnect(self):
        """只有用户点击此按钮才允许启动宿主；只读重连不自动复活已退出的助理。"""
        def received(value, error):
            """新实例握手后重新读取当前状态，不重放此前失败的控制。"""
            if error: self.status.configure(text=str(error))
            else:
                self.set_connected(value)
                self.schedule_refresh()
        self.bridge.request("hello", {}, received, restart=True)

    def shutdown(self):
        """退出助理先等待宿主保存并释放数据库，再关闭本窗口。"""
        if self.exiting: return
        if not messagebox.askyesno("退出助理", "将保存当前进度并停止后台运行。确定退出助理？", parent=self.root): return
        self.exiting = True

        def received(value, error):
            """没有退出完成回执时保留窗口及错误提示，不能假报后台已经停止。"""
            self.exiting = False
            if error is None: self.close()

        self.command("shutdown", {}, done=received)

    def restart(self):
        """用户明确重启后先等待检查点保存，再用原启动模式连接新宿主，窗口和草稿保持打开。"""
        if self.exiting or not self.connected:
            return
        if not messagebox.askyesno("重启助理", "将保存工作进度并重新加载设置。未完成工作继续核对原模型和工具范围。重启助理？", parent=self.root):
            return
        self.exiting = True
        def connected(value, error):
            """新握手成功才显示重启完成；离线启动模式不会被设置按钮改为联网模式。"""
            self.exiting = False
            if error:
                self.status.configure(text=str(error))
            else:
                self.set_connected(value)
                self.status.configure(text="助理已重启，新工作使用已保存设置。")
                self.schedule_refresh()
        def stopped(value, error):
            """退出失败不创建另一个宿主；只有确认原宿主已保存进度才重新启动。"""
            if error:
                self.exiting = False
                self.status.configure(text=str(error))
                return
            self.connected = False
            self.send_button.state(["disabled"])
            self.connection.configure(text="正在重启")
            try:
                self.bridge.request("hello", {}, connected, restart=True)
            except HarnessError as exc:
                connected(None, exc)
        self.command("shutdown", {}, done=stopped, quiet=True)

    def callback_error(self, kind, value, traceback):
        """界面错误保留可验证记录并明显提示，不输出可能包含个人正文的异常细节。"""
        self.callback_errors.append(kind.__name__)
        LOGGER.error("desktop.callback_failed type=%s", kind.__name__)
        self.status.configure(text="界面更新遇到错误，请刷新；已提交的操作保留在宿主。")

    def close(self):
        """窗口关闭只回收自己的线程，宿主的工作、来源同步与预算继续保留。"""
        if self.closed: return
        self.closed = True
        self.root.after_cancel(self.poll_timer)
        if self.refresh_timer is not None: self.root.after_cancel(self.refresh_timer)
        try: self.bridge.close()
        finally: self.root.destroy()


def run_desktop(data_dir, *, no_model=False):
    """先确认真实显示环境可用，再启动宿主；Tk mainloop 始终在当前主线程运行。"""
    try:
        root = tk.Tk()
        root.withdraw()
    except tk.TclError:
        raise HarnessError("desktop_display_unavailable", "无法打开桌面显示，请在 Linux 桌面或 WSLg 会话中运行") from None
    window = None
    try:
        _, info = asyncio.run(ensure_service(data_dir, no_model=no_model))
        window = Window(root, data_dir, info, no_model=no_model)
        root.deiconify()
        root.mainloop()
    finally:
        if window is not None and not window.closed: window.close()
        elif window is None: root.destroy()
