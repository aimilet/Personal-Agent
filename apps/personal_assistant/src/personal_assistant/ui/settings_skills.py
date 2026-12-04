"""Skill 设置面板；管理附加目录、停用与预加载，目录发现和文件读取仍由宿主完成。"""

import tkinter as tk
from tkinter import filedialog, ttk

from personal_assistant.ui.widgets import Table


class SkillSettings(ttk.Frame):
    """停用从可用目录中排除技能；取消预加载仍允许按需使用，两个动作独立显示。"""

    def __init__(self, parent, page):
        """编辑只产生本地草稿，不移动、删除或执行任何 Skill 文件。"""
        super().__init__(parent, padding=12)
        self.page, self.expected, self.current, self.catalog = page, None, None, None
        self.dirty, self.loading, self.epoch = False, False, 0
        self.generation = 0
        self.disabled, self.preload = [], []
        self.enabled = tk.BooleanVar(self, True)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)
        ttk.Checkbutton(self, text="启用 Skill", variable=self.enabled).grid(row=0, column=0, sticky="w")
        ttk.Button(self, text="添加目录", command=self.add_directory).grid(row=0, column=1, sticky="e")
        ttk.Label(self, text="附加技能目录，每行一个；项目 .agents/skills 和用户 skills 目录会自动发现。").grid(row=1, column=0, columnspan=2, sticky="w", pady=4)
        self.directories = tk.Text(self, height=3, wrap="none", undo=True)
        self.directories.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.table = Table(self, (("name", "技能", 150), ("enabled", "启用", 80), ("preload", "预加载", 80)), self.selected, height=5)
        self.table.grid(row=3, column=0, columnspan=2, sticky="nsew")
        self.detail = ttk.Label(self, text="保存目录后发现技能；停用不会删除技能文件。", wraplength=650)
        self.detail.grid(row=4, column=0, columnspan=2, sticky="ew", pady=6)
        actions = ttk.Frame(self)
        actions.grid(row=5, column=0, columnspan=2, sticky="ew")
        self.toggle_button = ttk.Button(actions, text="停用 / 启用所选技能", command=self.toggle)
        self.toggle_button.pack(side="left")
        ttk.Button(actions, text="预加载 / 取消预加载", command=self.toggle_preload).pack(side="left", padx=8)
        self.save_button = ttk.Button(actions, text="保存 Skill 设置", command=self.save)
        self.save_button.pack(side="right")
        self.enabled.trace_add("write", self.changed)
        self.directories.bind("<<Modified>>", self.changed_text)

    def changed(self, *args):
        """开关和目录修改不立即改变后台任务，保存后随下次宿主启动采用。"""
        if not self.loading:
            self.dirty = True
            self.generation += 1
            self.render()

    def changed_text(self, event=None):
        """只在真实文本编辑后标记草稿，程序加载和清除 modified 标志不会递归触发保存。"""
        if self.directories.edit_modified():
            self.changed()
            self.directories.edit_modified(False)

    def load(self, snapshot, *, force=False):
        """未保存草稿保留原版本，另一窗口改变目录时不能偷偷覆盖本窗口选择。"""
        if self.dirty and not force:
            return
        value = snapshot["skills"]
        self.loading = True
        try:
            self.enabled.set(value["enabled"])
            self.disabled, self.preload = list(value["disabled"]), list(value["preload"])
            self.directories.delete("1.0", "end")
            self.directories.insert("1.0", "\n".join(value["directories"]))
            self.directories.edit_modified(False)
            self.expected, self.dirty = snapshot["configuration_revision"], False
        finally:
            self.loading = False
        self.epoch += 1
        epoch = self.epoch
        def received(value):
            """迟到目录或编辑期间的查询不能覆盖新的草稿列表。"""
            if epoch != self.epoch or self.dirty:
                return
            self.catalog = value
            self.render()
        self.page.owner.query("settings_skills", {"expected": self.expected}, received)

    def render(self):
        """状态明确区分整体开关、单项停用和显式预加载。"""
        if self.catalog is None:
            return
        self.table.replace([{**item, "id": item["name"]} for item in self.catalog["skills"]], lambda item: (
            item["name"], "是" if self.enabled.get() and item["name"] not in self.disabled else "否",
            "是" if item["name"] in self.preload else "否"))

    def selected(self, item):
        """用途和实际文件路径来自宿主发现结果，不根据用户名称猜测目录。"""
        self.current = item
        if item:
            self.detail.configure(text=item["description"] + "\n" + item["path"])

    def add_directory(self):
        """原生目录选择只增加扫描范围，不安装或运行新依赖。"""
        selected = filedialog.askdirectory(parent=self.page.owner.root, title="选择 Skill 目录", mustexist=True)
        if selected:
            current = self.directories.get("1.0", "end-1c").strip()
            self.directories.insert("end", ("\n" if current else "") + selected)

    def toggle(self):
        """停用明确排除按需加载，并同时取消该项预加载以保持配置一致。"""
        if not self.current:
            return
        name = self.current["name"]
        if name in self.disabled:
            self.disabled.remove(name)
        else:
            self.disabled.append(name)
            if name in self.preload:
                self.preload.remove(name)
        self.changed()

    def toggle_preload(self):
        """取消预加载不会停用；预加载必须是当前已启用的技能且至多四项。"""
        if not self.current:
            return
        name = self.current["name"]
        if name in self.preload:
            self.preload.remove(name)
        elif not self.enabled.get() or name in self.disabled:
            self.page.message.configure(text="先启用该技能，再设置预加载。")
            return
        elif len(self.preload) >= 4:
            self.page.message.configure(text="最多预加载四个 Skill，请先取消其他项。")
            return
        else:
            self.preload.append(name)
        self.changed()

    def save(self):
        """所有列表在宿主整份配置验证后一次发布，失败保留原目录和停用选择。"""
        if self.expected is None or self.save_button.instate(["disabled"]):
            return
        values = {"enabled": self.enabled.get(), "directories": [line.strip() for line in self.directories.get("1.0", "end-1c").splitlines() if line.strip()],
                  "preload": self.preload, "disabled": self.disabled}
        self.save_button.state(["disabled"])
        generation = self.generation
        def done(value, error):
            """真实成功回执才结束草稿，后续目录发现使用刚保存的版本。"""
            self.save_button.state(["!disabled"])
            if error is None:
                self.dirty = self.generation != generation
                self.expected = value["configuration_revision"]
            self.page.saved(value, error)
        self.page.owner.command("settings_save", {"section": "skills", "expected": self.expected, "values": values}, done=done, quiet=True)
