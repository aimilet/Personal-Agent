---
name: mcp-check
description: 当用户要求通过 MCP 做算术核验并生成可验证的 JSON 文件时，发现工具、取得真实结果、写入文件并执行本地校验。
compatibility: Linux/WSL，Python 3.12，Harness 已配置名为 demo 的 MCP 服务。
metadata:
  version: "1.0"
---

# MCP 结果核验

这个流程用于验证 Skill、MCP、文件工具和命令工具能够协作。

1. 用 `read_skill_file` 阅读 [结果格式](references/result-format.md) 和 [校验脚本](scripts/check_result.py)。相对路径均以当前 Skill 目录为基准。
2. 使用 `mcp_list` 发现 `demo` 的工具，再用 `mcp_describe_tool` 阅读 `add` 的输入 schema。按用户指定的两个整数调用，缺少数字时先询问用户。
3. 通过 `mcp_read_resource` 读取 `notes://verification`，结合实际结果判断下一步。
4. 用文件工具将输入和实际返回的和写入用户指定的 JSON 文件；用户未指定文件名时使用 `result.json`。已有文件必须先读取版本再修改。
5. 使用 `run_command` 执行 `python3 <当前 Skill 目录>/scripts/check_result.py <结果文件路径>`。用实际退出码和输出确认校验是否通过。
6. 完成时说明结果文件、MCP 结果和校验结果，引用对应工具观测。

Skill 不授予文件、命令或网络权限。遇到待审批就交给宿主处理；不能改写命令绕过拒绝。MCP 调用效果未知时先检查现场，不能直接重跑。
