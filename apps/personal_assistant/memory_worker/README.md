# 独立图记忆工作进程

Graphiti 0.31.2、Neo4j 与模型适配在此独立子项目中安装；个人主动助理通过有界 JSON 行协议调用该工作进程，不向 p-ai Harness 基础环境引入图数据库依赖。

## 安装依赖

从仓库根目录运行：

```bash
uv sync --project apps/personal_assistant/memory_worker --locked
```

## 运行与安全边界

- 源码入口为 `assistant_graph.cli`（命令名 `personal-assistant-memory`），仅接受 `--config /绝对路径/graph.json`。
- 普通使用时由个人主动助理的记忆网关自动启动与回收，不接受外部传入任意 Cypher 或覆盖数据库连接。
- `graph.json` 包含模型与数据库连接配置，仅保存在本机私有目录中，不要提交到版本库。
