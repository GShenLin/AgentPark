# 通过 ACP 使用 AgentPark 原生 Agent

[English](agentpark-acp.en.md) · **简体中文**

**AgentPark Agent** 是 AgentPark 自带的 [ACP v1](https://agentclientprotocol.com/protocol/v1/overview) 智能体。可以在画布里直接使用，也可以由支持 stdio 的外部客户端启动。它使用原生 Agent 的执行引擎，即使项目里没有其他节点也能独立运行。

## 在画布里使用

1. 以工作区所有者身份进入项目，创建或编辑 **ACP Agent**，在目标列表选择 **AgentPark Agent**。这个目标随应用提供，无需单独安装或登录外部 CLI。每次展开目标列表时，AgentPark 会自动检测可用的 ACP 智能体。安装新智能体后，重新展开列表即可。
2. 展开 **模型** 即可向提供商获取最新列表。选择聊天模型，再检查协作模式和推理参数。选择的模型只应用到这个 ACP 节点或会话。推理使用所选提供商的凭据和额度。
3. 设置工作目录和工具审批方式后保存。单独发送 `/status` 可以查看模型、模式和目录。`/help` 和 `/status` 在未绑定模型时也能使用，不消耗推理额度。

展开「模型」时，已有选项仍可使用。AgentPark 优先查询当前模型的提供商，随后查询菜单中的其他聊天提供商。尚未选择模型时，直接查询菜单中的所有聊天提供商。结果会自动更新，查询过程中重复展开会共用本次请求。部分提供商失败时可展开错误详情，下一次展开模型菜单会重新查询。

模型菜单和「提供商测试」共用目录查询流程，无需先到设置页刷新。查询不会发送推理消息，也不会切换默认模型。绑定账号的结果按账号隔离，切换绑定后旧结果失效。未绑定账号的普通 API Key 提供商沿用原有规则，将发现的新模型追加到该提供商的模型列表。

创建会话时，AgentPark 会复制「新建 Agent 默认配置」中的聊天设置，包含模型、指令、工具、技能、插件、MCP 和知识库选择。画布上为该 ACP 节点填写的指令会追加到系统提示。更改全局默认配置只影响新建会话。会话内的模型调整只对当前会话生效。显式修改 ACP 节点的选项后，再次启动会话会应用这些修改。刷新目标列表不会创建持久化聊天。

如果需要 Agent 处理项目文件，请设置 ACP 节点的工作目录。留空时，画布为该目标分配独立的工作区。外部客户端传入的 `cwd` 应为本机绝对路径。画布启用远程工作区后，ACP 客户端通过远程工具访问所选设备。

## 外部客户端

在源码目录中，可以用安装了项目依赖的 Python 启动以下命令。启动后等待客户端在标准输入中发送 JSON-RPC 消息。

```powershell
python -m src.cli acp
```

编辑器通常会把进程启动目录设为正在编辑的项目。推荐直接指定启动脚本的绝对路径。下面给出客户端的单个进程配置，外层字段由编辑器决定。请根据安装位置调整路径。

```json
{
  "command": "C:\\AgentPark\\.venv\\Scripts\\python.exe",
  "args": ["-I", "-u", "C:\\AgentPark\\scripts\\agentpark_acp.py"]
}
```

- `--setup` 启动交互式终端向导，用于配置本机模型提供商与 API Key 别名（同时通过 ACP `authMethods` 声明为 `terminal` 认证）。
- 可选参数 `--graph` 指定会话所属的项目，默认值为 `default`。每个项目的 ACP 历史独立保存。
- 便携版构建使用 `AgentPark.exe` 作为命令，参数为 `["acp"]`；独立的 `agentpark-acp` 二进制可直接运行（默认使用 `~/.agentpark` 作为配置目录）。这些入口均不打开 WebUI 或监听端口。
- `--workspace-root` 指定存放 AgentPark 配置、内置技能和运行数据的安装目录。它与客户端的项目目录 `cwd` 用途不同。已有的 `AGENTPARK_CONFIG_PATH` 可指定本机 Provider 配置文件。
- 客户端与进程之间使用 UTF-8 JSON Lines。标准输出专供协议使用，诊断输出走标准错误。连接建立后先发送 `initialize`，再发送带有 `cwd` 和 `mcpServers` 的 `session/new`。

## 协议与权限

| 功能 | 实现行为 |
| --- | --- |
| 初始化 | 协商 ACP v1，在 `authMethods` 中声明 `terminal` 认证（`--setup`）；尚未配置可用聊天提供商时，打开会话返回 `-32000` 认证错误。 |
| 会话 | 支持 `session/new`、`list`、`load`、`resume`、`set_title`、`close`、`delete`。列表支持按工作目录过滤和游标分页。 |
| 工作区 | 支持 `additionalDirectories`。按顺序传入现有本机目录的绝对路径，模型能看到全部根目录。相对路径仍以 `cwd` 为基准。加载、恢复或分叉时按本次请求重新指定附加目录，省略或传空数组会清空附加目录。 |
| 配置 | `session/set_config_option` 返回完整选项。提供 `session/set_mode` 和相应通知。已有执行使用启动时的配置，变更从下一轮生效。 |
| 系统指令 | `systemPrompt.mode` 支持 `append` 和 `override`。前者追加文本，后者用非空文本替换节点指令、系统提示及默认模型指令。工具权限、技能和工作区上下文保持生效。加载和恢复时需要重新发送客户端指令。 |
| 交互 | `session/prompt` 支持文本、图片、音频、内嵌文档和资源链接。链接按引用交付，音频按原生附件交付。实际识别能力取决于模型和节点，服务不自动转录。 |
| 流式输出 | 发送文本、可见思考摘要、工具开始与结束、计划和会话状态。仅在上游提供完整计数时返回用量。 |
| 中断 | 支持 `session/cancel` 与针对 prompt 的 `$/cancel_request`。不同会话可以并行。一个会话同时只运行一轮。 |
| 工具与询问 | 本机工具通过 `session/request_permission` 申请单次授权。内置提示与问答直接走交互通道。客户端需声明 `elicitation.form` 才能接收结构化问题。支持文本、勾选、单选和多选，不支持文件上传表单或 URL 授权。 |
| 编辑器能力 | 当客户端声明了相应能力，且节点已启用原生 `read_file`、`write_file` 或 `execute_console_command` 时，提供相应的 `acp_read_text_file`、`acp_write_text_file`、`acp_run_terminal`。这些工具同样经过审批。 |
| MCP | 支持 stdio、HTTP、SSE，按本轮工具配置连接。客户端提供的服务器定义只在连接中使用，恢复时由客户端重新发送。 |
| 扩展 | `session/fork` 支持复制完整会话，`usage` 支持返回令牌统计，两者按 [v1.38.0 实验 Schema](https://github.com/agentclientprotocol/agent-client-protocol/releases/tag/schema-v1.38.0) 实现。AgentPark 支持 `_session/steering` 追加输入，未被当前轮接收时返回 `promptRequired`。 |

请只允许受信任的本地客户端启动该进程。客户端可以浏览本机 Provider 和模型名称、发送指令、指定 MCP 服务器并响应工具审批。工作目录不构成系统沙箱。交互审批会询问用户，画布的 YOLO 会自动允许单次请求。MCP 服务器可能在枚举工具时启动，需先检查可执行程序及其参数。

## 会话数据

会话保存在当前记忆根目录下的 `.acp/<项目摘要>/<会话 ID>/`。每个会话都有独立的执行身份、初始配置、聊天历史、附件和回放日志，应按本地私有数据管理。切换模型会沿用当前会话的历史，若需要隔离请创建新会话。

`session/load` 回放已有消息与工具事件，`session/resume` 只恢复上下文。恢复时必须使用相同的工作目录。`session/close` 会取消未完成的工作并释放本次连接，历史仍可恢复。`session/delete` 采用软删除，从列表隐藏并拒绝再次加载，保留本机数据。删除正在执行的会话前须先结束或关闭它。

## 本地验证

在仓库根目录执行以下测试。端到端测试使用临时配置与本机回环模拟模型，不需要付费模型请求。

```powershell
python -m pytest -q tests/test_acp_agent_configuration.py tests/test_acp_agent_stdio.py tests/test_acp_agent_wire.py tests/test_acp_native_turn.py tests/test_acp_builtin_target.py tests/test_http_transport_boundary.py
```
