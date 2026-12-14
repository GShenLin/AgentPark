# Antigravity CLI Harness

[Harness 合同](harness.md) · [模型设置](settings/models.md#harness) · [开发扩展](development.md)

AgentPark 使用 Antigravity CLI 的原生工具与会话，通过常驻 `stream-json` 进程执行任务。**实际模型请求使用智能体选择的 AgentPark Provider / Model**，经本地网关绑定；当前路径不同于旧文档中直接选择 Google 原生模型目录的集成方式。

## 使用

1. 在 Settings → Harness 检查 `agy`。Windows/macOS 支持安装工作区拥有的官方二进制；其他环境按安装器支持情况准备 CLI。
2. 配置并授权智能体需要使用的 AgentPark Provider，选择明确的 Model。
3. 设置工作目录，或使用智能体 `.harness/antigravity/workspace` 隔离目录。
4. 按需配置 `reasoning_effort`、`native_mode` 和 `native_auto_approve`。
5. 先验证对话，再验证实际文件/命令操作，并检查真实上游模型与工具结果。

原生执行器如有额外启动或授权要求，应按实际错误处理；原生登录不替代 Provider 授权。

## 内部模型标识与实际路由

适配器设置 `AGY_LLM_GATEWAY_URL`、临时网关 Key 和协议，并向 CLI 传入当前实现使用的能力配置标识 `gemini-3.8-flash-medium`。该标识用于使原生 CLI 暴露工具 schema；网关把请求绑定到智能体实际选定的模型，包括相关辅助请求。

因此不能把这个字符串当作“本次调用了 Gemini”或某个模型免费可用的证据。应核对智能体 Provider/Model、网关绑定和实际请求记录。实现见 `antigravity_config.py`、`antigravity.py` 与共享 resident adapter。

## 权限与错误

默认遵循原生权限，`native_mode` 支持默认、`plan`、`accept-edits`。允许编辑不自动批准所有终端命令。

智能体的“自动批准所有工具”默认关闭。显式开启后，该智能体进程使用 `--dangerously-skip-permissions`；关闭后下一次执行按配置签名重新准备并恢复原生权限处理，不改全局设置。

后台模式不能交互处理每一种授权或追问。需要交互授权的操作应显示失败；即使进程退出码为零或返回 SUCCESS，也需检查工具失败、流是否完整、模型/会话身份、超时与取消。

## 状态与生命周期

- 智能体进程可以预热并跨轮复用，正常一轮完成后不关闭 stdin。
- `.harness/antigravity/<session>/session.json` 保存智能体恢复指针和工作目录，原生会话内容由执行器管理。
- 手动关闭保留会话，后续执行重建进程并恢复；清空智能体记忆会改变后续会话选择，工作文件与原生登录有独立生命周期。
- 工作目录改变而会话目录不匹配时明确报错，应恢复原目录或开始新会话。
- 配置、取消、进程退出和升级由 `HarnessProcesses` 与适配器共同管理，进程就绪不等于业务任务完成。

## 安装与验证

受管理下载使用项目 HTTP 传输、发布清单、SHA512 和实际可执行版本检查；外部安装升级按检测出的来源执行。卸载只处理允许由平台删除的安装，原生身份与会话数据不等同于软件文件。

历史验证见 [Provider 验证](validation/harness-provider-2026-10-21.md)与[智能体进程生命周期](validation/harness-process-lifecycle-2026-10-22.md)。更新执行器后应重新验证协议身份、拒绝/失败、取消、长输入、关闭重开和真实工具执行。
