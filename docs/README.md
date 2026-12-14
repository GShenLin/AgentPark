# AgentPark 文档

**Programmable Agent Platform · 可编程的 Agent 平台**

[项目介绍](../README.md)说明平台定位。本目录按“理解对象 → 创建 Agent → 定义能力 → 编排执行 → 观察维护 → 扩展实现”组织。第一次使用从[GettingStart](GettingStart.md)开始；已经打开设置页时使用[Settings 手册](settings/README.md)。

## 阅读路线

| 阶段 | 要解决的问题 | 主文档 |
| --- | --- | --- |
| 理解平台 | Provider、运行时、智能体、预设、Graph、Group 如何配合 | [平台概念](platform-concepts.md) |
| 第一次运行 | 安装、启动、授权和一个可检查的小任务 | [GettingStart](GettingStart.md) |
| 定义行为 | 配置模型、角色和任务环境 | [模型](settings/models.md)、[预设与 Companion](settings/presets-companion.md) |
| 组合能力 | 选择工具、Skill、MCP、Plugin 与知识 | [Toolset](settings/toolsets.md)、[Skills](settings/skills.md)、[Knowledge](settings/knowledge.md) |
| 编排执行 | 连线、触发、汇合、协作与事件 | [工作流](workflows.md)、[协作组](agent-groups-guide.md)、[运行事件](settings/events-theme.md) |
| 跨端使用 | 浏览器、小窗、远程执行与同步的区别 | [智能体小窗](node-windows.md)、[设备与同步](settings/connectivity.md) |
| 观察维护 | 状态、日志、检查点和业务验收 | [诊断](settings/diagnostics.md)、[运行状态](runtime-state-machine.md)、[排错](troubleshooting.md) |
| 开发扩展 | 选择扩展点、建立合同并验证 | [开发指南](development.md)、[架构概览](architecture/agentpark-architecture-overview.md) |

## 配置与使用

Settings 索引维护实际入口及保存方式；下面按功能查阅。

| 主题 | 文档 |
| --- | --- |
| 全部设置 | [入口与保存方式](settings/README.md) |
| 模型与运行时 | [Provider / Harness 设置](settings/models.md)、[Provider 配置字段](../config/modelProvider.README.md) |
| 可复用角色 | [智能体预设与 Companion](settings/presets-companion.md) |
| 协作策略 | [Group 设置](settings/groups.md)、[组使用指南](agent-groups-guide.md) |
| 工具与资源 | [Toolset](settings/toolsets.md)、[Skill 管理](settings/skills.md)、[MCP](settings/defaults.md#11-mcp-服务器) |
| 知识与记忆 | [Knowledge](settings/knowledge.md)、[上下文与长期记忆设置](settings/defaults.md) |
| 本地服务 | [服务管理、Strata 与 ComfyUI](settings/local-services.md) |
| 事件与外观 | [运行事件与主题](settings/events-theme.md) |
| 设备 | [连接、远程执行、记忆同步](settings/connectivity.md) |
| 权限与网关 | [设置与请求测试](settings/access-gateway.md) |
| 诊断 | [模型测试、压力监控、统计与维护](settings/diagnostics.md) |

## 技术合同与实现专题

| 领域 | 详细文档 |
| --- | --- |
| 架构与配置 | [架构](architecture/agentpark-architecture-overview.md)、[运行时缓存与存储](agent-runtime-caching-and-storage.md)、[配置合同](config-contract.md)、[状态与恢复](runtime-state-machine.md) |
| 能力与扩展 | [能力系统](capability-system.md)、[Skill / Plugin 编写](skill-plugin-authoring.md)、[Skill 来源与整理](skill-management.md)、[工具提示词](tool-prompts.md)、[工具任务回报](tool-task-reporting.md) |
| Provider | [参数映射](agent-parameter-mapping.md)、[功能矩阵](provider-feature-matrix.md)、[授权](provider-authorization.md)、[HTTP 传输](http-transport.md) |
| Harness | [通用合同](harness.md)、[OpenCode](opencode-harness.md)、[Antigravity](antigravity-harness.md) |
| 知识与记忆 | [Office 解析与统计](knowledge-office.md)、[智能体长期记忆](node-long-term-memory.md) |
| 执行环境 | [命令会话](console-sessions.md)、[Computer Use](computer-use.md)、[本地服务](local-model.md) |
| 媒体与语音 | [图片生成](openai-image-provider.md)、[网关图片](public-gateway-images.md)、[语音截图](voice-screenshot-tools.md)、[语音错误隔离](voice-error-isolation.md) |
| 桌面 | [智能体小窗](node-windows.md)、[托盘](desktop-tray.md)、[标注坐标](desktop-annotation-coordinates.md) |
| 协作 | [定向协作与依赖调度](group-directed-collaboration.md)、[共享对话窗口](conversation-window-unification.md)、[移动组聊](mobile-group-chat.md) |
| 设备与同步 | [P2P 与授权](peer-network.md)、[同步协议](node-sync.md) |
| 运行排错 | [Troubleshooting](troubleshooting.md)、[启动修复](startup-repair.md)、[智能体打开诊断](node-open-diagnostics.md) |

技术专题中的历史“Verification”段落只说明记录时执行过的检查。本文档重整不代表重新执行了所有在线模型、原生运行时、设备和桌面测试。

## 部署与验证记录

- [Linux Remote Worker](../deploy/remote-worker/README-linux.md)：远端文件与命令执行环境。
- [云端前端部署](../deploy/peer-network/README-frontend.md)：页面发布与设备连接入口。
- [Linux 合并验收方法](linux-merge-acceptance.md)：检查步骤与不能保证的范围。
- [历史报告索引](history/README.md)：带日期的实验、修复、事故、发布与验收证据。
- [长期架构提案](long-term-architecture.md)：候选演进边界，不是当前已交付能力清单。

## 文档维护约定

当前行为以主路径源码、schema 和接口合同核对；用户指南优先写可执行的步骤及成功条件。示例 ID、模型、路径需要替换为真实配置，不能把开发机配置写成平台默认值。

变更对象语义、入口或生命周期时同步主文档；历史记录保留原日期和结果，通过链接指向当前用法。新文档应从本索引可达。维护原则与验证步骤见[开发指南](development.md)。
