# OpenCode CLI Harness

[Harness 合同](harness.md) · [模型设置](settings/models.md#harness) · [开发扩展](development.md)

AgentPark 使用 OpenCode CLI 的 ACP 执行接口，并将智能体选择的 **AgentPark Provider / Model** 绑定到本地 Responses 网关。原生 OpenCode 负责工具、会话和 Agent 模式；当前适配不使用旧文档中的原生免费模型目录选择流程。

## 使用

1. 在 Settings → Harness 检查或安装 OpenCode CLI。
2. 创建 OpenCode 智能体，选择已授权的 Provider 和该 Provider 允许的 Model。
3. 设置工作目录，或使用智能体拥有的隔离工作区。
4. 按需设置 `agent_mode`，例如 `build` 或 `plan`；选择 Provider 支持的 `reasoning_effort`。
5. 验证一次简单对话，再验证一次实际工具读取，检查智能体过程与模型请求。

ACP 内使用 `agentpark/selected` 作为模型路由别名。真实上游模型来自智能体绑定，不能从这个别名推断模型能力、价格或额度。

## 进程与会话

智能体拥有常驻 ACP 子进程。首次消息或预热建立连接，正常完成后保留；手动关闭保留持久化会话，下次执行按智能体 session ID 恢复。相同智能体的生命周期操作串行，同类型智能体分别隔离。

`OPENCODE_DB` 指向智能体会话目录内的 `sessions.db`，`session.json` 保存恢复指针与工作目录。恢复时目录不一致会明确失败，需恢复原目录或按清空智能体记忆流程开始新会话，不能猜测另一个会话继续。

## 模型与执行合同

- `nodes/opencode_node.py` 使用共享 CLI Provider/Model schema，并提供 `agent_mode` 与推理强度。
- `src/harness/adapters/opencode_config.py` 生成智能体进程的 Provider 配置，要求存在明确的 ACP 可选模式与模型项。
- `src/harness/adapters/opencode.py` 协商 ACP v1，要求 session resume / close，选择模式和模型，再发送 prompt。
- `src/harness/adapters/resident.py` 管理配置签名、子进程和网关 lease；上游密钥不写入原生工具配置。
- `src/harness/acp_events.py` 解析文本、思考和工具生命周期，保留实际工具结果。

更改智能体模型或执行选项后，后续执行检查配置签名并按需重建进程；已持久化会话与进程复用是两个生命周期。取消、超时、权限拒绝和协议错误不能当作成功回答。

## 安装与验证

安装、升级和卸载使用共享 Harness 管理流程。当前 npm 包、可执行文件与适配协议以 `src/harness/registry.py` 和实际检查结果为准；模型列表可用不代表原生工具已通过执行验证。

历史实际请求和进程复用结果见 [Provider 验证](validation/harness-provider-2026-10-21.md)与[生命周期验证](validation/harness-process-lifecycle-2026-10-22.md)。这些记录不能代替更新原生执行器后的协议与目标任务验证。
