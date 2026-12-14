# AgentPark 平台架构

[平台概念](../platform-concepts.md) · [开发扩展](../development.md) · [文档索引](../README.md)

本文描述当前仓库的主要职责与调用边界。AgentPark 的产品定位是 **Programmable Agent Platform**：通过配置、指令、画板和代码扩展定义 Agent 系统。功能使用方法见用户指南；候选演进方案见[长期架构](../long-term-architecture.md)。

## 1. 总体分层

```mermaid
flowchart TB
  UI[浏览器工作台 / 移动端 / 节点小窗] --> API[FastAPI 与业务域]
  CLI[CLI 与 Companion 接口] --> APP[应用服务与配置]
  API --> APP
  APP --> GRAPH[Graph 调度与节点队列]
  APP --> GROUP[Group 任务与投递]
  APP --> EVENT[运行事件规则]
  GROUP --> GRAPH
  EVENT --> GRAPH
  GRAPH --> NODE[节点实现]
  NODE --> OWN[自有 Agent 运行时]
  NODE --> HARNESS[原生 Harness 适配]
  OWN --> PROVIDER[Provider 协议与模型服务]
  OWN --> CAP[Tool / Skill / MCP / Plugin]
  APP --> DATA[配置 / 持久化记录 / 内存状态]
```

箭头表示主要依赖关系，不表示所有客户端共享同一个 HTTP 调用入口。CLI 可以直接调用应用和 Agent 能力；Harness 使用自己的推理与工具协议；普通处理节点无需进入模型运行时。

## 2. 入口与装配

| 入口 | 职责 | 源码 |
| --- | --- | --- |
| 服务进程 | 解析启动参数、选择监听地址与启动服务 | [fast_api.py](../../src/fast_api.py) |
| 应用工厂与生命周期 | 创建应用、装配路由、启动/停止后台服务、挂载 WebUI | [facade.py](../../src/web_backend/facade.py) |
| 业务域组合 | 持有图调度、节点、组投递、知识库、连接、设置等服务 | [core.py](../../src/web_backend/core.py) |
| HTTP 路由 | 将 method/path 绑定到业务域处理器 | [route_registry.py](../../src/web_backend/route_registry.py) |
| CLI | chat、doctor、config、capabilities 等命令 | [cli.py](../../src/cli.py) |

启动脚本承担依赖准备、构建和进程管理；应用生命周期负责知识库、组投递、事件、定时与连接服务。启动阶段日志应按具体服务解释，不能把监听成功等价为所有外部能力已就绪。默认端口与环境要求见[GettingStart](../GettingStart.md)，避免在架构文档复制个人配置值。

## 3. 节点与图调度

Graph 保存拓扑与输出路由，节点实例保存自己的配置和历史。节点类型由 Python 实现提供 schema、端口和输入处理；前端消费 schema，不独立定义另一套模型参数合同。

一次典型的图内执行包括：

1. 用户输入、组通知、时间触发或上游输出进入目标节点。
2. 调度层将工作交给节点队列，运行状态存储维护 `pending`、`inflight` 与状态投影。
3. 节点实例执行对应类型的输入处理。自有 Agent、Harness 与普通处理节点走各自路径。
4. 输出记录、实时事件和最终结果供客户端观察，输出路由向下游投递消息。
5. Group 和 Runtime Events 根据自己的合同处理任务动态、通知与后续动作。

主要实现：`graph_runner_runtime.py`、`graph_node_execution.py`、`graph_message_dispatch.py`、`graph_output_routes.py`、`node_instance_queue.py`，均位于 `src/web_backend/`。消息封装见 [message_protocol.py](../../src/message_protocol.py)。节点作者应遵循已有结果与路由结构，不用任意返回值绕过协议。

[工作流指南](../workflows.md)解释端口语义；[运行状态](../runtime-state-machine.md)解释停止和恢复。

## 4. 自有 Agent、Provider 与 Harness

**自有 Agent**：`nodes/agent_node.py` 组织节点配置、历史、工作环境、工具和 Skill，再通过 Provider 工厂与发送入口执行。能力加载与上下文处理分散在明确职责的支持模块中。

**Provider**：管理模型服务协议、消息与工具转换、流式响应、媒体输入输出和错误。应用层使用 `AgentConfig`、`AgentSendContext` 与显式参数映射，协议层负责实际 HTTP 字段。见[参数映射](../agent-parameter-mapping.md)与[功能矩阵](../provider-feature-matrix.md)。

**Harness**：将原生 Agent 执行器接入节点体系，保留其会话、工具、登录与权限语义。平台负责适配、状态和记录，不保证原生执行器具备自有 Agent 的每项 Skill、记忆或事件能力。见[Harness](../harness.md)。

**网络**：项目拥有的 HTTP/HTTPS 请求统一使用 [CurlHttpTransport](../../src/providers/curl_transport.py)。WebSocket/WebRTC、第三方 SDK 内部网络和测试客户端是不同边界。详见 [HTTP 传输](../http-transport.md)。

## 5. 可编程能力与扩展资源

| 层 | 管理内容 | 主要实现 |
| --- | --- | --- |
| 能力发现 | 描述、来源、依赖、版本与诊断 | `src/capabilities/` |
| 工具与集合 | 声明、函数、工具集合、提示词覆盖与执行统计 | `src/tool/`、`functions/` |
| Skill | 指令、资源索引、按需激活与声明脚本 | `nodes/agent_skill*`、`nodes/agent_support/` |
| MCP | 发现、会话装载、调用与生命周期诊断 | `nodes/agent_mcp*`、`src/mcp/` |
| Plugin | 清单、工具、Skill 和 MCP 贡献 | `nodes/agent_plugin*`、`plugins/` |
| Knowledge | 文档解析、索引发布、检索与带出处读取 | `src/knowledge/` |

Toolset 控制已有工具的组成；Python 声明仍控制参数和实现。Skill 先提供目录信息，激活后装载对应内容；资源文件不会因为出现在目录中就自动执行。详见[能力合同](../capability-system.md)、[编写指南](../skill-plugin-authoring.md)与 [Toolset](../settings/toolsets.md)。

## 6. 三种编排边界

| 机制 | 核心数据 | 执行边界 |
| --- | --- | --- |
| Graph 输出路由 | 节点、端口与连接 | 路由上游结果到目标输入 |
| Group 协作 | 成员、组长、任务、依赖、动态与投递 | 默认消息给组长，定向通知负责人，广播需明确选择 |
| Runtime Events | 事件来源、动作、参数、上下文策略、预设 | 编译规则并执行上下文/通知/派发动作 |

Group 设置位于 `config/group.json`；修改协作提示词不改变成员权限、任务依赖和证据校验。运行事件位于 `config/events.json`；按 Profile 派发临时处理节点与普通组内任务属于不同机制。见[Group 设置](../settings/groups.md)和[运行事件](../settings/events-theme.md#runtime-events)。

## 7. 配置、状态和持久化

| 数据 | 所有者与生命周期 |
| --- | --- |
| 平台配置与授权 | `config/` 管理设置，`.auth/` 管理本机授权和身份；不把授权当作可分享模板 |
| 预设 | `agent/` 保存可复用配置；普通实例创建后独立 |
| Graph / Node 配置 | 活动记忆根目录下持久化；节点写入遵循 NodeConfigService |
| 运行状态 | RuntimeStateMemoryStore 中的进程内投影，包含队列、当前工作与实时状态 |
| 对话和审计 | 节点/Graph 中的追加记录与相关文件；用于追溯，不等于完整执行快照 |
| 长期记忆 | 后台提取与合成的派生数据及其来源 |
| 受管理重启检查点 | 单独捕获符合条件的执行状态，启动后按恢复合同重新入队 |
| Harness 会话 | 节点 `.harness/` 和各原生运行时的数据；恢复能力依适配器 |

配置 API 可以返回磁盘配置与内存状态的合并视图，因此 API 中出现 `state` 不表示它持久化在 `config.json`。源码依据：[NodeConfigService](../../src/web_backend/node_config_service.py)、[RuntimeStateMemoryStore](../../src/web_backend/runtime_state_memory_store.py)、[RestartRecoveryCoordinator](../../src/web_backend/restart_recovery.py)。

## 8. 客户端与跨设备

WebUI 使用 Vue 3 / TypeScript / Vite，桌面、移动和节点小窗共用聊天、输入与部分状态组件。`NodeWindowWorkspace.vue` 提供独立页面，Electron 宿主管理窗口与受限 IPC，模型执行仍由后端承担。

浏览器请求通过 API 层和所选连接访问目标后端；图事件、节点输出与本地界面状态保持各自职责。前端代码不能依据一个旧本地缓存推断服务端完成状态。

设备互联、远程工作区工具和节点同步分别解决连接授权、任务执行位置和持久化内容传递。云端页面不会把设备后端的执行自动迁移到云端。[连接与同步手册](../settings/connectivity.md)提供操作路径，[P2P](../peer-network.md)与[同步协议](../node-sync.md)提供合同。

## 9. 扩展与验证原则

新增能力先确定所有者、输入输出、错误、权限和生命周期，再选择已有扩展点。schema 校验、协议转换和业务执行分别放在对应层。不要把更多逻辑不断放进中心聚合器，或添加没有独立职责的转发层。

验证按层区分：配置/schema → 节点与协议测试 → 前端构建 → 实际服务/目标应用验证。一个模型或运行时的通过记录不能代表其他模型、设备和权限组合。具体检查入口见[开发指南](../development.md)。
