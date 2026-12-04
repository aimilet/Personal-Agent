"""收件箱、记忆与连接的原生页面；只提交用户选择的操作，刷新、查看与打开均不建立新工作。"""

from tkinter import StringVar, messagebox, ttk
import re

from p_ai.common.validation import HarnessError
from personal_assistant.connectors.contracts import DAILY_REQUESTS, POLL_INTERVAL, polling_settings
from personal_assistant.ui.widgets import Editor, KINDS, STATES, Table, set_text, short, text_view


class InboxPage(ttk.Frame):
    """在一个列表中区分建议、成果、问题、失败和提醒，正文选择后才登记展示。"""

    def __init__(self, parent, owner):
        """列表和详情均为原生控件，反馈按钮只作用于选中的建议。"""
        super().__init__(parent, padding=12)
        self.owner, self.current, self.epoch, self.shown = owner, None, 0, set()
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.rowconfigure(2, weight=2)
        ttk.Label(self, text="收件箱", style="Heading.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.table = Table(self, [("title", "内容", 450), ("kind", "类型", 100), ("read", "状态", 80)], self.select)
        self.table.grid(row=1, column=0, sticky="nsew")
        frame, self.detail = text_view(self, height=10)
        frame.grid(row=2, column=0, sticky="nsew", pady=10)
        actions = ttk.Frame(self)
        actions.grid(row=3, column=0, sticky="w")
        self.open_button = ttk.Button(actions, text="打开对话", command=self.open)
        self.open_button.pack(side="left", padx=(0, 6))
        self.job_button = ttk.Button(actions, text="查看工作", command=self.job)
        self.job_button.pack(side="left", padx=6)
        self.accept = ttk.Button(actions, text="采纳建议", command=lambda: self.feedback("accept"))
        self.accept.pack(side="left", padx=6)
        self.dismiss = ttk.Button(actions, text="这次不用", command=lambda: self.feedback("dismiss"))
        self.dismiss.pack(side="left", padx=6)
        self.select(None)

    def refresh(self):
        """两类读取完成后一起更新列表；迟到的旧刷新不能覆盖新的结果。"""
        self.epoch += 1
        epoch, parts = self.epoch, {}

        def receive(kind, values):
            """按类型保留原业务身份，列表身份只供控件选择使用。"""
            if epoch != self.epoch: return
            parts[kind] = values
            if len(parts) != 2: return
            rows = [{"id": "suggestion:" + item["id"], "kind": "suggestion", "value": item} for item in parts["suggestion"]]
            rows += [{"id": "notice:" + item["id"], "kind": item["kind"], "value": item} for item in parts["notice"]]
            rows.sort(key=lambda item: (item["value"]["created_at"], item["id"]), reverse=True)
            self.table.replace(rows, lambda item: (short(item["value"]["text"]), KINDS.get(item["kind"], "通知"),
                                                   "已查看" if item["value"]["shown_at"] else "未读"))
            if not rows: set_text(self.detail, "收件箱暂无内容。建议、工作成果、必要问题和提醒会显示在这里。")

        self.owner.query("suggestions", {}, lambda value: receive("suggestion", value))
        self.owner.query("notices", {"history": True}, lambda value: receive("notice", value))

    def select(self, item):
        """实际显示详情之后才发出展示回执，最小化窗口或后台查询不算查看。"""
        self.current = item
        suggestion = item is not None and item["kind"] == "suggestion"
        self.open_button.state(["!disabled"] if item and (suggestion or item["value"].get("conversation_id")) else ["disabled"])
        self.job_button.state(["!disabled"] if item and item["kind"] in ("job_result", "job_question", "job_failed") else ["disabled"])
        for button in (self.accept, self.dismiss): button.state(["!disabled"] if suggestion else ["disabled"])
        set_text(self.detail, item["value"]["text"] if item else "选择一项查看内容。")
        if item and item["id"] not in self.shown and self.winfo_ismapped() and self.owner.root.state() == "normal":
            value = item["value"]
            key = value["delivery_id"] if suggestion else value["id"]
            if key:
                self.shown.add(item["id"])
                self.owner.command("shown", {"kind": "suggestion" if suggestion else "notice", "id": key}, quiet=True)

    def open(self):
        """打开建议只关联对话，不提交任何任务或模型请求。"""
        item = self.current
        if item is None: return
        if item["kind"] == "suggestion":
            self.owner.query("open", {"suggestion_id": item["value"]["id"]}, lambda result: self.owner.open_conversation(result["id"]))
        elif item["value"].get("conversation_id"):
            self.owner.open_conversation(item["value"]["conversation_id"])

    def job(self):
        """从成果或提问进入原工作，避免根据通知文字猜工作身份。"""
        if self.current:
            self.owner.open_job(self.current["value"]["object_id"])

    def feedback(self, action):
        """反馈只修订建议评价，不代替明确委托或外部操作批准。"""
        if self.current and self.current["kind"] == "suggestion":
            self.owner.command("feedback", {"suggestion_id": self.current["value"]["id"], "action": action})


class MemoryPage(ttk.Frame):
    """显示当前记忆、来源及版本，编辑和遗忘都沿用宿主的并发版本检查。"""

    def __init__(self, parent, owner):
        """完整正文另行读取，列表刷新不会改动已经打开的编辑草稿。"""
        super().__init__(parent, padding=12)
        self.owner, self.current, self.selected, self.epoch = owner, None, None, 0
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.rowconfigure(2, weight=2)
        ttk.Label(self, text="记忆", style="Heading.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.table = Table(self, [("content", "内容", 450), ("scope", "适用范围", 140), ("basis", "依据", 90)], self.select)
        self.table.grid(row=1, column=0, sticky="nsew")
        frame, self.detail = text_view(self)
        frame.grid(row=2, column=0, sticky="nsew", pady=10)
        actions = ttk.Frame(self)
        actions.grid(row=3, column=0, sticky="w")
        self.edit_button = ttk.Button(actions, text="编辑", command=self.edit)
        self.edit_button.pack(side="left", padx=(0, 8))
        self.forget_button = ttk.Button(actions, text="遗忘", command=self.forget)
        self.forget_button.pack(side="left")
        self.select(None)

    def refresh(self):
        """显示当前有效版本，已遗忘来源不会继续留在列表中。"""
        self.epoch += 1
        epoch = self.epoch

        def received(values):
            """旧查询完成时不替换新一轮记忆列表。"""
            if epoch != self.epoch: return
            self.table.replace(values, lambda item: (short(item["content"]), item["scope"], "已确认" if item["confirmation"] == "confirmed" else "待验证"))
            if not values: set_text(self.detail, "还没有可查看的记忆。用户明确陈述和有来源的记录会在这里显示。")

        self.owner.query("memories", {}, received)

    def select(self, item):
        """选择身份和版本一起绑定详情，不能将迟到的来源显示到另一个条目。"""
        self.current = None
        self.selected = (item["id"], item["version"]) if item else None
        for button in (self.edit_button, self.forget_button): button.state(["disabled"])
        if item is None:
            set_text(self.detail, "选择一条记忆查看内容和来源。")
            return
        selected = self.selected

        def received(value):
            """完整原文到达后才允许编辑，避免把列表中的截短预览存回数据库。"""
            if selected != self.selected: return
            self.current = value
            set_text(self.detail, f"{value['content']}\n\n适用范围：{value['scope']}\n版本：{value['version']}\n"
                     f"依据：{'用户已确认' if value['confirmation'] == 'confirmed' else '待验证记录'}\n\n原始来源：\n{value['source_text']}")
            for button in (self.edit_button, self.forget_button): button.state(["!disabled"])

        self.owner.query("memory", {"memory_id": item["id"], "version": item["version"]}, received)

    def edit(self):
        """对话框冻结打开时的版本，其他客户端的后续修改由宿主拒绝覆盖。"""
        value = self.current
        if value is None: return
        Editor(self.owner, "编辑记忆", f"适用范围：{value['scope']}；正在编辑版本 {value['version']}。", value["content"],
               lambda content, done: self.owner.command("edit", {"memory_id": value["memory_id"], "version": value["version"], "content": content}, done=done))

    def forget(self):
        """遗忘影响原始来源和相关本地工作，需用户在原生确认框中明确选择。"""
        value = self.current
        if value is None: return
        if messagebox.askyesno("遗忘这条记忆", "将撤回这条记忆的原始来源、同源派生信息及相关本地工作。确定遗忘？", parent=self.owner.root):
            self.owner.command("forget", {"memory_id": value["memory_id"], "version": value["version"]})


class ConnectionsPage(ttk.Frame):
    """展示 QQ 同步健康并管理周期和额度，私有授权仍由可信导入入口处理。"""

    def __init__(self, parent, owner):
        """已有账号可明确断开；连接建立由可信 mail-connect 入口导入私有授权码。"""
        super().__init__(parent, padding=12)
        self.owner, self.current, self.epoch = owner, None, 0
        self.draft, self.saving, self.reload_requested = None, False, False
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        ttk.Label(self, text="连接", style="Heading.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.table = Table(self, [("account", "账号", 360), ("state", "连接状态", 150)], self.select, height=4)
        self.table.grid(row=1, column=0, sticky="ew")
        frame, self.detail = text_view(self)
        frame.grid(row=2, column=0, sticky="nsew", pady=10)
        settings = ttk.Frame(self)
        settings.grid(row=3, column=0, sticky="ew")
        self.interval, self.daily = StringVar(), StringVar()
        ttk.Label(settings, text="轮询周期（秒）").pack(side="left")
        self.interval_input = ttk.Spinbox(settings, from_=POLL_INTERVAL["minimum"], to=POLL_INTERVAL["maximum"],
                                         textvariable=self.interval, width=7)
        self.interval_input.pack(side="left", padx=(6, 16))
        ttk.Label(settings, text="每日请求上限").pack(side="left")
        self.daily_input = ttk.Spinbox(settings, from_=DAILY_REQUESTS["minimum"], to=DAILY_REQUESTS["maximum"],
                                      textvariable=self.daily, width=8)
        self.daily_input.pack(side="left", padx=6)
        self.error = ttk.Label(self, foreground="#b3261e", wraplength=680)
        self.error.grid(row=4, column=0, sticky="w", pady=5)
        actions = ttk.Frame(self)
        actions.grid(row=5, column=0, sticky="w")
        self.save_button = ttk.Button(actions, text="保存轮询设置", command=self.save)
        self.save_button.pack(side="left", padx=(0, 8))
        self.reload_button = ttk.Button(actions, text="载入当前设置", command=self.reload)
        self.reload_button.pack(side="left", padx=(0, 8))
        self.check_button = ttk.Button(actions, text="立即检查", command=self.check)
        self.check_button.pack(side="left", padx=(0, 8))
        self.disconnect = ttk.Button(actions, text="停用此连接", command=self.disable)
        self.disconnect.pack(side="left")
        self.select(None)

    def refresh(self):
        """同步状态与动作状态是不同事实，未知效果始终明确显示。"""
        self.epoch += 1
        epoch = self.epoch

        def received(value):
            """旧的账号列表不能覆盖新一轮查询。"""
            if epoch != self.epoch: return
            self.snapshot = value
            self.table.replace(value["accounts"], lambda item: (item["email"], STATES.get(item["status"], item["status"])))
            if not value["accounts"]:
                set_text(self.detail, "尚未连接 QQ 邮箱。可以先使用本地对话、收件箱、委托和记忆。\n\n账号连接和授权范围仍由你明确指定。")

        self.owner.query("sources", {}, received)

    def select(self, item):
        """同一账号刷新保留未保存草稿及原版本，旧窗口不能覆盖另一窗口的新设置。"""
        same = bool(item and self.current and item["id"] == self.current["id"])
        dirty = bool(self.draft and (self.interval.get(), self.daily.get()) !=
                     (str(self.draft["interval_seconds"]), str(self.draft["daily_requests"])))
        if not same or not dirty or self.reload_requested:
            self.draft = dict(item) if item else None
            self.interval.set(str(item["interval_seconds"]) if item else "")
            self.daily.set(str(item["daily_requests"]) if item else "")
            self.reload_requested = False
            self.error.configure(text="")
        self.current = item
        for widget in (self.interval_input, self.daily_input, self.save_button, self.reload_button):
            widget.state(["!disabled"] if item and not self.saving else ["disabled"])
        self.check_button.state(["!disabled"] if item and item["status"] == "active" else ["disabled"])
        self.disconnect.state(["!disabled"] if item and item["status"] != "disabled" else ["disabled"])
        if item:
            streams = [entry for entry in self.snapshot["sync"] if entry["account_id"] == item["id"]]
            lines = [f"账号：{item['email']}", f"状态：{STATES.get(item['status'], item['status'])}",
                     f"文件夹：{item['mailbox']}", f"轮询周期：{item['interval_seconds']} 秒；"
                     f"今日请求：{item['used_requests']} / {item['daily_requests']}（UTC 日）"]
            lines += [f"{entry['stream']}：{STATES.get(entry['state'], entry['state'])}；最近错误：{entry['error_code'] or '无'}" for entry in streams]
            set_text(self.detail, "\n".join(lines))
        else:
            set_text(self.detail, "选择一个连接查看范围和状态。")

    def save(self):
        """原生输入先校验格式和边界，再提交绑定账号版本的持久控制；错误保留草稿。"""
        if self.draft is None or self.saving: return
        try:
            values = (self.interval.get().strip(), self.daily.get().strip())
            if any(re.fullmatch(r"[0-9]{1,6}", value) is None for value in values):
                raise ValueError("数值格式无效")
            interval, daily = map(int, values)
            polling_settings(interval, daily)
        except (ValueError, HarnessError):
            self.error.configure(text="轮询周期须为 15—3600 秒，日额度须为 1—100000 次。")
            return
        original = self.draft
        self.saving = True
        self.save_button.state(["disabled"])
        def done(value, error):
            """成功回执更新本窗口基准；冲突保留原输入，可明确载入另一窗口的新设置。"""
            self.saving = False
            if error is None and self.current and self.current["id"] == original["id"]:
                self.draft = {**original, "interval_seconds": interval, "daily_requests": daily}
            self.error.configure(text=str(error) if error else "")
            self.save_button.state(["!disabled"] if self.current else ["disabled"])
        self.owner.command("mail_polling", {"account_id": original["id"], "version": original["version"],
            "interval_seconds": interval, "daily_requests": daily, "expected_interval": original["interval_seconds"],
            "expected_daily": original["daily_requests"]}, done=done)

    def reload(self):
        """用户明确选择后才放弃未保存草稿，并读取当前已提交的设置。"""
        self.reload_requested = True
        self.refresh()

    def check(self):
        """只检查选中账号，宿主保留 UID 游标及已消耗额度。"""
        if self.current and self.current["status"] == "active":
            self.owner.command("source_sync", {"account_id": self.current["id"]})

    def disable(self):
        """停用阻止新请求，不能宣称已经撤销已提交的本地提醒。"""
        if self.current and messagebox.askyesno("停用连接", "将暂停该连接的新请求及相关工作，已提交的本地提醒继续保留。确定停用？", parent=self.owner.root):
            self.owner.command("mail_disable", {"account_id": self.current["id"]})
