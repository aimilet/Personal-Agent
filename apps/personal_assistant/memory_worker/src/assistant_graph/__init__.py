"""独立图记忆进程；Graphiti 依赖仅由此包加载，应用通过版本化数据契约访问。"""

import os

# 必须先于 Graphiti 导入设置，避免构造图客户端时发送匿名遥测。
os.environ["GRAPHITI_TELEMETRY_ENABLED"] = "false"
