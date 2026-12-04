"""统一设置页；模型、扩展及应用策略走宿主版本化接口，保存成功后明确提示重启生效。"""

from tkinter import messagebox, ttk

from p_ai.common.validation import HarnessError
from personal_assistant.ui.settings_forms import BUDGET_FIELDS, MODEL_FIELDS, POLICY_FIELDS, FieldForm
from personal_assistant.ui.settings_mcp import McpSettings
from personal_assistant.ui.settings_skills import SkillSettings


class SettingsPage(ttk.Frame):
    """每个表单持有自己的版本和草稿；后台业务变化只刷新未编辑的字段。"""

    def __init__(self, parent, owner):
        """不在 Tk 主线程读取配置、连接 MCP 或等待宿主退出。"""
        super().__init__(parent, padding=12)
        self.owner, self.snapshot, self.epoch = owner, None, 0
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        toolbar = ttk.Frame(self)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(toolbar, text="设置", style="Heading.TLabel").pack(side="left")
        ttk.Button(toolbar, text="重新加载", command=self.reload).pack(side="right")
        ttk.Button(toolbar, text="重启助理", command=owner.restart).pack(side="right", padx=8)
        self.tabs = ttk.Notebook(self)
        self.tabs.grid(row=1, column=0, sticky="nsew")
        self.forms, self.buttons = {}, {}
        for key, label, fields in (("model", "模型与接口", MODEL_FIELDS), ("budget", "运行预算", BUDGET_FIELDS),
                                   ("policy", "助理策略", POLICY_FIELDS)):
            form = FieldForm(self.tabs, fields, columns=2 if key == "budget" else 1)
            self.forms[key] = form
            actions = ttk.Frame(form)
            actions.grid(row=form.rows, column=0, columnspan=4 if key == "budget" else 2, sticky="ew", pady=(10, 0))
            self.buttons[key] = ttk.Button(actions, text="保存", command=lambda name=key: self.save(name))
            self.buttons[key].pack(side="left")
            if key == "model":
                self.key_notice = ttk.Label(form, text="新密钥只写入私有配置，已保存的密钥不会显示。", wraplength=600)
                self.key_notice.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="w", pady=8)
            self.tabs.add(form, text=label)
        self.mcp = McpSettings(self.tabs, self)
        self.skills = SkillSettings(self.tabs, self)
        self.tabs.insert(1, self.mcp, text="MCP 服务")
        self.tabs.insert(2, self.skills, text="Skill")
        self.message = ttk.Label(self, text="保存后重启助理生效；已有工作保留原模型、预算和工具范围。", wraplength=720)
        self.message.grid(row=2, column=0, sticky="ew", pady=(8, 0))

    def refresh(self, *, force=False):
        """迟到的旧查询不能替换已保存的新版本；有草稿时不自动重载对应表单。"""
        self.epoch += 1
        epoch = self.epoch
        def received(value):
            """宿主只返回脱敏字段，页面不会获得已有密钥或环境值。"""
            if epoch == self.epoch:
                self.apply(value, force=force)
        self.owner.query("settings", {}, received)

    def apply(self, value, *, force=False):
        """成功回执与只读刷新共用渲染，编辑中的其他区块继续保留它的原始版本。"""
        self.snapshot = value
        self.forms["model"].load({"protocol": "chat", **value["model"]}, value["configuration_revision"], force=force)
        for key in ("budget", "policy"):
            self.forms[key].load(value["assistant"], value["assistant_revision"], force=force)
        self.key_notice.configure(text="已保存密钥，留空会保留原值。" if value["model"]["api_key_set"] else "尚未配置模型，请填写名称、对应协议完整地址和密钥。")
        self.mcp.load(value, force=force)
        self.skills.load(value, force=force)

    def reload(self):
        """重新加载会丢弃草稿，只有用户明确点击并确认时才执行。"""
        dirty = any(form.dirty for form in self.forms.values()) or self.mcp.dirty or self.skills.dirty
        if dirty and not messagebox.askyesno("重新加载设置", "将丢弃尚未保存的设置草稿，继续重新加载？", parent=self.owner.root):
            return
        self.refresh(force=True)

    def save(self, key):
        """只提交本区块的可编辑字段；最终验证失败时保留输入和旧版本。"""
        form = self.forms[key]
        if form.expected is None or self.buttons[key].instate(["disabled"]):
            return
        try:
            values = form.values()
        except HarnessError as exc:
            self.message.configure(text=str(exc))
            return
        if key == "model":
            values = {name: value for name, value in values.items() if value != ""}
        generation = form.generation
        self.buttons[key].state(["disabled"])
        def done(value, error):
            """只有保存成功才清除密钥输入；其他区块的草稿继续保留。"""
            self.buttons[key].state(["!disabled"])
            if error is None:
                form.dirty = form.generation != generation
                form.expected = value["configuration_revision" if key == "model" else "assistant_revision"]
            self.saved(value, error)
        self.owner.command("settings_save", {"section": "model" if key == "model" else "assistant",
            "expected": form.expected, "values": values}, done=done, quiet=True)

    def saved(self, value, error):
        """回执丢失或版本冲突不能显示成功；用户仍能检查输入再手动重试。"""
        self.epoch += 1
        if error is not None:
            self.message.configure(text=str(error))
        else:
            self.apply(value)
            self.message.configure(text="已保存。模型、MCP、Skill、预算与策略在重启助理后生效；撤销 MCP 授权立即阻止后续调用。")
