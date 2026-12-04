"""委托与工作的原生页面；按钮保留所查看的版本及问题身份，提醒统一进入收件箱。"""

from tkinter import messagebox, ttk

from personal_assistant.ui.widgets import Editor, STATES, Table, preview, set_text, short, text_view


class WorkPage(ttk.Frame):
    """工作状态与委托控制分别展示，本地提醒沿用同一委托状态。"""

    def __init__(self, parent, owner):
        """使用原生 Notebook 切换工作与委托两个列表，详情和动作始终针对选中的稳定身份。"""
        super().__init__(parent, padding=12)
        self.owner, self.current_job, self.current_mandate = owner, None, None
        self.epoch, self.job_selection, self.requested_job = 0, None, None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        ttk.Label(self, text="委托与工作", style="Heading.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.tabs = ttk.Notebook(self)
        self.tabs.grid(row=1, column=0, sticky="nsew")
        self.job_frame, self.mandate_frame = (ttk.Frame(self.tabs, padding=8) for _ in range(2))
        for frame, name in ((self.job_frame, "工作"), (self.mandate_frame, "委托")):
            self.tabs.add(frame, text=name)
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(0, weight=1)
            frame.rowconfigure(1, weight=2)
        self.jobs = Table(self.job_frame, [("title", "工作", 390), ("state", "进度", 140)], self.select_job)
        self.jobs.grid(row=0, column=0, sticky="nsew")
        frame, self.job_detail = text_view(self.job_frame, height=10)
        frame.grid(row=1, column=0, sticky="nsew", pady=8)
        actions = ttk.Frame(self.job_frame)
        actions.grid(row=2, column=0, sticky="ew")
        self.answer = ttk.Button(actions, text="回答问题", command=self.answer_question)
        self.answer.pack(side="left", padx=(0, 6))
        self.conversation = ttk.Button(actions, text="打开对话", command=self.open_conversation)
        self.conversation.pack(side="left", padx=6)
        self.files = ttk.Combobox(actions, state="readonly", width=24)
        self.files.pack(side="left", padx=6, fill="x", expand=True)
        self.file_button = ttk.Button(actions, text="预览文件", command=self.open_file)
        self.file_button.pack(side="left", padx=6)
        self.mandates = Table(self.mandate_frame, [("title", "委托", 370), ("kind", "类型", 90), ("state", "状态", 100), ("jobs", "未完成", 80)], self.select_mandate)
        self.mandates.grid(row=0, column=0, sticky="nsew")
        frame, self.mandate_detail = text_view(self.mandate_frame)
        frame.grid(row=1, column=0, sticky="nsew", pady=8)
        actions = ttk.Frame(self.mandate_frame)
        actions.grid(row=2, column=0, sticky="w")
        self.pause = ttk.Button(actions, text="暂停", command=lambda: self.change_mandate("paused"))
        self.resume = ttk.Button(actions, text="恢复", command=lambda: self.change_mandate("active"))
        self.cancel = ttk.Button(actions, text="取消委托", command=lambda: self.change_mandate("cancelled"))
        for button in (self.pause, self.resume, self.cancel): button.pack(side="left", padx=(0, 8))
        self.tabs.bind("<<NotebookTabChanged>>", lambda event: self.refresh())
        self.select_job(None)
        self.select_mandate(None)

    def refresh(self):
        """只刷新当前子页，来源提交通知不会不断改动其他页面的选择。"""
        self.epoch += 1
        epoch, current = self.epoch, self.tabs.index("current")

        def received(values):
            """响应与发起时的子页和刷新版本绑定，旧数据不覆盖当前视图。"""
            if epoch != self.epoch: return
            if current == 0:
                self.jobs.replace(values, lambda item: (short(item["title"]), STATES.get(item["state"], item["state"])))
                if self.requested_job:
                    key, self.requested_job = self.requested_job, None
                    if key in self.jobs.records: self.jobs.select(key)
                    else: self.select_job({"id": key})
                if not values and not self.current_job: set_text(self.job_detail, "还没有后台工作。明确委托之后，工作进度和产物会显示在这里。")
            elif current == 1:
                self.mandates.replace(values, lambda item: (short(item["title"]), "持续" if item["kind"] == "ongoing" else "一次性",
                    STATES.get(item["status"], item["status"]), item["jobs_unfinished"]))

        self.owner.query(("jobs", "mandates")[current], {}, received)

    def show_job(self, key):
        """从通知按原工作 ID 跳转，打开本身不执行工作。"""
        self.requested_job = key
        self.tabs.select(self.job_frame)
        self.refresh()

    def select_job(self, item):
        """详情尚未到达时关闭动作按钮，避免操作上一个选中的工作。"""
        self.current_job = None
        self.job_selection = item["id"] if item else None
        self.answer.state(["disabled"])
        self.conversation.state(["disabled"])
        self.file_button.state(["disabled"])
        self.files.configure(values=())
        self.files.set("")
        if item is None:
            set_text(self.job_detail, "选择一项工作查看进度、问题或产物。")
            return
        key = item["id"]

        def received(job):
            """回答按钮持有所看到的问题令牌，另一窗口答复后的新问题不会被旧答案覆盖。"""
            if key != self.job_selection: return
            self.current_job = job
            lines = [job["title"], "状态：" + STATES.get(job["state"], job["state"])]
            if job["reference_dirty"]: lines.append("参考资料已有变化，后续操作需重新核对。")
            if job["question"]: lines += ["", "需要补充：", job["question"]]
            if job["result"]: lines += ["", job["result"]]
            if job["stop_code"] and job["state"] == "failed": lines += ["", "未完成原因：" + job["stop_code"]]
            set_text(self.job_detail, "\n".join(lines))
            self.answer.state(["!disabled"] if job["state"] == "waiting_input" else ["disabled"])
            self.conversation.state(["!disabled"] if job.get("conversation_id") else ["disabled"])
            paths = [value["path"] for value in job["artifacts"]]
            self.files.configure(values=paths)
            if paths and job["state"] == "completed":
                self.files.current(0)
                self.file_button.state(["!disabled"])

        self.owner.query("job", {"job_id": key}, received)

    def answer_question(self):
        """对话框保留打开时的问题身份，提交期间可继续查看其他页面。"""
        job = self.current_job
        if job and job["state"] == "waiting_input":
            Editor(self.owner, "回答工作中的问题", job["question"], "", lambda content, done: self.owner.command("answer",
                {"job_id": job["id"], "question_token": job["question_token"], "text": content}, done=done))

    def open_conversation(self):
        """只切换到原对话，不把查看结果作为用户的新要求。"""
        if self.current_job and self.current_job.get("conversation_id"):
            self.owner.open_conversation(self.current_job["conversation_id"])

    def open_file(self):
        """只展示宿主返回的受管文本，不使用默认关联程序打开产物。"""
        if self.current_job and self.files.get():
            self.owner.query("artifact", {"job_id": self.current_job["id"], "path": self.files.get()},
                lambda value: preview(self.owner, value["path"], ("文件在交付之后已改变，下面显示当前内容。\n\n" if value["changed"] else "") + value["content"]))

    def select_mandate(self, item):
        """按钮只对应允许的状态转换，服务器仍会核对所查看的版本。"""
        self.current_mandate = item
        state = item["status"] if item else None
        self.pause.state(["!disabled"] if state == "active" else ["disabled"])
        self.resume.state(["!disabled"] if state == "paused" else ["disabled"])
        self.cancel.state(["!disabled"] if state in ("active", "paused") else ["disabled"])
        set_text(self.mandate_detail, f"{item['title']}\n\n{item['request']}\n\n状态：{STATES.get(state, state)}" if item else "选择一项委托查看原始要求。")

    def change_mandate(self, state):
        """取消需要明确确认；暂停和恢复按当前条目版本提交，立即生效而不等待模型。"""
        item = self.current_mandate
        if item is None: return
        if state == "cancelled" and not messagebox.askyesno("取消委托", "将停止这项委托的后续工作和提醒。确定取消？", parent=self.owner.root):
            return
        self.owner.command("mandate", {"mandate_id": item["id"], "version": item["version"], "status": state})
