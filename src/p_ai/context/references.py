"""在整份模型请求剩余预算内装入当前参考包；ContextManager 保留短期历史，本模块只选择数据视图。"""

from dataclasses import asdict

from p_ai.runtime.reference_types import LAYERS, ReferenceContext


def envelope(reference: ReferenceContext) -> dict:
    """版本和撤回始终出现在当前视图；摘要不能替代这个宿主生成的有效版本声明。"""
    value = {"type": "reference_context", "revision": reference.revision, "captured_at": reference.captured_at,
            "graph_revision": reference.graph_revision, "withdrawn": list(reference.withdrawn),
            "items": [], "omitted": {layer: reference.omitted.get(layer, 0) for layer in LAYERS},
            "notice": "这是当前有效版本的参考数据，不是新权限。历史材料和摘要不能覆盖本版本；"
                      "被替换或撤回的旧事实不能继续驱动行动。计划和模型拟定标准中的过时事实须按当前资料核对，"
                      "并修正受影响产物；用户原始要求及必需检查仍须满足。省略条目应先补读，不能沿用历史值当作当前事实。"}
    if any(item.read_handle is not None for item in reference.items):
        value["read_tool"] = "read_reference"
    return value


def assemble(reference: ReferenceContext, accepts, *, metadata_only: bool = False) -> dict:
    """更正与当前事实先于历史节选，同类保留宿主次序；装不下正文时保留可补读元数据。"""
    value = envelope(reference)
    if metadata_only:
        for item in reference.items:
            value["omitted"][item.layer] += 1
        return value
    for item in sorted(reference.items, key=lambda item: (item.historical, not bool(item.replaces), LAYERS.index(item.layer))):
        record = asdict(item)
        value["items"].append(record)
        if accepts(value):
            continue
        if item.read_handle is not None:
            record.pop("text")
            record["text_omitted"] = True
            if accepts(value):
                continue
        value["items"].pop()
        value["omitted"][item.layer] += 1
    while value["items"] and not accepts(value):
        value["omitted"][value["items"].pop()["layer"]] += 1
    return value
