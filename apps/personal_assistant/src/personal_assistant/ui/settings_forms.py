"""设置页的原生表单与字段定义；类型转换留在 UI，最终范围和协议校验仍由宿主原配置解析器完成。"""

import json
import tkinter as tk
from tkinter import ttk

from p_ai.common.validation import HarnessError, json_object
from p_ai.models.config import REASONING_EFFORTS

MODEL_FIELDS = (
    ("name", "模型名称", str), ("protocol", "接口协议", ("chat", "responses", "anthropic")),
    ("chat_url", "Chat 完整地址", str), ("response_url", "Responses 完整地址", str),
    ("anthropic_url", "Anthropic 完整地址", str), ("reasoning_effort", "工作思考强度", ("", *REASONING_EFFORTS)),
    ("api_key", "API 密钥", "secret"),
)
BUDGET_FIELDS = (
    ("daily_model_calls", "每日消息分析调用上限", int), ("daily_job_calls", "每日后台工作调用上限", int),
    ("job_model_calls", "单项工作调用上限", int), ("job_seconds", "单项工作超时（秒）", int),
    ("job_tool_seconds", "单次工具超时（秒）", int), ("model_timeout", "消息分析超时（秒）", float),
    ("max_output_tokens", "消息分析输出上限（token）", int), ("context_bytes", "消息分析资料上限（字节）", int),
    ("event_attempts", "消息分析尝试上限", int), ("analysis_reasoning_effort", "消息分析思考强度", ("", *REASONING_EFFORTS)),
)
POLICY_FIELDS = (
    ("timezone", "时区（如 Asia/Shanghai）", str), ("daily_suggestions", "每日建议上限", int),
    ("cooldown_seconds", "建议间隔（秒）", int), ("suggestion_lifetime_hours", "建议有效期（小时）", int),
    ("quiet_start_hour", "建议静默开始（0—23 时）", int), ("quiet_end_hour", "建议静默结束（0—23 时）", int),
    ("preference_prior", "偏好判断先验权重", float),
)


class FieldForm(ttk.Frame):
    """原生 Entry、Combobox 和 Checkbutton；刷新不会覆盖尚未保存的表单。"""

    def __init__(self, parent, fields, *, columns=1):
        """字段定义只来自本地代码；外部配置不能指定控件、回调或 Python 类型。"""
        super().__init__(parent, padding=12)
        self.fields, self.variables = fields, {}
        self.dirty, self.loading, self.expected = False, False, None
        self.generation = 0
        self.rows = (len(fields) + columns - 1) // columns
        for index in range(columns):
            self.columnconfigure(index * 2 + 1, weight=1)
        for index, (name, label, kind) in enumerate(fields):
            row, column = index % self.rows, index // self.rows * 2
            ttk.Label(self, text=label).grid(row=row, column=column, sticky="w", padx=(0, 10), pady=4)
            variable = tk.BooleanVar(self, False) if kind is bool else tk.StringVar(self)
            self.variables[name] = variable
            if isinstance(kind, tuple):
                widget = ttk.Combobox(self, textvariable=variable, values=kind, state="readonly")
            elif kind is bool:
                widget = ttk.Checkbutton(self, variable=variable)
            else:
                widget = ttk.Entry(self, textvariable=variable, show="•" if kind == "secret" else "")
            widget.grid(row=row, column=column + 1, sticky="ew", padx=(0, 12) if columns > 1 else 0, pady=4)
            variable.trace_add("write", self.changed)

    def changed(self, *args):
        """程序加载不算编辑；用户输入保持独立草稿和它最初读取的版本。"""
        if not self.loading:
            self.dirty = True
            self.generation += 1

    def load(self, values, expected, *, force=False):
        """密钥永远不回填；只有用户重新加载或确认保存成功才替换草稿。"""
        if self.dirty and not force:
            return
        self.loading = True
        try:
            for name, _, kind in self.fields:
                value = values.get(name, False if kind is bool else "")
                self.variables[name].set("" if kind == "secret" else value)
            self.expected, self.dirty = expected, False
        finally:
            self.loading = False

    def values(self):
        """数值必须能明确转换；JSON 参数拒绝重复键和超大文本，不解释为命令行代码。"""
        values = {}
        for name, label, kind in self.fields:
            value = self.variables[name].get()
            if isinstance(value, str) and kind != "secret":
                value = value.strip()
            try:
                if kind in (int, float):
                    value = kind(value)
                elif kind == "json_object":
                    value = json_object(value or "{}", 16384)
                elif kind == "json_array":
                    value = json_object('{"items":' + (value or "[]") + '}', 16384)["items"]
                    if type(value) is not list:
                        raise ValueError()
                elif kind == "paths":
                    value = [line.strip() for line in value.splitlines() if line.strip()]
            except (ValueError, TypeError, HarnessError):
                raise HarnessError("settings_input_invalid", f"{label} 的格式无效，请检查输入") from None
            values[name] = value
        return values


def json_text(value):
    """服务参数按标准 JSON 显示，保留真正的参数边界和中文。"""
    return json.dumps(value, ensure_ascii=False)
