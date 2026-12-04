"""MCP 设置面板；具名编辑、真实目录测试和后台授权分别走固定宿主接口，不把配置或认证作为代码执行。"""

import json
from tkinter import messagebox, ttk

from p_ai.common.validation import HarnessError
from personal_assistant.ui.settings_forms import FieldForm, json_text
from personal_assistant.ui.widgets import Table
from personal_assistant.ui.widgets import preview

CONNECTION_FIELDS = (
    ("name", "服务名称", str), ("transport", "连接方式", ("stdio", "streamable_http")),
    ("description", "用途", str), ("command", "本地程序", str), ("args", "参数（JSON 数组）", "json_array"),
    ("cwd", "启动目录", str), ("url", "远程 MCP 地址", str),
)
ACCESS_FIELDS = (
    ("timeout", "请求超时（1—120 秒）", int), ("network", "本地服务允许联网", bool),
    ("read_paths", "只读路径（JSON 数组）", "json_array"), ("write_paths", "可写路径（JSON 数组）", "json_array"),
    ("env_from_env", "环境变量引用（JSON 对象）", "json_object"),
    ("headers_from_env", "认证头变量引用（JSON 对象）", "json_object"),
)


class McpSettings(ttk.Frame):
    """表单草稿与已保存的服务清单分开；测试和授权只能针对已保存且当前未被修改的定义。"""

    def __init__(self, parent, page):
        """复用现有原生表格和表单，不启动任何进程或联网请求。"""
        super().__init__(parent, padding=10)
        self.page, self.snapshot, self.current = page, None, None
        self.expected, self.original_name, self.select_after_save = None, None, None
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        listing = ttk.Frame(self)
        listing.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        listing.columnconfigure(0, weight=1)
        listing.rowconfigure(1, weight=1)
        ttk.Button(listing, text="新增服务", command=self.new).grid(row=0, column=0, sticky="ew", pady=(0, 8))
        self.table = Table(listing, (("name", "服务", 130), ("allowed", "后台权限", 86)), self.selected)
        self.table.grid(row=1, column=0, sticky="nsew")
        self.test_button = ttk.Button(listing, text="连接测试", command=self.test)
        self.test_button.grid(row=2, column=0, sticky="ew", pady=(8, 4))
        self.allow_button = ttk.Button(listing, text="允许后台使用", command=self.authorize)
        self.allow_button.grid(row=3, column=0, sticky="ew", pady=4)
        self.remove_button = ttk.Button(listing, text="移除服务", command=self.remove)
        self.remove_button.grid(row=4, column=0, sticky="ew", pady=4)
        editor = ttk.Frame(self)
        editor.grid(row=0, column=1, sticky="nsew")
        editor.columnconfigure(0, weight=1)
        editor.rowconfigure(0, weight=1)
        tabs = ttk.Notebook(editor)
        tabs.grid(row=0, column=0, sticky="nsew")
        self.connection, self.access = FieldForm(tabs, CONNECTION_FIELDS), FieldForm(tabs, ACCESS_FIELDS)
        tabs.add(self.connection, text="连接")
        tabs.add(self.access, text="访问与认证")
        self.save_button = ttk.Button(editor, text="保存服务", command=self.save)
        self.save_button.grid(row=1, column=0, sticky="w", pady=6)
        self.notice = ttk.Label(editor, text="stdio 填本地程序与参数；HTTP 填地址。认证只填写环境变量名称。", wraplength=480)
        self.notice.grid(row=2, column=0, sticky="ew")
        self._fill(None, None)

    @property
    def dirty(self):
        """主设置页用同一草稿状态控制重新加载确认。"""
        return self.connection.dirty or self.access.dirty

    def load(self, value, *, force=False):
        """更新服务行和授权状态，但不覆盖正在编辑的程序、参数或地址。"""
        self.snapshot = value
        if force:
            self.connection.dirty = self.access.dirty = False
        self.table.replace([{**item, "id": item["name"]} for item in value["servers"]],
                           lambda item: (item["name"], "已授权" if item["authorized"] else "未授权"))
        if not self.dirty and self.original_name is None:
            self._fill(None, value["configuration_revision"])
        if self.select_after_save is not None:
            self.table.select(self.select_after_save)
            self.select_after_save = None

    def _fill(self, item, expected):
        """静态环境只显示名称；值留在宿主，保存原服务时按原版本保留。"""
        self.current, self.original_name, self.expected = item, item["name"] if item else None, expected
        data = item["definition"] if item else {}
        connection = {"name": self.original_name or "", "transport": data.get("transport", "stdio" if "command" in data else "streamable_http"),
                      "description": data.get("description", ""), "command": data.get("command", ""),
                      "args": json_text(data.get("args", [])), "cwd": data.get("cwd", "."), "url": data.get("url", "")}
        if item is None:
            connection["transport"] = "stdio"
        access = {"timeout": data.get("timeout", 30), "network": data.get("network", False),
                  **{key: json_text(data.get(key, [])) for key in ("read_paths", "write_paths")},
                  **{key: json_text(data.get(key, {})) for key in ("env_from_env", "headers_from_env")}}
        self.connection.load(connection, expected, force=True)
        self.access.load(access, expected, force=True)
        self.allow_button.configure(text="撤销后台授权" if item and item["authorized"] else "允许后台使用")
        names = item.get("inline_environment_names", []) if item else []
        self.notice.configure(text="认证填写环境变量名称，不填写密钥值。" + (" 已存在的静态环境将保留：" + "、".join(names) if names else ""))

    def selected(self, item):
        """切换行不能丢掉未保存的旧服务草稿，操作身份继续绑定旧表单。"""
        if self.snapshot is None or self.dirty:
            return
        if item is not None:
            self._fill(item, self.snapshot["configuration_revision"])
        elif self.current is not None:
            self._fill(None, self.snapshot["configuration_revision"])

    def new(self):
        """只有用户明确丢弃旧草稿才开始新的服务定义。"""
        if self.dirty and not messagebox.askyesno("新增 MCP 服务", "将丢弃当前服务的未保存草稿，继续新增？", parent=self.page.owner.root):
            return
        self.table.tree.selection_remove(self.table.tree.selection())
        self._fill(None, self.snapshot["configuration_revision"] if self.snapshot else None)
        self.connection.variables["name"].set("")

    def save(self):
        """服务字段按传输方式收敛，程序参数保持数组而不是 shell 字符串。"""
        if self.expected is None or self.save_button.instate(["disabled"]):
            return
        try:
            connection, access = self.connection.values(), self.access.values()
            name = connection.pop("name")
            transport = connection["transport"]
            definition = {"transport": transport, "description": connection["description"] or name, "timeout": access["timeout"]}
            if transport == "stdio":
                definition.update({key: connection[key] for key in ("command", "args", "cwd")})
                definition.update({key: access[key] for key in ("network", "read_paths", "write_paths", "env_from_env")})
            else:
                definition.update(url=connection["url"], headers_from_env=access["headers_from_env"])
        except HarnessError as exc:
            self.page.message.configure(text=str(exc))
            return
        self.save_button.state(["disabled"])
        generations = self.connection.generation, self.access.generation
        def done(value, error):
            """保存失败保留全部草稿；成功才定位新名称并清理旧版本。"""
            self.save_button.state(["!disabled"])
            if error is None:
                unchanged = generations == (self.connection.generation, self.access.generation)
                if unchanged:
                    self.connection.dirty = self.access.dirty = False
                else:
                    self.original_name, self.expected = name, value["configuration_revision"]
                    self.current = next(item for item in value["servers"] if item["name"] == name)
                self.select_after_save = name
            self.page.saved(value, error)
        self.page.owner.command("settings_mcp_save", {"expected": self.expected, "name": name,
            "original_name": self.original_name, "definition": definition}, done=done, quiet=True)

    def saved_target(self):
        """未经保存的定义不能被误认为已经测试或获得后台权限。"""
        if self.current is None:
            self.page.message.configure(text="请先保存或选择一个 MCP 服务。")
            return None
        if self.dirty:
            self.page.message.configure(text="请先保存服务定义，再测试连接或调整后台权限。")
            return None
        return {"expected": self.expected, "name": self.original_name}

    def test(self):
        """按钮只触发初始化和工具目录读取，结果明确区分目录测试与业务调用。"""
        target = self.saved_target()
        if target is None or self.test_button.instate(["disabled"]):
            return
        self.test_button.state(["disabled"])
        self.page.message.configure(text="正在测试 MCP 连接并读取工具目录……")
        def done(value, error):
            """工具列表按真实返回展示，不把成功初始化宣称成业务工具已经执行。"""
            self.test_button.state(["!disabled"])
            if error:
                self.page.message.configure(text=str(error))
            else:
                names = [item["name"] for item in value["tools"]]
                more = "；目录还有后续页" if value["next_cursor"] or value["next_offset"] is not None else ""
                self.page.message.configure(text=f"连接成功，当前页有 {len(names)} 个工具" + more + "。本次未调用业务工具，也未授予后台权限。")
                content = "\n\n".join(item["name"] + "\n" + item.get("description", "") for item in value["tools"])
                preview(self.page.owner, "MCP 工具目录 · " + value["server"], content or "服务返回空工具目录。")
        self.page.owner.command("settings_mcp_test", target, done=done, quiet=True)

    def authorize(self):
        """后台授权独立确认已保存的服务地址、程序及访问范围；撤销不撤回已发生的外部效果。"""
        target = self.saved_target()
        if target is None:
            return
        allowed = not self.current["authorized"]
        if allowed:
            data = self.current["definition"]
            destination = data.get("url") or json.dumps([data.get("command"), *data.get("args", [])], ensure_ascii=False)
            scope = "\n只读：" + "、".join(data.get("read_paths", [])) + "\n可写：" + "、".join(data.get("write_paths", []))
            if "command" in data:
                scope += "\n启动目录：" + data.get("cwd", ".") + "\n联网：" + ("允许" if data.get("network", False) else "禁止")
            prompt = "允许已明确委托的后台工作使用该服务的工具、资源和提示模板？\n" + destination + scope
            if not messagebox.askyesno("允许后台使用 MCP", prompt, parent=self.page.owner.root):
                return
        self.page.owner.command("settings_mcp_authorize", {**target, "assistant_expected": self.snapshot["assistant_revision"],
            "allowed": allowed}, done=self.page.saved, quiet=True)

    def remove(self):
        """移除配置项不删除外部程序或数据；旧工作恢复会继续核对原服务契约。"""
        target = self.saved_target()
        if target is None or not messagebox.askyesno("移除 MCP 服务", "从配置移除“" + self.original_name + "”？", parent=self.page.owner.root):
            return
        self.page.owner.command("settings_mcp_remove", target, done=self.page.saved, quiet=True)
