# AgentPark 开发计划｜Codex 运行时与多智能体协作

核对日期 2026-12-22。AgentPark 基线为 `60d34e85` 加当前工作区，Codex 对照 [3ce49efb21 → b8f3e6d9ac](https://github.com/openai/codex/compare/3ce49efb21...b8f3e6d9ac) 的 569 个提交。文中 PR 编号指 openai/codex，上游链接固定到本次拉取版本。

**首批目标** 在节点上看清实际执行程序、模型与权限。断开再进入运行中的会话时，用户能看到已经产生的消息和工具输出，同一任务不会被再次提交。

## 范围与顺序

| 优先级 | 工作项 | 依赖与顺序 | 验收出口 |
| --- | --- | --- | --- |
| P0 | A0–A2、A4 运行时与模型 | 先隔离命令解析测试，再接入能力探测 | 显式模型不被替换，自定义 Provider 能用，配置与实际请求可对照 |
| P0 | B1–B2 恢复、D2.1 请求分发、D4 管道 | 先验证进程和连接，再测回合接管 | 断线不重发，等待用户不阻塞其他响应，非法诊断字节不打断读取 |
| P1 | B3–B4、C、D1、D2.2–D2.3、D3、E | 分叉与分页复用 B1。先统一任务标识，再接入持续任务及审批 | 跨重启可核对执行状态，等待不空转，隔离审查不越权 |
| P1 | F、G、H、I4 | 工具和上下文共用授权视图，远端任务复用 D1 | 撤权即时生效，长命令不阻塞查询，大对象按需加载 |
| P2 | A3、A5、I1–I3、J、K | 试用与账号切换依赖 A1，工作台复用 B | 账号不串用，升级可恢复，跨端行为一致 |

**如何使用** 方框对应待交付的增量。每节先说明已核对的实现，再列开发动作和验收条件。优先级按上表执行，保留原任务编号方便追踪。源码存在、已安装程序支持、当前账号可用分别核实。本轮检查了本地源码、协议、CLI 和测试，未调用付费模型或远程设备。

## A · 运行时能力与模型选择

**现状** [节点适配器](src/harness/adapters/codex.py#L51) 解析 Provider 绑定，再由 [SessionManager](nodes/codex_node/runtime/session_manager.py#L162) 注册网关并启动 Codex。以下三个值可能不同，诊断时要逐一核对。

| 环节 | 现有行为 | 验证位置 |
| --- | --- | --- |
| 用户与 Provider 绑定 | 校验所选模型是否在 Provider 允许范围内，也支持当轮已核实的发现结果 | [ProviderBinding](src/harness/provider_binding.py)、[模型校验](src/provider_models.py#L48) |
| Codex 运行时 | 分页查询 `model/list`，按 ID 或名称匹配。未命中时选择唯一的目录默认模型作为 `runtime_model`，记录 `catalog_default`，并检查该运行时的 effort | [目录解析](nodes/codex_node/runtime/model_catalog.py#L30)、[自定义模型测试](tests/test_codex_model_catalog.py#L43) |
| 上游请求 | 网关按注册的绑定重写请求体中的模型。网关事件中的 `requested_model` 指 Codex 发来的模型，`provider_model` 才是转发值 | [网关转发](src/harness/responses_gateway.py#L272)、[请求体断言](tests/test_codex_provider_gateway.py#L90) |

- [x] **A0 统一启动与历史读取的命令选择** [解析器](src/harness/install_manager.py#L82) 依次使用显式非默认命令、托管安装、PATH 裸命令。托管安装存在但启动器损坏时报告错误。[会话服务](src/web_backend/cli_session_runtime.py#L291) 构造目标时也为其他节点解析 Codex，已改为按 `session_kind` 限定。已用独立夹具覆盖三种来源、非 Codex 节点与历史投影/HTTP 断言，全绿通过。

- [ ] **A1.1 运行时清单** 在[可执行文件解析](src/harness/codex_executable.py)与实际启动点记录去敏后的路径、版本、协议、账号标识、Provider、目录来源和更新时间。诊断页展示来源并允许刷新。验证独立 CLI、托管 Codex、ACP 实际子进程，避免用 PATH 版本代替节点版本。
- [ ] **A1.2 能力探测** 已在 [capabilities.py](nodes/codex_node/runtime/capabilities.py) 实现分页 `experimentalFeature/list`（兼容 `compact` 返回的 `states` 与 `data`、按运行时/工作区/`threadId`/`names` 隔离缓存并防失效后回填），并在 [SessionManager](nodes/codex_node/runtime/session_manager.py) 暴露 `inspect_capabilities` / `invalidate_capabilities` 可调用接口；尚未接入业务主路径、宿主诊断页及策略/受众联动。参考 #68404、#68422、#68431、#68436、#68467。
- [ ] **A2.1 保留自定义模型映射** 分别展示用户所选、Codex 运行时、网关实际转发模型及选择原因。自定义 Provider 支持指定运行时映射，现有唯一默认映射须可见、可改。仅凭 Codex 目录未命中不能拒绝合法的私有模型。原生模型不可用、映射歧义、违反 Provider 授权时明确报告，不能暗换用户选定的服务端模型。验收覆盖精确命中、私有模型映射、无默认、多默认、撤权，以及同一运行时切换不同 Provider。
- [ ] **A2.2 动态推理等级** [配置校验](nodes/codex_node/config.py#L43)与[表单选项](nodes/codex_node/contract.py#L51)当前固定六档，默认 high，缺少 max 和 persistent。联查[运行时目录](nodes/codex_node/runtime/model_catalog.py#L96)和 [Provider 能力矩阵](src/provider_feature_matrix.py)。当前 SessionManager 注册网关时只传模型，effort 传给 App Server。分别验证所选模式、运行时解释和实际请求值，不能把菜单值原样强塞给 Provider。覆盖旧模型 minimal、新等级、账号切换及不支持时的明确报错。
  - [ ] 用[上游 Astra 目录](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/models-manager/models.json)作测试数据。gpt-6.3-astra 列出 low、medium、high、xhigh、max、ultra、persistent，默认 low，multi_agent_reasoning_effort 为 xhigh。窗口 272000、最大 872000，列出 priority/Fast 和文本、图片、音频。验证该版本 Bedrock、Vertex 过滤 persistent 与音频，Vertex 还过滤 Fast，实际以端点能力为准。参考 #67276、#67984。
  - [ ] 验证 [Codex 请求转换](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/core/src/client_tests.rs#L1494)。该版本 Persistent 请求可使用 `disabled`，Ultra 也可能转换。按[线程协议](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L125)，主动多智能体行为由 Ultra 控制，旧 `multiAgentMode` 被忽略。`personality` 的 friendly、pragmatic 已不再选择风格。
- [ ] **A2.3 搜索配置** 现有 `web_search` 支持 disabled、cached、live。按运行时能力增加 indexed，另行处理实验性 [useSearchMcp](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L66) 路由偏好。验证省略、显式选择、Apps 不可用及受管策略要求原生搜索时的实际路径。参考 #66907、#68944。
- [ ] **A3.1 仅本会话试用模型** 区分新建 Agent 默认值、节点配置和会话覆盖。切换前核实模型、effort、服务等级。退出试用恢复原值。共享专家 Profile 保留接收者本地 Provider。验证不影响其他会话或新建默认值。参考 #67370。
- [ ] **A3.2 受控重试** 仅评估上游明确提供且用户授权的一次性切换机制。限纯文本、匹配的终止错误、明确的服务端提示、目标可用且执行尚未开始。条件不明就保留原错误，禁止自行推断替代模型。重试期间暂缓 steer，保持权限和默认配置。原响应的用量只记录一次，另列重试消耗，计费以服务方实际返回为准。参考 #67975、#69251。
- [ ] **A4 调用参数矩阵** 在配置契约、启动参数构建及桌面和移动端表单中分别标注支持范围。对 App Server 使用其原生字段，对直接 CLI 调用才生成命令行选项。验证新建、resume、fork、review、远程和云端的合法组合与错误消息。
  - [ ] 推理与输出支持 `--effort`、`--verbosity`、`--reasoning-summary`。摘要仅展示运行时公开输出。参考 #68370、#68374、#68378。
  - [ ] 子智能体支持 `--subagents`、`--no-subagents`，上游仅用于新建本地 exec。分开控制 AgentPark 组员和 Codex 内部子代理，显示实际层级、并发与费用归属。参考 #68365、#69799。
  - [ ] 服务与工具支持 `--service-tier`、`--web-search`（含 `disabled/cached/indexed/live`）、`--approvals-reviewer`。复用已有搜索配置，避免生成互相冲突的参数。参考 #68914、#68944、#68935。
  - [ ] App Server 启动支持 `--forced-login-method`、`--log-dir`，区分进程级与会话级变更，明确何时需重启。参考 #68696、#67980。
- [ ] **A5.1 账号边界** 分开显示 AgentPark 用户、Provider 凭据、Codex 受管理登录及当前 ChatGPT 工作区。复用[账号存储](src/provider_auth/codex_accounts.py#L92)和[凭据同步](src/provider_auth/codex_credential_sync.py)，刷新只更新匹配账号。切换联动 A1、J5，验证两个账号同时使用时不会串写凭据、配额或历史。
- [ ] **A5.2 受管理登录** 按[上游账号协议](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/app-server/README.md#L1279)验证 experimentalApi、客户端策略与认证类型。`accountSession/list` 列登录，`add` 关联 loginId 与完成事件，仅能新增第二个受管理登录且不会自动切换。API Key、外部认证、未登录不提供该入口。这个数量限制仅属于该版本的 Codex 托管登录。参考 #67029。
- [ ] **A5.3 工作区与退出** `accountSession/switch` 当前只支持活动登录内部切换工作区。切换前列出受影响线程，处理 thread/closed、account/updated、SSO 取消和失败恢复。同工作区不打断任务。普通 `account/logout` 会退出所有 Codex 登录，界面独立标明影响范围，不联动删除 AgentPark 的其他凭据。

## B · 正在执行的会话恢复与分叉

**现状** [ServerProcess](nodes/codex_node/runtime/server_process.py#L20) 启动本地 stdio 子进程。[客户端](nodes/codex_node/runtime/app_server_client.py#L135) 能 start、resume、fork、list、read，但启动和恢复只返回线程 ID。[执行入口](nodes/codex_node/runtime/active_turn.py#L10) 先发 `turn/start`，[事件收集器](nodes/codex_node/runtime/turn_collector.py#L18) 再按本次回合和关联回合过滤。只补前端消息会漏掉旧回合事件。

- [ ] **B1.1 恢复快照** 保留 [thread/resume 响应](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L507) 中的线程、已返回轮次、实际模型、工作区、审批及沙箱配置（已在 [thread_params.py](nodes/codex_node/runtime/thread_params.py) 区分 requested/effective、保留 null 与结构化审批并校验 resume ID；待补前端分页摘要合流）。
- [ ] **B1.2 接管仍在执行的回合** 从已确认的活动回合恢复收集器和订阅，关联原 rootTurnId、子代理续轮与中途输入（已在 [active_turn.py](nodes/codex_node/runtime/active_turn.py) 与 [session_manager.py](nodes/codex_node/runtime/session_manager.py) 实现 `reattach_active_turn` 与重启恢复 `reconcile_restart_recovery` 禁止自动重发；待补跨重启真实进程持久化 ID 端到端实测）。
- [ ] **B1.3 消息和工具重放** [LiveBridge](nodes/codex_node/runtime/live_bridge.py#L175) 已通过 [replay_state.py](nodes/codex_node/runtime/replay_state.py) 合并 `item/started` 预累积文本与 20000 字符截断命令尾段、按 item ID 终态封存防重（待补独立实例断线重连端到端合流实测）。参考 #67320。
- [ ] **B1.4 多端验收** 复用[事件存储](src/node_storage/runtime_event_store.py)、[会话更新](webui/src/composables/useNodeSessionUpdates.ts)与本地事件序号。在工具执行中刷新 WebUI、切换手机和桌面、断开再接入。验证只有一张工具卡、消息顺序一致，重放不触发工具调用。
- [ ] **B2 区分断线与进程退出** 已在 [thread_state.py](nodes/codex_node/runtime/thread_state.py)、[active_turn.py](nodes/codex_node/runtime/active_turn.py)、[session_manager.py](nodes/codex_node/runtime/session_manager.py)、[restart_pending_messages.py](src/web_backend/restart_pending_messages.py)、[restart_recovery.py](src/web_backend/restart_recovery.py)、[turn_executor.py](src/web_backend/node_execution/turn_executor.py) 与 [post_execution.py](src/web_backend/node_execution/post_execution.py) 实现 Codex 原生 `thread_id`/`turn_id`/`trace_id` 确认后绑定（`turn/steer` 确认或新 `turn/start` 后才更新）、严格非空匹配、延后至回复落盘确认后才清理检查点与活跃 ID、任意执行/落盘失败或取消按 `(restart_id, session_id)` 隔离保留至 `needs_verification`（含归档中断幂等修复与 `node_type_id` 校验）；待补真实独立进程跨重启与多端演练。
- [ ] **B3.1 分叉历史** [复制逻辑](src/web_backend/node_session_copy.py#L78) 通过临时客户端创建分叉、保存新线程 ID 后关闭客户端。[fork_thread](nodes/codex_node/runtime/app_server_client.py#L144) 的 `excludeTurns=true` 仅省略响应中的轮次，保留该优化并依据[分叉契约](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L727)分页读取。用含图片和长命令的历史比较父子线程、分叉点、独立后续消息和回退后的元数据。分别验证完整复制与截断分支、云端与本地同名会话。参考 #69107、#69503。
- [ ] **B3.2 分叉权限** 保留当前历史复制客户端的只读策略，测试其对后续恢复的实际影响。同节点核对父会话工作区及目标授权，跨节点、跨设备和审查场景按目标重新核实权限、路径与附件访问。测试只读目标不会因复制得到写权限，原会话不受影响。参考 #67512、#67519。
- [ ] **B3.3 消息来源** 对接 [turn/start.toolOutput.kind](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/app-server/README.md#L79)。delegation 和 automation 的 output 必须是字符串，toolResult 可以是内容数组。读取历史项的 `isSteer` 识别中途送达。验证组员回传、定时消息、普通工具及带图用户输入不会混为一类。参考 #67995、#68719、#68872。
- [ ] **B4 分页与增量同步** 验证 `thread/turns/list`（`itemsView=summary`）、`thread/metadata/list`、item revision、按 ID 读取、延迟加载大输出和图片、托管 MCP 工具卡、交互 UI 指引、渲染格式标记及结构化输出状态。未知可选字段不破坏已有消息。实验字段先核对实际线上序列化。参考 #66924、#66947、#67260、#67279、#69508、#69525、#69534。

## P1 · C 持续目标与多智能体协作

**现状** [任务方向存储](src/task_direction/task_direction_store.py) 已有 revision 冲突检查及完成操作。[运行事件](src/runtime_events/event_engine.py)、[定时任务](src/cron/schedule.py)、[组内委派](src/agent_groups/delegation.py)、[中途输入](nodes/codex_node/runtime/active_turn.py) 可复用。上游 Persistent 属于模型推理模式，任务持久化、重启和事件订阅仍由宿主管理。

- [ ] **C1 执行模式** 提供普通、目标、持续、事件驱动、定时入口。明确“何时唤醒”和“使用何种推理等级”两个设置，避免重复调度。支持 /persistent、/goal 等价操作，模型不支持时列出可选模型，退出恢复先前 effort，侧聊不继承持续推理。旧目标恢复和分叉保留原语义。参考 #67312–#67315、#67983。
- [ ] **C2 目标生命周期** 持久化目标、完成证据、负责人、运行标识、进度、预算、最近检查点和下一唤醒条件。区分运行、等待事件、等待用户、暂停、完成、失败、取消。支持编辑、清除、暂停、恢复与运行中追加指令。显示实际耗时、已用与剩余成本，未知费用显示未知。预算由用户或已有策略设置。参考 #68698、#68967。
- [ ] **C3 事件驱动监督** 复用 [组任务通知](src/agent_groups/task_notifications.py) 与 [协助回执](src/agent_groups/delegation_help.py)。按组、任务、目标会话订阅成员完成、失败、代码修改或指定事件。多组成员按派发关系回传，去重并防互相触发循环。等待期间不循环调用模型。测试组长离线、组员重启、同一事件重复送达。
- [ ] **C4 可复现实验** 用模拟长任务验证“领取目标 → 派发 → 等待 → 中途调整 → 重连 → 回传证据 → 结束”。记录重复执行次数、空转模型调用、恢复耗时、终止后残留进程。用 ComputerUse 作为跨应用验收场景，通用运行时不写入具体游戏、按键或攻略。

## D · MCP 异步任务与 Windows 通信

**现状** [ToolTaskRegistry](src/tool/tool_tasks.py) 已支持进程内后台任务、等待和完成回调，[MCP 桥](src/mcp/stdio_bridge.py) 转发 JSON-RPC。当前检查的 MCP 路径未见完整 tasks/get、tasks/update 协商链。远端已有 [执行、等待和取消](src/remote_workspace/execution.py)，应共享任务标识和状态定义。

- [ ] **D1 统一任务契约** 已新建 [task_contract.py](src/tool/task_contract.py) 定义 `UnifiedTaskMetadata` 并接入 [ToolTask](src/tool/tool_tasks.py)（区分 `local_thread` 不可跨重启、状态版本随迁移递增；待补持久化任务元数据存储与重启核对）。
- [ ] **D2.1 非阻塞服务端请求** 已在 [server_requests.py](nodes/codex_node/runtime/server_requests.py) 与 [app_server_client.py](nodes/codex_node/runtime/app_server_client.py) 实现执行前原子占位防重（含 `approvalId` 与 `(generation, request_id)`）、锁外回收防死锁、fail-closed 审批与 `availableDecisions` 校验（待补真实跨端 WebUI 抢答与断连重连端到端演练）。
- [ ] **D2.2 MCP Tasks 协商** 已拆分为 [mcp_task_protocol.py](src/mcp/mcp_task_protocol.py)、[mcp_task_input.py](src/mcp/mcp_task_input.py) 与 [mcp_tasks.py](src/mcp/mcp_tasks.py) 并接入 [agent_mcp_runtime.py](nodes/agent_mcp_runtime.py) 与 [agent_mcp_results.py](nodes/agent_mcp_results.py)：按 initialize 子能力（`requests.tools.call`、`cancel`、`execution.taskSupport`）区分 MRTR 与 SDK 1.28.0 通道；SDK 终态经 `mcp.types.CallToolResult` 校验并强制核验 `_meta["io.modelcontextprotocol/related-task"]`，MRTR 强制校验对象 `result`（保留 5 种合法空回执）；支持初始化阶段与存活会话内 `tasks/cancel` 取消（均已补真实 stdio 子进程验证），并提供基于可信 `AgentRuntimeContext` 的 fail-closed WebUI 输入桥（含 `method` 与受支持 `requestedSchema` 约束校验及 SDK `elicitation_callback`）；待补 MRTR `server/discover` 与 AgentPark 服务端暴露 Tasks。参考 #68372。
- [ ] **D2.3 实时进度** 已在 [replay_state.py](nodes/codex_node/runtime/replay_state.py) 与 [LiveBridge](nodes/codex_node/runtime/live_bridge.py) 对齐上游 `v2/mcp.rs` 的 `item/mcpToolCall/progress` 契约并实现终态清理与可选合并缓冲方法（待接生产慢消费合流、OAuth 回环回调与前端进度卡联动）。参考 #68335、#68346、#68972。
- [ ] **D3 混合结果** 在显式启用及能力匹配时保留文本、结构化结果、图片、资源引用的顺序与类型，接入 H 的附件按需读取。验证大结果与失败详情可回看。参考 #68392。
- [x] **D4.1 区分协议流与诊断流（Codex + ACP 同步修复）** 已将 [ServerProcess](nodes/codex_node/runtime/server_process.py) 与 [JsonlProcess](src/harness/jsonl_process.py) 改为带缓冲（`bufsize=-1`）二进制管道：stdin/stdout 保持严格 UTF-8 与 JSON-RPC 校验，stderr 独立 `errors="replace"` 容错解码，stdout 异常退出时及时向活动回合传播失败不再永等。参考 #69833。
- [ ] **D4.2 Windows 管道** 分开验证 Codex 启动 MCP 子进程、AgentPark 与 App Server 的 stdio、AgentPark 自身 MCP 桥。核查实际版本是否包含 #69874 的先连接再注册修复。重复冷启动并覆盖中文路径、表情、并发和取消，检查首包、ERROR_PIPE_LISTENING、残留进程及可定位的退出原因。

## P1 · E 专家隔离与持续审批

**现状** [节点适配器](src/harness/adapters/codex.py#L51) 按角色设置沙箱并注入 MCP。[启动参数](nodes/codex_node/runtime/app_server_client.py#L123) 指定 `approvalPolicy=never`。[服务端请求处理器](nodes/codex_node/runtime/app_server_client.py#L285) 拒绝命令、文件变更和 elicitation，权限申请返回本轮空权限，未知方法返回 -32601。另有[工具过滤](src/tool/access_filter.py)和 [ACP 权限入口](src/harness/acp_permission.py)。先实现 D2.1，保留现有显式授权。

- [ ] **E1.1 一次性隔离审查** 按[隔离契约](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/app-server/README.md#L456)新建线程，传 `isolatedDynamicTools=true`、`ephemeral=true`、`environments=[]`、明确的 baseInstructions 与 developerInstructions，仅提供获授权的独立动态函数，省略 capability roots。通过 D2.1 路由工具。响应未确认隔离时停止并说明原因，不投递审查材料。每次审查用新线程和 `turn/start`，验证拒绝 `review/start` 与 `thread/resume`。参考 #67278、#67966、#67973。
- [ ] **E1.2 项目信任** 对需要避免隐式信任的目录，验证 `disableImplicitProjectTrust` 生效及启动被拒时的提示。用带标记的本地指令、MCP、环境、历史与记忆验证隔离。检查受管理 Hooks，仍独立校验文件权限。参考 #69726。
- [ ] **E2 审批选择与提权重审** 分开配置沙箱、审批触发条件和审核者。仅为支持的 Provider、端点、权限与组织策略提供 Guardian，展示实际来源。客户端收到的人工审批经 D2.1 处理。保留显式 never 语义。请求在沙箱外重试时核对独立 approval ID 与新授权范围，旧批准不可复用。测试人工、自动、拒绝、不可用、超时和回放。参考 #67933、#68884、#69811。
- [ ] **E3 持续审查** 将长期状态放在宿主的审查事件收件箱，保留待处理事件与已处理位置，按权限回放。对照上游 shadow_variant_split 的 dedicated_turn 与 persistent，验证压缩和重启后的连续性。E1 临时线程不可恢复。先做只记录建议的影子审查，比较误报、延迟、费用和人工结论，再决定是否参与审批。参考 #68691–#68695、#69245、#69790、#69797。
- [ ] **E4 跨平台沙箱与网络策略边界** 核对 Windows 离线沙箱 WFP loopback 拦截（禁 `allow_local_binding` 时阻止绕过 Defender 访问本机未放行端口）、Linux 移除废弃 Landlock 统一至 bubblewrap（含 FD 固定 bind mount 与符号链接防绕过，确认 AgentPark 未依赖旧 Landlock 行为）以及浏览器网络沙箱绕过策略配置需求。参考 #68036、#68058、#68345、#69225、#69252、#69839。

## P1 · F 动态工具、技能与插件

**现状** [动态注册](src/tool/dynamic_registry.py)、[MCP 列表缓存](src/mcp/tool_list_cache.py)、[技能目录](src/skills/catalog.py)、[插件注册](src/harness/plugins/registry.py) 已存在。缓存失效、目录变化和模型真正看到的声明需分别验证。

- [ ] **F1 工具目录增量** 为当前授权视图生成版本和差异，支持新增、替换、删除及未变化命名空间引用。能力匹配时保持 exec 声明稳定，只发送变化。权限撤销即时生效。对比完整及增量请求的字节、Token、首响应时间和实际缓存命中。参考 #68665、#69224。
- [ ] **F2 MCP 与技能刷新** 按本轮需要延迟预热。技能支持精确名称读取未列出的已授权条目。缓存清除后旧扫描不得回填。加入 MCP 登录服务名补全及错误定位。测试更换账号、重名、撤权和并发刷新。参考 #68274、#68276、#67641、#69866。
- [ ] **F3 远程插件一致性** 在已注册执行器上按需对账版本、摘要、来源与依赖。采用暂存校验再激活、可调并行下载，失败保留已验证版本并显示差异。云端提示按实际能力解析内置技能。参考 #69031、#69202、#69268、#69303、#67294。

## P1 · G 远程执行与环境寻址

**现状** [远程工作区执行](src/remote_workspace/execution.py) 已用 create_task 和 to_thread，支持重复任务拒绝、wait 和 cancel。不能据此推断同一连接从客户端到设备全程并发。另有 [Worker 协议](src/remote_worker/protocol.py) 和 [远程 ACP](src/harness/acp_remote_host.py)。

- [ ] **G1 同连接并发验证与调度** 同时发长命令、读日志、查状态和取消。记录排队及执行时间，确认短查询可先返回。按请求 ID 分流，键鼠、前台窗口与冲突写操作按资源协调，不引入设备级全局串行锁。参考 #67263。
- [ ] **G2 环境文件标识** 文件查看、改动、重命名两端和子代理媒体都携带环境身份，支持 env:// 与原执行器读取。验证两设备同路径、跨端预览和权限撤销，不将远程路径误作本地路径。参考 #68671、#69076、#68111。
- [ ] **G3 会话恢复** 远程连接过期时刷新连接信息，核实原任务归属再接续。重新挂接触发扩展生命周期事件。验证连接重建不二次启动命令。参考 #69026、#67288。

## P1 · H 图片、截图与历史存储

**现状** [工具图片](src/tool/tool_image_artifacts.py) 已落盘并有实例缓存，[导入附件](src/conversation_import/attachment_store.py) 已用 SQLite BLOB、SHA-256 和校验，[视觉诊断](src/computer_use/fast_actor/live_diagnostics.py) 有独立证据路径。需核实跨链路重复数据及引用周期。[SQLite 运行时](src/sqlite_runtime.py) 已设置 WAL。

- [ ] **H1 内容寻址** 先统计相同图片在会话、工具结果、学习证据和导入附件中的重复率。按访问范围去重，保存哈希、尺寸、类型、来源及引用关系，支持生成图保存到指定工作区。旧数据先只读校验，迁移可中断恢复，明确回滚与无引用清理路径。参考 #68674、#68685、#68704、#68998。
- [ ] **H2 分页加载** 首屏只取元数据、缩略图和引用，用户展开或模型需要时再取原图与大输出。按引用恢复历史，缺失或损坏给出明确错误。验证同图跨会话删除一份引用后其余仍可读，未授权用户不能凭哈希访问。参考 #67260、#69723。
- [ ] **H3 视觉长期任务** 每轮保存完整输入边沿、反射机会及对应截图引用。把尝试动作、实际执行、目标变化、自身变化和未知结果分别记录。验证跨轮回放可独立重算，组合输入和玩家接管不误归因。记录每百轮磁盘增长及历史打开耗时。
- [ ] **H4 数据库维护** 测量 Windows SQLite 空闲页、WAL 与锁等待，评估增量回收和嵌入式服务共享存储。新库和已有库分别验证，迁移前检查备份及空间要求。参考 #67795、#68621。

## I · 上下文、导入与记忆

**现状** [上下文窗口](src/conversation_context/window.py)、[检查点](src/conversation_context/checkpoint.py)、[工具压缩](src/tool_context_compaction/tool_context_compaction_trigger.py)、[长期记忆](src/long_term_memory/pipeline.py)、[本地导入源](src/conversation_import/local_sources.py) 已分层。历史导入与长期记忆授权需分开确认。

- [ ] **I1 压缩边界** 预估待发送用户输入、图片和工具声明的占用。异步压缩保留未完成调用、待答问题、最新指令和来源标签，排除内部推理。测试压缩期间追加用户指令、取消、委派回执和恢复，消息顺序不乱且不重复。参考 #68618、#68315、#68319、#68297。
- [ ] **I2 外部 Agent 记忆导入** 复用导入暂存、来源和隐私设置。按项目预览、去重、选择范围并可撤回。不可读项目单独报错，不能误判为已删除。测试重复导入、跨账号与来源失效。参考 #68286。
- [ ] **I3 历史与笔记访问** 按宿主能力提供结构化历史、笔记、分页、引用与权限过滤。实验性 [thread/memory/read](https://github.com/openai/codex/blob/b8f3e6d9ac874b60daaae31998d45342d06bc2c6/codex-rs/app-server/README.md#L73) 仅对已加载线程读取摘要。禁用、缺失、不可读或空白均可能返回 null，不能据此删除记忆或改读其他版本。验证只读专家不能修改来源。参考 #69032、#69132。
- [ ] **I4.1 按需上下文（核心引擎完成，待补端到端联调）** 已新建 [deferred_context.py](src/runtime_context/deferred_context.py) 与 [deferred_context_tools.py](src/tool/deferred_context_tools.py) 并接入 [model_context.py](src/runtime_context/model_context.py)，支持严格键校验、静态/惰性 loader、分页读取、显式 `trust_level=untrusted_data`、内部标记清单替换（不误删用户文本）与空注册自动反注册工具。参考 #69530、#69573。
- [ ] **I4.2 失效与实测** 已新建 [deferred_providers.py](src/runtime_context/deferred_providers.py) 并接入 [agent_node.py](nodes/agent_node.py)（基于过滤后工具与实时 `knowledge_ids` 计算 revision、读取时校验会话键并按函数所有权安全反注册工具、空表同步清理旧清单；待补同任务 Token/耗时 A/B 实测与 ACP 显式配置开关）。

## P2 · J 多后端与跨端工作台

**现状** [Cloud Board 会话](webui/src/portal/boardSession.ts)、[CLI 会话](webui/src/composables/useCliSessions.ts)、[已读回执](webui/src/composables/useSessionReadReceipt.ts)、[移动端历史](webui/src/mobile/MobileSessionHistory.vue) 和 [文件预览](webui/src/components/MemoryFilePreview.vue) 已有入口。Codex TUI 的交互以等价产品能力接入。

- [ ] **J1 本地优先启动** 本地工作台先可用，后台发现云端和远程设备。连接失败独立展示，云端活跃时后台恢复本地服务。发现新后端不抢焦点、不切走会话、不覆盖草稿。参考 #67990、#69541。
- [ ] **J2 运行时切换** 运行中切换会话、查看设置、打开侧聊，保留每个任务的滚动位置、草稿、已读状态和子 Agent 导航。支持设备本地与云端置顶、分后端目录筛选及会话分叉。验证切换不打断原执行。参考 #68939、#68010、#68016、#68029、#68643。
- [ ] **J3 文件与输入体验** 支持 Windows 本地文本预览、Linux 文件操作、终端文件链接和 WSL 纯 PNG 粘贴。预览遵循实际文件访问范围，无需为读取文本开放桌面控制。参考 #68337、#69729、#68294、#68324、#67665。
- [ ] **J4 快捷操作** 提供仅会话视图、命令面板切换后自动收起、可选 Vim 导航和选择复制计数、执行中追加指令。测试中文输入法及移动端等价入口。参考 #68006、#67936、#67617、#69257。
- [ ] **J5 用量跟随账号** 结合 [Codex 配额](src/provider_auth/codex_quota.py) 和 [回合用量](src/node_storage/turn_model_usage.py) 展示当前 Provider、账号、模型、服务等级和任务用量。切换后旧请求不得覆盖新账号数据，区分配额、估算与真实计费。参考 #69005。

## P2 · K 诊断、凭据与发布验证

- [ ] **K1 分环境脱敏** 核查 [请求诊断](src/public_gateway/request_diagnostics.py)、[进程输出](src/harness/jsonl_process.py)、[凭据同步](src/provider_auth/codex_credential_sync.py) 与日志导出。覆盖分块、交错进程、上下文、恢复令牌和异常详情。用合成凭据断言日志、通知和诊断包不泄漏原值。参考 #68094、#68933、#68567。
- [ ] **K2 可观测性** 从 [性能监控](src/diagnostics/performance_monitor.py) 与节点事件关联模型请求、工具、远程任务和回合。支持自定义 OTLP 属性、独立日志目录、按需导出去敏诊断包。原始请求响应与附件须由用户明确选择，导出前预览。参考 #68881、#67980、#68699。
- [ ] **K3 代理与凭据生命周期** [CurlProxyPolicy](src/providers/curl_proxy.py) 处理 curl 代理选择和回环直连。单独核实受管网络代理是否实际承载流量，只有已获授权且可检查请求的路径才评估 HTTPS CONNECT 后逐请求重审、单次审批与凭据文件占位代管。验证拒绝后无上游请求、命令结束撤销、过期凭据更新和会话隔离。沿用 CurlHttpTransport 与证书校验。参考 #66968、#67262、#67306、#68070、#68356、#68384、#68636。
- [ ] **K4 传输恢复** [Codex 节点到网关](nodes/codex_node/runtime/session_manager.py#L182) 当前声明 `supports_websockets=false`。分段定位 App Server 到网关、网关到 Provider 的请求与连接所有者。仅对支持 WebSocket 的路径验证降级 HTTP 后冷却重试。HTTP 路径验证同轮连接池复用、SSE 结束和取消后的释放。验证中途断流不重发已执行的工具。参考 #67023、#68026、#68027。
- [ ] **K5 托管更新** 复用[安装管理](src/harness/install_manager.py#L245)与[进程管理](src/harness/process_manager.py#L315)的暂停、租约、安装验证和恢复。当前 restore 在 try/finally 后，安装或验证抛错时可能跳过。分别演练成功、失败、回滚及部分恢复，显示受影响节点与恢复结果。核实依赖同一 Codex 的 ACP 常驻进程、目录客户端与旧版本后台服务，不重放旧回合、不影响无关进程。参考 #68357。
- [ ] **K6 实时语音** 先确定语音链路由哪个进程持有设备。对已接入的 Windows、Linux、macOS 路径验证系统休眠结束会话及释放设备，Windows 增测麦克风端点时钟停滞。唤醒后不重复送音，恢复失败给出明确状态。参考 #67699、#67732、#67745、#68932。

## 验证基线与交付检查

### 2026-12-22 本地复核

PATH 与托管启动器 `.runtime/harnesses/codex/node_modules/.bin/codex.cmd` 均返回 `codex-cli 0.179.0`。相同版本号不能证明节点使用相同路径，也不能推断已支持本次源码中的全部功能。

| 范围 | 通过 | 失败 | 警告 |
| --- | ---: | ---: | ---: |
| 首次基线，原九个文件 | 57 | 2 | 1 |
| 本次复核，增加 Provider 网关测试后共十个文件 | 59 | 2 | 1 |
| 2026-12-22 复审修复全量复核（36 文件回归，含 Codex 全套清单 + 拆分测试） | 290 | 0 | 3 |
| 2026-12-22 增量闭环复核（40 文件回归，含非 Codex 前置回归、后置全异常隔离、末会话原子清理、Schema 递归校验与真实 stdio） | 313 | 0 | 3 |

两个失败用例均停在[原生会话测试的模拟管理器](tests/test_codex_native_sessions.py#L82)。测试固定要求裸命令 `codex`，本机按托管安装策略传入绝对路径。两个用例都未执行到后续业务断言，不能据此判断历史投影或 HTTP 接口本身失败。A0 修正测试环境后必须重跑以下用例。

- `test_native_session_selection_projects_codex_history_to_memory`
- `test_codex_native_session_http_api`

### 交付检查

- [ ] A0 先将路径选择与会话行为分开测试。A1、A2 在同一测试账号和工作区对照安装版及指定源码构建版，记录实际程序、版本、model/list 和网关出站值。真实模型冒烟另列账号可用性和费用。
- [ ] B1 使用确定性事件回放，再在独立实例验证断开、重连和进程退出。记录原线程和回合 ID、turn/start 次数、工具执行次数及最终历史。不重启正在工作的服务。
- [ ] 每次交付注明代码变更、测试结果、启用条件、数据迁移、回滚方式和未验证项。UI 文案同步中英文，保留模型 ID、协议值和用户内容。涉及网络时补跑 tests/test_http_transport_boundary.py。

### 复跑本次十文件基线

```powershell
$files = @(
    'tests/test_codex_model_catalog.py', 'tests/test_provider_model_discovery_codex.py',
    'tests/test_codex_node.py', 'tests/test_acp_codex_cli.py',
    'tests/test_codex_app_server_client.py', 'tests/test_codex_live_bridge.py',
    'tests/test_codex_background_turns.py', 'tests/test_codex_native_sessions.py',
    'tests/test_restart_recovery.py', 'tests/test_codex_provider_gateway.py'
)
python -B -m pytest -q -p no:cacheprovider @files --tb=short
```
