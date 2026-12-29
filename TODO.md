# AgentPark 改进清单（对照 Codex `52baeae2e1..966b4b198f` 更新）

> 整理日期：2026-12-28
> 参考基线：`E:\Project\codex` 2026-12-23 ~ 2026-12-27（159 commits，涵盖 TS/Python SDK、exec-server、rmcp-client、core、app-server、tui）
> 排序规则：按启发度与收益由高到低分为 **P0（极高）→ P1（高）→ P2（中高）→ P3（中）**；所有项均附现状定位、模块化执行方案与验收要点。
> 通用工程约束：新增/修改文件保持 UTF-8 且单文件不超 400 行；涉及 HTTP/HTTPS 网络请求必须沿用 `CurlHttpTransport` 并跑 `tests/test_http_transport_boundary.py`；禁止吞错或静默降级。

---

## P0 · 极高优先级（唤醒沉睡资产 & 核心稳定性/安全短板）

### 1. Turn 级文件检查点接入与冲突感知恢复
- **参考**：Codex `#71114`（`fileCheckpoint.ts`）
- **现状**：[shadow_snapshot.py](src/workspace_git/shadow_snapshot.py) 已实现基于 Shadow Git 的无侵入快照（独立裸仓 + `alternates` + 临时 `GIT_INDEX_FILE`，保留未提交草稿且不碰真实 `.git/index`），但全仓仅在 `tests/test_opencode_upgrades.py` 引用，未接入生产 Turn 生命周期；缺少恢复前冲突检测与 symlink 防护。
- **执行方案**：
  - [x] 1. 在 [shadow_snapshot.py](src/workspace_git/shadow_snapshot.py) 扩展 `preview_restore(before_tree, after_tree, paths=None)` 与冲突感知 `restore_checked(before_tree, after_tree, paths=None)`：恢复前逐文件比对当前工作区状态与 `after_tree`，若用户或外部进程在 Turn 后再次修改则标为 `conflict` 并跳过覆盖；对目标路径执行非 symlink 校验与 `(dev, ino)` 核对防 TOCTOU。
  - [x] 2. 在 [turn_executor.py](src/web_backend/node_execution/turn_executor.py) 与 [post_execution.py](src/web_backend/node_execution/post_execution.py) 的 Turn 前后挂载快照采样（仅当节点绑定有效本地工作目录且 Turn 触发文件修改工具时落盘 `before_tree` / `after_tree`），将检查点元数据随回合记录持久化。
  - [x] 3. 在 [route_registry.py](src/web_backend/route_registry.py) 新增只读预览与按回合恢复接口，前端回合操作栏暴露“预览改动 / 撤销本轮文件修改（冲突项显式提示）”。
- **验收**：覆盖未提交草稿保留、新增文件删除、用户后续二次修改触发 `conflict` 不被覆盖、symlink 越权拒绝、以及真实 `.git/index` 与 `HEAD` 零改动。

### 2. 工具级到达序读写并发锁（RW Lock）
- **参考**：Codex `#71221`（`_tool_lock.py`）、`#71058`（`toolConcurrency: "read-write"`）
- **现状**：[base_agent.py](src/base_agent.py) 的 `_execute_tasks_parallel_ordered` 将单轮所有工具直接提交至 `ThreadPoolExecutor` 并发执行，无读写分级；[tool_tasks.py](src/tool/tool_tasks.py) 的 `exclusive_key` 仅支持同 key 立即拒绝（`already_running`），不排队等待，导致同轮读写文件/命令存在竞态。
- **执行方案**：
  - [x] 1. 新建 `src/tool/tool_rw_lock.py` 实现到达序（FIFO）公平读写锁 `ToolRWLock`：连续 `read_only=True` 工具可并行；写工具进入队列后阻塞后续所有读写直到在途任务完成；任务取消时持锁至底层工作真正退出再释放。
  - [x] 2. 在 [base_tool.py](src/tool/base_tool.py) 的工具声明/注册元数据补充 `concurrency_mode: Literal["read", "write"]`（默认 `write`，只读文件/搜索/状态查询工具显式标 `read`），保留 `exclusive_key` 用于跨轮长任务去重。
  - [x] 3. 在 [base_agent.py](src/base_agent.py) 与 [tool_function_execution.py](src/tool/tool_function_execution.py) 接入 `ToolRWLock`，按模型返回的 tool_call 到达顺序排队调度。
- **验收**：单测验证连续读并发重叠、写操作独占、`读 → 写 → 读` 严格保序不饿死、以及取消进行中写工具时不提前放行后续读操作。

### 3. MCP Stdio 超大回包流式排空保活
- **参考**：Codex `#70628`（`rmcp-client/.../oversized_reply.rs`）
- **现状**：[stdio_bridge.py](src/mcp/stdio_bridge.py) 调用 `CurlHttpTransport` 未设 `max_response_bytes`，整包缓冲进内存；[stdio_session_worker.py](src/mcp/stdio_session_worker.py) 对共享 stdio 长连接无单行上限与异常隔离，超大截图/日志回包易拖垮同连接上的全部并发调用。
- **执行方案**：
  - [x] 1. 新建 `src/mcp/oversized_reply.py` 实现流式 JSON-RPC 外层信封解析器：设定单行上限（默认 8 MiB）与最大排空预算（默认 128 MiB）；超限时流式跳过嵌套字符串/数组/对象，仅提取顶层 `jsonrpc` 与 `id`（拒绝携带 `method` 的请求伪装），合成单次 `JSON-RPC InternalError`（提示回包超限且工具可能已执行）。
  - [x] 2. 在 [stdio_session_worker.py](src/mcp/stdio_session_worker.py) 的 stdout 逐行读取循环中接入该排空器：可唯一识别 `id` 时仅让对应请求报错并保持连接存活；无法识别或超过排空预算时才断开并交由 [stdio_session_pool.py](src/mcp/stdio_session_pool.py) 重建。
  - [x] 3. 在 [stdio_bridge.py](src/mcp/stdio_bridge.py) 为 `CurlHttpTransport` 请求配置显式 `max_response_bytes` 与超限错误回包，避免桥接进程 OOM。
- **验收**：端到端测试超大回包后同连接下一次工具调用正常；覆盖 `id` 出现在大 payload 之后、并发乱序相邻回复、取消重放、以及非响应帧强制断连。

### 4. Codex 节点补齐 Elicitation / Permissions / Dynamic Tools / UserInput 接线
- **参考**：Codex `#71095`、`#71133`、`#71079`、`#71139`（`with_tools()`）
- **现状**：[server_requests.py](nodes/codex_node/runtime/server_requests.py) 已实现 `mcpServer/elicitation/request`、`item/permissions/requestApproval`、`item/tool/call` 路由，[dynamic_tools.py](nodes/codex_node/runtime/dynamic_tools.py) 已实现 `DynamicToolRegistry`；但 [codex.py](src/harness/adapters/codex.py) 仅接入 `on_approval`，其余回调留空导致自动 fail-closed 拒绝，且未处理 `requestUserInput`。
- **执行方案**：
  - [x] 1. 复用 ACP 侧已验证的 [acp_question.py](src/harness/acp_question.py)（`NodeQuestion`）与 [acp_permission.py](src/harness/acp_permission.py)（`NodePermission`）交互契约，在 [server_requests.py](nodes/codex_node/runtime/server_requests.py) 补充 `requestUserInput` 路由及对应交互适配器工厂函数。
  - [x] 2. 在 [codex.py](src/harness/adapters/codex.py) 完整接线 `on_permissions`、`on_elicitation`、`on_user_input`（受节点审批策略与 `cancel_source` 控制，断连或取消时 fail-closed）。
  - [x] 3. 参照 Codex `with_tools()` 思路，在 [codex.py](src/harness/adapters/codex.py) 按配置接入 [dynamic_tools.py](nodes/codex_node/runtime/dynamic_tools.py)，支持从 Python 类型注解 + docstring 自动推导 schema 并将线程级宿主函数注入 Codex，异常详情留在本地不直接暴露给模型。
- **验收**：覆盖 Codex Turn 中途触发 MCP elicitation、权限提升、Agent 提问、动态函数调用及中途取消/超时场景，确保不再误触发 `serverRequestDeclined`。

### 5. `PreToolUse` 钩子管线（输入改写 + 哈希钉选）并接入现有权限/域名引擎
- **参考**：Codex `#71104`（`preToolUse.ts`）、`#71059`（`toolConfirmation`）
- **现状**：[agent_host.py](src/tool/agent_host.py) 的 `authorize_tool_call` 仅返回 `bool`；[policy.py](src/permissions/policy.py)（shell/命令规则引擎）与 [domain_policy.py](src/permissions/domain_policy.py)（SSRF/域名策略）已写好但未接到 [base_tool.py](src/tool/base_tool.py) 的 `execute_tool_call`。
- **执行方案**：
  - [x] 1. 在 `src/permissions/` 定义统一的 `PreToolUseDecision` 契约（`continue` / `deny(reason)` / `rewrite(updated_input)`）与 `PreToolUsePipeline`，支持按优先级串联内置策略与外部可审查钩子。
  - [x] 2. 将 [policy.py](src/permissions/policy.py) 与 [domain_policy.py](src/permissions/domain_policy.py) 作为默认内置阶段接入 [base_tool.py](src/tool/base_tool.py) 的 `execute_tool_call` 执行前（校验 shell 命令、URL/私有 IP 访问，并保留 `AgentHost.authorize_tool_call` 人工确认兜底）。
  - [x] 3. 为外部命令型 `PreToolUse` 钩子增加声明级 `key + sha256` 哈希钉选与超时 `onFailure="block"`（任何异常、非预期输出或哈希漂移一律拒绝执行）；参数被 `rewrite` 后必须重新走一次 `validate_tool_arguments`。
- **验收**：覆盖内置规则拦截危险命令/私网 SSRF、钩子改写参数后再校验、哈希不匹配/超时强制拒绝，以及子 Agent 继承同一策略管线。

### 6. 跨设备文件校验式原生二进制流下载 + Symlink 防护 + 并发度提升
- **参考**：Codex `#71239`（`checkedBinaryFileRead`）、`#70350`（流上限 256）
- **现状**：[remote_workspace/operations.py](src/remote_workspace/operations.py)、`device_chat_files.py`、`node_sync/blobs.py` 跨设备传文件全部使用 JSON 内 Base64 缓冲；`read_file` / `view_image` / [directories.py](src/remote_workspace/directories.py) 未禁 symlink 跟随且无每文件解析路径鉴权；[peer_network/channel.py](src/peer_network/channel.py) 并发硬上限仅 8，[remote_worker/client.py](src/remote_worker/client.py) 为单任务串行。
- **执行方案**：
  - [x] 1. 在 [remote_workspace/protocol.py](src/remote_workspace/protocol.py) 协商 `checked_binary_file_read` 能力，拆分为两阶段：首帧返回解析后真实路径、文件元信息与本地限制供调用方鉴权；通过后复用 [egress_channel.py](src/peer_network/egress_channel.py) 的原生二进制流 + 滑动窗口控速分帧下发文件内容（免 Base64 33% 膨胀与整文件内存驻留）。
  - [x] 2. 新增 `src/remote_workspace/no_follow.py`，为远程文件读取、图片查看与目录列举默认开启 `follow_symlinks=False`，校验真实路径位于允许的工作区边界内。
  - [x] 3. 将 [peer_network/channel.py](src/peer_network/channel.py) 的并发流上限改为按能力/内存配置化（默认提升至 64~256 并保留背压阈值），将 [remote_worker/client.py](src/remote_worker/client.py) 升级为有界并发拉取。
- **验收**：测试大二进制文件流式下载内存占用稳定、symlink 逃逸与跨工作区路径被拒绝、高并发下载背压不死锁；补跑 `tests/test_http_transport_boundary.py`。

---

## P1 · 高优先级（高感知产品价值）

### 7. 按模型 Token 费用估算（单价表 + 父子去重 + 基线差值 + 覆盖率提示）
- **参考**：Codex `#71116`（`costs.py`）、`#71099`（`cost.ts`）
- **现状**：[billing.py](src/public_gateway/billing.py)、[usage_stats.py](src/public_gateway/usage_stats.py)、[node_conversation_usage.py](src/node_storage/node_conversation_usage.py) 与 [billingAnalysis.ts](webui/src/components/settings/billingAnalysis.ts) 仅有 token 与请求次数统计，无金额估算。
- **执行方案**：
  - [x] 1. 新建 `src/public_gateway/pricing.py` 维护内置 + 用户可覆盖的模型单价表（区分 `input` / `cached_input` / `cache_write` / `output` / `reasoning_output`，支持币种配置）。
  - [x] 2. 在 [billing.py](src/public_gateway/billing.py) 与 [node_conversation_usage.py](src/node_storage/node_conversation_usage.py) 补充费用聚合函数：按 `trace_id` / 父子调用关系去重避免子 Agent 重复计费；对恢复会话支持基于 baseline 差值计算单轮增量费用；显式返回 `coverage`（`complete` / `partial` + 缺失费率或缺失模型列表，绝不静默按 0 计价）。
  - [x] 3. 更新 [billingAnalysis.ts](webui/src/components/settings/billingAnalysis.ts) 与费用设置页，展示按模型/任务/账号维度的估算金额与覆盖率提示（同步中英文文案）。
- **验收**：覆盖缓存命中/推理 token 计价、子 Agent 嵌套不重复算账、恢复线程不重算历史轮次、以及未知模型显式标为未覆盖。

### 8. WebUI / CLI 跨节点与会话前进/后退导航历史栈
- **参考**：Codex `#70413`（TUI back/forward navigation）
- **现状**：WebUI 与 Companion CLI 均无跨节点/跨会话/跨群组视图的前进后退历史栈，多节点画布来回跳转成本高。
- **执行方案**：
  - [x] 1. 在 WebUI 新建 `webui/src/composables/useNavigationHistory.ts`：维护最多 100 条访问栈（记录 `graphId` / `nodeId` / `sessionId` / `viewMode`），去重连续同目标，后退后再跳新目标清空前进栈，自动过滤临时弹窗与选择器。
  - [x] 2. 绑定全局快捷键（`Alt+Shift+Left/Right` 或 `Alt+Left/Right`，兼容输入框焦点不误触）及鼠标侧键/顶栏前进后退按钮。
  - [ ] 3. 在 Companion CLI 侧按需补充等价访问历史栈快捷键（`Alt+H` / `Alt+L`）——（当前 `CompanionTui` 为单节点单会话终端，无多节点/多会话切换视图，暂不适用）。
- **验收**：Vitest 覆盖连续跳转、后退/前进、分支覆盖清空 forward、删除目标节点/会话后的优雅跳过、以及弹窗不入栈。

---

## P2 · 中高优先级（架构延展与动态协同）

### 9. Turn 中途切换模型与模式偏好暂存恢复
- **参考**：Codex `#71218`（mid-turn model switch）、`#70381`（Daybreak preference preserve）
- **现状**：[session_manager.py](nodes/codex_node/runtime/session_manager.py) 将 `model` 编入会话签名，换模型强制重启会话；[acp_session_api.py](src/web_backend/acp_session_api.py) 在 Turn 执行中改控件直接返回 HTTP 409。
- **执行方案**：
  - [x] 1. 在原生 `agent_node` 的多轮工具循环中支持读取“待生效模型变更”，在下一轮 LLM 请求边界原子切换 Provider/Model 而不中断当前 Turn 与工具上下文。
  - [x] 2. 对 Codex 节点评估复用上游 app-server 运行中切模型能力，把 [session_manager.py](nodes/codex_node/runtime/session_manager.py) 中可热切换的字段从“强制重建签名”拆出。
  - [x] 3. 新增偏好暂存机制：当用户切到不支持特定模式（如 Fast/Priority、高推理档位）的模型时自动暂停并通知，切回兼容模型时自动恢复原偏好，避免配置丢失。
- **验收**：测试 Turn 中途切模型在下一轮请求生效、切至不兼容模型暂停偏好、切回后自动恢复且中途重试沿用提交时配置。

### 10. 隔离动态工具作业（`isolatedDynamicTools`）面向评审/受限节点开放
- **参考**：Codex `#71220`（`isolated_tools.py`）、`#71038`
- **现状**：[thread_params.py](nodes/codex_node/runtime/thread_params.py) 已实现 `isolatedDynamicTools: True` 参数构造与服务端确认回包校验，但 [codex.py](src/harness/adapters/codex.py) 未暴露开关，上层无法创建“禁用内置 shell/文件/MCP、仅允许指定动态工具”的临时作业。
- **执行方案**：
  - [x] 1. 在 Codex 节点运行请求配置与 [codex.py](src/harness/adapters/codex.py) 暴露 `isolated_dynamic_tools` 模式，强制校验 `ephemeral=True`、空环境与显式 `baseInstructions`/`developerInstructions`。
  - [x] 2. 严格保留 [thread_params.py](nodes/codex_node/runtime/thread_params.py) 的服务端隔离确认检查：若底层 Codex CLI 版本未确认隔离，立即中止并报错，绝不放行 Prompt。
  - [x] 3. 供内部受限作业（如无副作用代码评审、结构化数据抽取）按需调用。
- **验收**：覆盖老版本未返回确认时拒绝发 Prompt、内置工具调用被拒、单次作业不持久化线程历史。

### 11. 节点内子 Agent 命名角色目录与双态活动追踪（`SubagentTracker`）
- **参考**：Codex `#71111`（`AgentDefinition`）、`#71112`、`#71089`（`SubagentTracker`）
- **现状**：[subagent_contract.py](src/tool/subagent_contract.py) 与 [subagent_runtime.py](src/tool/subagent_runtime.py) 仅硬编码 `research` / `worker` 两种模式；事件通过 `RuntimeNoticeEvent` 零散上报，未分离“调度工具态”与“子 Agent 独立运行态”。
- **执行方案**：
  - [x] 1. 在 [subagent_contract.py](src/tool/subagent_contract.py) 新增声明式 `SubagentRoleDefinition`（`name`、`description`、`instructions`、`model`、`reasoning_effort`、允许工具/技能白名单），支持项目级与节点级配置注册，兼容现有 `research` / `worker` 作为内置默认角色。
  - [x] 2. 新建 `src/tool/subagent_tracker.py` 实现结构化状态机：按 `subagent_id` 分别追踪调度工具状态与子 Agent 生命周期状态，去重重复观测，向前端实时事件流输出统一的 `subagent_activity` 增量事件。
  - [x] 3. 在 [subagent_tools.py](src/tool/subagent_tools.py) 的工具描述中自动注入可用命名角色摘要供父 Agent 选择。
- **验收**：测试按命名角色派发并应用独立模型/工具白名单、批量子 Agent 并发时状态追踪无重复/错配、以及权限与深度限制不被绕过。

### 12. `model/list/changed` 与插件/技能后台缓存变更实时推送
- **参考**：Codex `#70618`、`#70614`、`#70617`
- **现状**：模型发现依赖前端轮询 [provider_limit_jobs.py](src/provider_limits/provider_limit_jobs.py)；[cache_hooks.py](src/skills/cache_hooks.py) 仅做进程内同步失效；[harness/plugins/registry.py](src/harness/plugins/registry.py) 无缓存与推送；[app_server_client.py](nodes/codex_node/runtime/app_server_client.py) 未处理 `model/list/changed` 与 `skills/changed` 服务端通知。
- **执行方案**：
  - [x] 1. 在 [app_server_client.py](nodes/codex_node/runtime/app_server_client.py) 订阅并转发 `model/list/changed` 与插件/技能变更通知，刷新对应运行时缓存，同时解析 `PluginSummary.installedPath` 补全诊断信息。
  - [x] 2. 在 [provider_limit_jobs.py](src/provider_limits/provider_limit_jobs.py)、[cache_hooks.py](src/skills/cache_hooks.py) 与 [harness/plugins/registry.py](src/harness/plugins/registry.py) 变更完成时，通过现有 WebBackend 实时事件总线广播轻量失效事件（带版本号防旧请求回填覆盖）。
  - [x] 3. WebUI 模型选择器与技能/插件面板监听推送事件做无感局部刷新，保留手动刷新兜底。
- **验收**：后台模型列表更新或装卸技能/插件后，前端无需整页刷新即可见最新列表；并发手动+后台刷新不触发重复重载或旧数据回填。

---

## P3 · 中优先级（边界加固与体验打磨）

### 13. Turn 干预边界防串轮（Goal 续轮句柄隔离）
- **参考**：Codex `#71230`（`ActiveTurn` handle expiry）
- **现状**：[active_turn.py](nodes/codex_node/runtime/active_turn.py) 与 [acp_turn.py](src/harness/acp_turn.py) 已支持中途 `steer`，但在 Goal 模式自动续轮或工具等待人工审批边界处需显式防延迟输入串入下一轮。
- **执行方案**：
  - [x] 为每次运行中回合分配不可复用的 `(thread_id, turn_id)` 句柄；回合结束、取消或 Goal 续轮切新 Turn 时立即使旧句柄失效并拒绝迟到 steer；补充工具审批等待期间发 steer 的回归测试。
- **验收**：单测覆盖并发 steer、审批挂起期间 steer、以及 Goal 续轮切换瞬间迟到输入不串轮。

### 14. Codex / ACP 节点消费非触发式上下文队列（`queueContext`）与信任边界
- **参考**：Codex `#71015`、`#71130`、`#71037`
- **现状**：`agent_node` 已通过 `RuntimeEventDomain` 消费 `runtime_event_context_fragments`，但 [codex.py](src/harness/adapters/codex.py) 未消费该队列。
- **执行方案**：
  - [x] 在 [codex.py](src/harness/adapters/codex.py) 接入 `runtime_event_context_fragments`（按 `ttl` 注入下一轮输入或 developer context），并显式校验来源信任级别：仅允许系统/用户可信上下文直接注入，外部/第三方事件必须带不可信数据边界包裹防 Prompt Injection。
- **验收**：覆盖事件到达时不主动触发 Turn、下次 Turn 启动时准确带入并按 `ttl` 清理、以及不可信内容带隔离标记。

### 15. 结构化输出单次本地修复（零额外 Turn `repair`）
- **参考**：Codex `#71117`、`#71131`
- **现状**：仅工具调用参数有纠错重调；最终结构化文本（如 [long_term_memory/pipeline.py](src/long_term_memory/pipeline.py) 提取/归并、[analysis_report.py](src/analysis_report.py)）遇到多余 Markdown code fence 等格式瑕疵时缺乏零额外 LLM 调用的本地单次修复。
- **执行方案**：
  - [x] 新建 `src/structured_output_repair.py` 提供 `parse_or_repair_once(raw_text, validator, repair_fn)`：校验失败时仅触发一次确定性本地修复（如剥离代码围栏、提取唯一顶层 JSON 对象），再用原始严格 schema 复验；修复失败时同时保留 `original_error` 与 `repair_error`，绝不悄悄放宽校验契约。接入记忆管线与分析报告解析路径。
- **验收**：覆盖带围栏 JSON 单次修复成功且零额外模型调用、严格 schema 违规仍失败、以及双错误保留。

### 16. MCP Server 生命周期健康状态 HTTP API 与前端展示
- **参考**：Codex `#71140`
- **现状**：[mcp/lifecycle.py](src/mcp/lifecycle.py) 已维护 `McpLifecycleStatus`，但 [route_registry.py](src/web_backend/route_registry.py) 无对应只读 HTTP 状态端点，前端看不到各 MCP 实时状态与 [stdio_session_pool.py](src/mcp/stdio_session_pool.py) 活跃会话数。
- **执行方案**：
  - [x] 在 WebBackend 新增只读端点 `GET /api/mcp/status`，汇总各已配置 MCP Server 的 `state`、`transport`、`tool_count`、`diagnostics`、`updated_at` 与池化连接数；在设置/诊断面板展示（脱敏环境变量与凭据）。
- **验收**：覆盖 `configured`/`ready`/`failed`/`stopped` 状态准确投影、诊断脱敏、以及空配置兼容。

### 17. 区分“被拒绝命令”与“非零退出码”视觉状态 + 全局常驻 Goal 指示器
- **参考**：Codex `#70397`、`#70621`
- **现状**：[ResponseCommandExecution.vue](webui/src/components/ResponseCommandExecution.vue) 与 [companion_tool_render.py](src/cli_commands/companion_tool_render.py) 未区分被拒绝执行与普通非零退出；[useNodeGoal.ts](webui/src/components/agent-board/useNodeGoal.ts) 仅在输入栏展示 Goal 开关。
- **执行方案**：
  - [x] 1. 在命令/工具执行结果协议中显式透传 `declined`（用户拒绝/策略拦截），前后端与 CLI 分别用独立标签与样式渲染（不与 `exitCode != 0` 混淆）。
  - [x] 2. 在会话页顶部/底栏增加单行常驻 Goal 状态条（显示目标摘要、当前轮数与状态），翻页查看长对话时保持可见。
- **验收**：WebUI 与 CLI 分别验证用户拒绝、策略拒绝、非零退出三种展示完全区分；中英文 i18n 同步。

### 18. 导入外部会话支持基于 Compaction 摘要一键续聊
- **参考**：Codex `#70409`
- **现状**：[conversation_import/store.py](src/conversation_import/store.py) 仅将外部导入对话作为只读记忆检索证据库，不支持直接转为可续聊会话。
- **执行方案**：
  - [x] 增加“从导入会话创建可续聊会话”操作：保留完整历史消息供界面回看与检索，同时为历史正文生成一条标记为 compaction checkpoint 的摘要存入 [conversation_context/checkpoint.py](src/conversation_context/checkpoint.py)；后续续聊仅向模型发送最新 checkpoint 摘要 + 后续新增消息，避免重复发送历史上下文。
- **验收**：验证导入长对话续聊时请求载荷仅含最新摘要与新消息、UI 仍可完整翻阅导入原文。

### 19. Unix 对话日志与长期记忆索引文件权限收紧（`0600` / `0700`）
- **参考**：Codex `#70646`
- **现状**：目前仅 `.auth/`、peer identity 和 PTC socket 使用 `0o600`；[rotating_event_log.py](src/node_storage/rotating_event_log.py)、[node_memory_conversation.py](src/node_storage/node_memory_conversation.py) 与 [long_term_memory/store.py](src/long_term_memory/store.py) 在 Unix/Linux/macOS 下按默认 umask 建文件，多用户主机下可能被同机其他用户读取。
- **执行方案**：
  - [x] 新增跨平台安全建目录/建文件辅助（Unix 下新建目录 `0o700`、新建日志/索引/SQLite 文件 `0o600`，不破坏既有文件权限；Windows 保持原行为），接入事件日志、会话存储与长期记忆落盘路径。
- **验收**：POSIX 环境下断言新建目录与文件权限位精确为 `0700` / `0600`，Windows 路径无回归。

---

## 无需跟进项（AgentPark 已覆盖或领先，仅作归档备忘）
- **命名空间 & 延迟加载工具**：已有 `mcp__<server>__<tool>`、`DeferredToolRegistry` + `tool_search` 与 `DeferredContextRegistry`。
- **进程内 MCP 托管**：已有无状态 Streamable HTTP FastMCP（`/mcp`）+ `stdio_bridge` 断线重放，比 Codex `McpHost` 更完整。
- **会话归档/恢复/确认永久删除**：`NodeSessionsApi` 已有 idle 校验、tombstone 与消息级删除恢复。
- **按需汇报环境就绪状态**：`remote_workspace/device_tools.py` 已是按需工具查询，未写死在系统提示词中。
- **Cloud 语音实时交接**：`webui/src/voice/` + `public_gateway/realtime.py` 已实现完整 WebRTC 交接与跨页保活。
- **长期记忆结构化提示词**：`long_term_memory` 已有 ACT-R 排序、结构化提取/归并模板与 `threat_scanner` 注入防护。
