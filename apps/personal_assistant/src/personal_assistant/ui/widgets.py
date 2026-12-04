"""原生 ttk 表格与文本对话框；不自绘控件、不执行内容中的链接或文件，交互更新始终留在 Tk 线程。"""

import tkinter as tk
from tkinter import ttk

from personal_assistant.terminal import safe_text

STATES = {"queued": "已排队", "running": "进行中", "waiting_input": "等待答复", "waiting_approval": "待确认",
          "waiting_effect": "效果待核实", "paused": "已暂停", "completed": "已完成", "failed": "未完成",
          "cancelled": "已取消", "withdrawn": "已撤回", "active": "有效", "auth_required": "需要更新授权码",
          "disabled": "已停用", "pending": "待处理", "ready": "已就绪", "retry_due": "等待重试", "confirmed": "已核实",
          "unknown": "结果待核实", "started": "已开始", "prepared": "已准备", "applied": "已处理", "received": "已接收",
          "analyzing": "正在整理", "excluded": "已撤回", "opened": "已打开", "available": "可查看"}
KINDS = {"suggestion": "建议", "job_result": "工作成果", "job_question": "需要答复", "job_failed": "未完成", "reminder": "提醒"}


def short(value, limit=90):
    """列表只显示清楚的预览，完整正文在详情区读取。"""
    text = " ".join(safe_text(value or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def text_view(parent, *, height=12):
    """带原生滚动条的只读正文区域，保留选择和复制能力。"""
    frame = ttk.Frame(parent)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(0, weight=1)
    text = tk.Text(frame, wrap="word", height=height, padx=10, pady=8, state="disabled", relief="flat")
    bar = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=bar.set)
    text.grid(row=0, column=0, sticky="nsew")
    bar.grid(row=0, column=1, sticky="ns")
    return frame, text


def set_text(widget, value, *, follow=False):
    """正文未变就保持选择和滚动；查看旧消息时不强制跳到末尾。"""
    value = safe_text(value)
    if widget.get("1.0", "end-1c") == value:
        return
    position = widget.yview()
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", value)
    widget.configure(state="disabled")
    if follow and (not position or position[1] >= 0.98):
        widget.see("end")
    elif position:
        widget.yview_moveto(position[0])


class Table(ttk.Frame):
    """轻量封装原生 Treeview；刷新保留选中对象，不能用行号代替稳定业务身份。"""

    def __init__(self, parent, columns, selected, *, height=8):
        """列名与宽度来自界面代码，数据只能填入单元格。"""
        super().__init__(parent)
        self.records, self.selected = {}, selected
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(self, columns=[key for key, _, _ in columns], show="headings", selectmode="browse", height=height)
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=60, stretch=key == columns[0][0])
        bar = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._select)

    def _select(self, event=None):
        """只有当前列表仍包含该身份时才交给页面，移除的旧行不能继续操作。"""
        selected = self.tree.selection()
        self.selected(self.records.get(selected[0]) if selected else None)

    def replace(self, values, cells):
        """原地更新条目；不会因重复刷新把用户选中的另一行改成第一行。"""
        records = {item["id"]: item for item in values}
        for key in tuple(self.records):
            if key not in records:
                self.tree.delete(key)
        self.records = records
        for index, item in enumerate(values):
            value = tuple(safe_text(part) for part in cells(item))
            if self.tree.exists(item["id"]): self.tree.item(item["id"], values=value)
            else: self.tree.insert("", "end", iid=item["id"], values=value)
            self.tree.move(item["id"], "", index)
        self._select()

    def select(self, key):
        """通知跳转按业务 ID 定位，不执行额外业务动作。"""
        if key in self.records:
            self.tree.selection_set(key)
            self.tree.see(key)


class Editor(tk.Toplevel):
    """原生文本编辑／答复窗口；提交失败保留草稿和原版本，不静默覆盖新的服务端内容。"""

    def __init__(self, owner, title, prompt, content, submit):
        """submit 接收文本和完成回调，网络等待不阻塞当前窗口。"""
        super().__init__(owner.root)
        self.title(title)
        self.geometry("640x400")
        self.transient(owner.root)
        self.submit_action = submit
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        ttk.Label(self, text=safe_text(prompt), wraplength=600, padding=12).grid(row=0, column=0, sticky="ew")
        self.editor = tk.Text(self, wrap="word", padx=10, pady=8, height=10, undo=True)
        self.editor.grid(row=1, column=0, padx=12, sticky="nsew")
        self.editor.insert("1.0", content)
        self.error = ttk.Label(self, text="", padding=(12, 5), wraplength=600)
        self.error.grid(row=2, column=0, sticky="ew")
        actions = ttk.Frame(self, padding=12)
        actions.grid(row=3, column=0, sticky="e")
        self.save = ttk.Button(actions, text="保存", command=self.submit)
        self.save.pack(side="left", padx=4)
        ttk.Button(actions, text="关闭", command=self.destroy).pack(side="left")
        self.editor.bind("<Control-Return>", self.submit)
        self.editor.focus_set()

    def submit(self, event=None):
        """空白内容留在编辑器提示，按原版本提交的输入不会随列表刷新改变。"""
        if self.save.instate(["disabled"]): return "break"
        content = self.editor.get("1.0", "end-1c").strip()
        if not content:
            self.error.configure(text="请输入内容。")
            return "break"
        self.save.state(["disabled"])
        self.submit_action(content, self.done)
        return "break"

    def done(self, value, error):
        """迟到回执遇到用户已关闭窗口时不再操作已销毁控件。"""
        if not self.winfo_exists(): return
        if error is not None:
            self.save.state(["!disabled"])
            self.error.configure(text=safe_text(str(error)))
        else:
            self.destroy()


def preview(owner, title, content):
    """只读预览不会根据扩展名打开外部程序。"""
    window = tk.Toplevel(owner.root)
    window.title(safe_text(title))
    window.geometry("760x560")
    frame, text = text_view(window)
    frame.pack(fill="both", expand=True, padx=12, pady=12)
    set_text(text, content)
    ttk.Button(window, text="关闭", command=window.destroy).pack(pady=(0, 12))
    return window
