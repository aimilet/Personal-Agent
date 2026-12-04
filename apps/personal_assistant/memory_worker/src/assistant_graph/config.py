"""独立记忆进程配置；模型复用 p-ai 的导入校验，图连接和数据目录在启动前固定。"""

from dataclasses import dataclass, field
from pathlib import Path
import re
from urllib.parse import urlsplit

from p_ai.app.storage import read_json
from p_ai.app.initialize import imported_config
from p_ai.models.config import parse_model_config
from p_ai.common.validation import HarnessError, bounded_text
from personal_assistant.config import checked_path


@dataclass(frozen=True)
class GraphConfig:
    """仅允许当前已经验证的向量维度；模型和维度变化需要新目录重建索引。"""

    state_directory: str
    model_config: str
    namespace: str
    neo4j_uri: str
    neo4j_user: str = "neo4j"
    neo4j_password: str = field(default="", repr=False)
    embedding_model: str = "text-embedding-v4"
    embedding_dimensions: int = 1024
    daily_model_calls: int = 128
    daily_embedding_calls: int = 1024
    model_timeout: int = 180
    output_tokens: int = 8192

    def __post_init__(self):
        """拒绝路径、账号、连接和额度中的歧义，不从客户端请求接受连接覆盖。"""
        checked_path(self.state_directory)
        checked_path(self.model_config)
        if type(self.namespace) is not str or re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", self.namespace) is None:
            raise HarnessError("invalid_graph_config", "图命名空间须为有界的小写标识")
        for name in ("neo4j_uri", "neo4j_user", "neo4j_password", "embedding_model"):
            bounded_text(getattr(self, name), name, 4096 if name == "neo4j_uri" else 256, empty=name == "neo4j_password")
        parsed = urlsplit(self.neo4j_uri)
        if (parsed.scheme not in ("bolt", "bolt+s", "neo4j+s") or not parsed.hostname
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
            raise HarnessError("invalid_graph_config", "图连接须为不含凭据和路径的 Bolt 地址")
        if parsed.scheme == "bolt" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise HarnessError("invalid_graph_config", "非本机图连接必须使用 TLS")
        if not self.neo4j_password and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise HarnessError("invalid_graph_config", "远程图连接必须配置认证")
        if type(self.embedding_dimensions) is not int or self.embedding_dimensions != 1024:
            raise HarnessError("invalid_graph_config", "当前索引契约固定 1024 维，更换维度需重新验收")
        for name, lower, upper in (("daily_model_calls", 1, 10000), ("daily_embedding_calls", 1, 10000),
                                   ("model_timeout", 1, 300), ("output_tokens", 1024, 16384)):
            if type(getattr(self, name)) is not int or not lower <= getattr(self, name) <= upper:
                raise HarnessError("invalid_graph_config", name + " 超出图进程允许范围")

    def model(self):
        """复用显式提供的模型和凭据，只在本工作进程请求中采用低思考强度。"""
        from dataclasses import replace
        value = imported_config(Path(self.model_config), Path.cwd())
        model = parse_model_config(value["model"])
        if model.protocol.value != "chat" or not model.chat_url.endswith("/chat/completions"):
            raise HarnessError("invalid_graph_model", "当前图适配器需要标准 chat 与同服务 embedding 接口")
        return replace(model, reasoning_effort="low")


def load_config(path: Path) -> GraphConfig:
    """图配置可能含数据库口令，只接受现有私有文件读取规则。"""
    value = read_json(checked_path(str(path)))
    if type(value) is not dict or not set(value).issubset(GraphConfig.__dataclass_fields__):
        raise HarnessError("invalid_graph_config", "图配置字段无效")
    try:
        return GraphConfig(**value)
    except TypeError as exc:
        raise HarnessError("invalid_graph_config", "图配置缺少必要字段") from exc
