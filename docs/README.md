# AgentPark 文档索引

**Programmable Agent Platform · 可编程的多智能体协作平台**

[中文介绍](../README.zh.md) · [English README](../README.md) · [快速开始](GettingStart.md) · [Settings 手册](settings/README.md)

<p align="center">
  <img src="assets/architecture-overview.png" alt="AgentPark 平台架构总览" width="100%" />
</p>

本目录按「理解对象 → 启动运行 → 定义能力 → 编排协作 → 跨端与互联 → 观察维护 → 开发扩展」组织。首次使用请从 [GettingStart](GettingStart.md) 开始；已经打开设置页时直接查阅 [Settings 手册](settings/README.md)。

## 阅读路线

| 阶段 | 要解决的问题 | 主文档 |
| --- | --- | --- |
| 理解平台 | Provider、运行时 / Harness / ACP、智能体、多会话、预设、Graph、Group 如何配合 | [平台概念](platform-concepts.md) |
| 第一次运行 | 安装、启动、配置模型、第一个智能体对话与 Git / 知识库体验 | [GettingStart](GettingStart.md) |
| 定义行为 | 模型提供商、OAuth / 原生 CLI 账号、10 个 Harness 与 11 个 ACP 目标 | [模型与 Harness](settings/models.md)、[Harness 与 ACP 合同](harness.md)、[预设与 Companion](settings/presets-companion.md) |
| 组合能力 | Toolset、Skill、MCP、Plugin、本地知识库与 Git 工作区 | [Toolset](settings/toolsets.md)、[Skills](settings/skills.md)、[Knowledge](settings/knowledge.md) |
| 编排执行 | 画板连线、定时任务、协作组与运行事件 | [工作流与事件](workflows.md)、[协作组指南](agent-groups-guide.md)、[运行事件与偏好](settings/events-theme.md) |
| 跨端与互联 | Android 独立节点、Windows 小窗、个人账号、设备消息、远程执行与同步 | [Android 客户端](android.md)、[独立小窗](node-windows.md)、[个人账号](personal-accounts.md)、[设备消息](device-chat.md)、[设备互联与同步](settings/connectivity.md) |
| 观察维护 | 503 过载恢复、诊断审计、Windows 一键更新与排错 | [诊断与维护](settings/diagnostics.md)、[运行状态与恢复](runtime-state-machine.md)、[Windows 更新](windows-update.md)、[排错指南](troubleshooting.md) |
| 开发扩展 | 选择扩展点、建立数据合同并验证 | [开发与扩展](development.md)、[架构概览](architecture/agentpark-architecture-overview.md) |

## 配置与使用手册（Settings）

[Settings 索引](settings/README.md) 维护当前工作台头像菜单、左侧目录与系统设置侧栏的完整入口及保存方式；也可按主题直达：

| 主题 | 文档 |
| --- | --- |
| 全部设置入口与保存方式 | [Settings 使用手册](settings/README.md) |
| 模型提供商、原生 CLI 账号与 Harness | [模型与 Harness 设置](settings/models.md)、[Provider 字段参考](../config/modelProvider.README.md) |
| 专家预设与 Companion | [智能体预设与 Companion](settings/presets-companion.md) |
| 协作组策略与提示词 | [Group 设置](settings/groups.md)、[协作组使用指南](agent-groups-guide.md) |
| 工具、技能与 MCP | [Toolset](settings/toolsets.md)、[Skill 管理](settings/skills.md)、[默认设置与 MCP](settings/defaults.md#mcp-服务器) |
| 知识库、上下文压缩与长期记忆 | [Knowledge 知识库](settings/knowledge.md)、[上下文压缩与长期记忆](settings/defaults.md#当前对话上下文) |
| 本地服务管理 | [本地服务、Strata 与 ComfyUI](settings/local-services.md) |
| 运行事件、界面偏好与皮肤主题 | [运行事件、偏好与主题](settings/events-theme.md) |
| 设备互联、远程执行与记忆同步 | [设备互联与同步](settings/connectivity.md) |
| 权限、公共模型网关、503 备用出口与账单 | [权限与公共网关](settings/access-gateway.md) |
| 提供商测试、压力监控、全链路审计与维护 | [诊断与维护](settings/diagnostics.md) |

## 技术合同与实现专题

| 领域 | 详细文档 |
| --- | --- |
| 架构与配置 | [架构概览](architecture/agentpark-architecture-overview.md)、[运行时缓存与存储](agent-runtime-caching-and-storage.md)、[配置合同](config-contract.md)、[运行状态与恢复](runtime-state-machine.md)、[开源鸣谢与架构借鉴](ACKNOWLEDGMENTS.zh.md) |
| 能力与扩展 | [能力系统](capability-system.md)、[Skill / Plugin 编写指南](skill-plugin-authoring.md)、[Skill 来源与整理](skill-management.md)、[工具提示词](tool-prompts.md)、[工具任务回报](tool-task-reporting.md) |
| 模型提供商 | [参数映射](agent-parameter-mapping.md)、[功能矩阵](provider-feature-matrix.md)、[授权体系](provider-authorization.md)、[HTTP 传输边界](http-transport.md) |
| Harness 与 ACP | [Harness 与 ACP 技术指南](harness.md)、[OpenCode 适配](opencode-harness.md)、[Antigravity 适配](antigravity-harness.md) |
| 知识与记忆 | [Office 解析与统计合同](knowledge-office.md)、[智能体长期记忆](node-long-term-memory.md)、[对话压缩](context-compaction.md)、[对话记忆导入](conversation-memory-import.md) |
| 执行环境 | [命令会话](console-sessions.md)、[Computer Use](computer-use.md)、[本地服务](local-model.md)、[文件引用](file-mentions.md) |
| 媒体与语音 | [OpenAI 图片生成](openai-image-provider.md)、[网关图片协议](public-gateway-images.md)、[语音截图工具](voice-screenshot-tools.md)、[语音错误隔离](voice-error-isolation.md) |
| 桌面与移动端 | [Android 独立客户端](android.md)、[Windows 独立小窗](node-windows.md)、[系统托盘](desktop-tray.md)、[Windows 便携版更新](windows-update.md)、[标注坐标](desktop-annotation-coordinates.md) |
| 协作与通信 | [定向协作与依赖调度](group-directed-collaboration.md)、[共享对话窗口](conversation-window-unification.md)、[移动组聊](mobile-group-chat.md)、[设备消息（Device Chat）](device-chat.md) |
| 账号、P2P 与同步 | [个人账号与登录](personal-accounts.md)、[P2P 互联与 503 备用出口](peer-network.md)、[远端信任验证](remote-portable-trust.md)、[记忆同步协议](node-sync.md) |
| 运行排错 | [Troubleshooting](troubleshooting.md)、[启动修复](startup-repair.md)、[智能体打开诊断](node-open-diagnostics.md) |

> 技术专题中带有历史日期的「Verification」段落仅说明记录当时执行过的验证，不代表本次文档翻新重新执行了所有在线模型与真机测试。

## 部署与验证记录

- [Linux Remote Worker 部署](../deploy/remote-worker/README-linux.md)：为 `LinkToRemote` 提供远端文件、命令与 Git 工作区执行环境。
- [云端前端部署](../deploy/peer-network/README-frontend.md)：设备中心静态页面与连接入口发布。
- [Linux 合并验收方法](linux-merge-acceptance.md)：Linux 环境的检查步骤与边界。
- [历史报告索引](history/README.md)：带日期的实验、修复、事故、发布与验收记录。
- [长期架构提案](long-term-architecture.md)：候选演进方向，不等同于当前已交付能力。

## 文档维护约定

- 当前能力以仓库主路径源码、schema 和接口合同为准；操作指南优先给出可执行步骤与可验证的成功条件。
- 统一使用 `智能体`、`模型提供商` 及当前工作台中文入口名称；文档中不写入私有服务器真实 IP 或本机凭据（示例地址统一使用 `203.0.113.10`）。
- 变更核心对象语义、界面入口或生命周期时同步更新主文档；详细规范见 [开发与扩展指南](development.md)。
