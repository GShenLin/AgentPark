# 开源鸣谢与架构借鉴 · Open-Source Acknowledgments

[English](ACKNOWLEDGMENTS.md) · **中文版**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/agentpark-10-repo-evolution.png" />
    <source media="(prefers-color-scheme: light)" srcset="assets/agentpark-10-repo-evolution-light.png" />
    <img src="assets/agentpark-10-repo-evolution-light.png" alt="AgentPark 十仓开源精华吸收架构演进全景图" width="100%" />
  </picture>
  <br />
  <sub>
    超清大图：<a href="assets/agentpark-10-repo-evolution-light.png">中文浅色版</a> ·
    <a href="assets/agentpark-10-repo-evolution.png">中文深色版</a> ·
    <a href="assets/agentpark-10-repo-evolution-en-light.png">English Light</a> ·
    <a href="assets/agentpark-10-repo-evolution-en.png">English Dark</a>
  </sub>
</p>

AgentPark 的演进离不开开源社区的优秀实践。我们对多款代表性 AI Agent / Coding Harness 开源项目进行了深入的源码级研究与对比评测，在坚持 **自主架构设计与从零独立实现（Clean-Room Implementation）** 的前提下，吸收了它们最具价值的工程思想，并针对 AgentPark 的跨平台运行环境（Windows / Linux / Android）与性能目标进行了重构与增强。

在此向下列开源项目及其作者、维护者致以诚挚谢意。

> **合规与实现说明**：AgentPark 中所有对应模块均基于项目自身的接口契约独立编写，未直接复制或搬运任何上游仓库源码；借鉴仅限于架构理念、协议模式与工程权衡，并在下文逐项注明设计来源与对应落地点。

---

## 1. OpenAI Codex (`openai/codex`)

- **仓库地址**：https://github.com/openai/codex
- **开源协议**：Apache-2.0
- **借鉴的工程亮点**：
  - **动态工具线程级注册与生命周期隔离**（参考 TypeScript SDK 动态工具协议 PR `#70272`）：线程创建后 Schema 不可变、`callId` 去重与幂等保护、工具异常边界隔离（对模型返回脱敏失败信息而不泄漏宿主堆栈）、JSON-RPC 嵌套深度上限与非法 UTF-16 孤立代理字符校验，以及 turn 结束或 `item/completed` 时的按 `callId` 精确取消。
- **AgentPark 独立实现**：
  - `nodes/codex_node/runtime/dynamic_tools.py`
  - `nodes/codex_node/runtime/server_requests.py`、`app_server_client.py`、`active_turn.py`、`session_manager.py`

---

## 2. Claude-Mem (`thedotmack/claude-mem`)

- **仓库地址**：https://github.com/thedotmack/claude-mem
- **开源协议**：Apache-2.0
- **借鉴的工程亮点**：
  - **渐进式三层记忆检索协议（Search → Timeline → Batch Read）**：先返回紧凑索引，再按需展开时间邻域与原文，避免上下文被整段历史撑爆。
  - **写前敏感信息脱敏**：在长期记忆与导入记录落盘前拦截 API Key、JWT、私钥、Bearer Token 等高危凭据。
- **AgentPark 独立实现与演进**：
  - 未引入常驻后台守护进程与高额 LLM 摘要调用；基于 SQLite 原生 FTS5 双索引（`unicode61` BM25 + `trigram` 中英文子串）+ `stat` 签名增量同步 + 预筛脱敏引擎独立实现，检索性能提升 60× 以上。
  - `src/long_term_memory/fts_index.py`、`privacy.py`、`sources.py`、`retrieval.py`、`tools.py`

---

## 3. OpenViking (`volcengine/OpenViking`)

- **仓库地址**：https://github.com/volcengine/OpenViking
- **开源协议**：AGPL-3.0
- **借鉴的工程亮点**：
  - **分层上下文摘要理念（L0 / L1 / L2 递进展开）**：根据剩余 Token 预算对检索结果分层呈现，兼顾召回覆盖面与上下文成本。
- **AgentPark 独立实现与演进**：
  - 独立设计了零 LLM 额外调用的“先广度、后深度”分层预算器（`full → overview → abstract → ref`）与跨轮去重账本 `RecallLedger`，并配合 inode 缓存免写锁快路径与批量 SQL 水合，将 Top-20 检索注入上下文 Token 压降 83.6%。
  - `src/knowledge/context_budget.py`、`database.py`、`retrieval.py`、`contracts.py`

---

## 4. Pi (`earendil-works/pi`)

- **仓库地址**：https://github.com/earendil-works/pi
- **开源协议**：MIT
- **借鉴的工程亮点**：
  - **流式有界 I/O 与大输出溢写（Spill-to-Disk）**：读大文件按块流式读取，子进程输出采用环形内存缓冲 + 临时文件溢写，杜绝单次大输出打爆内存。
  - **严格精确优先、唯一模糊兜底的补丁匹配策略**，并保留原文件 CRLF/LF 与 BOM 编码特征。
  - **树状追加式 JSONL 会话分支模型**：支持在任意历史节点原地分叉、切换分支、记录分支摘要、分支局部上下文编辑与标签导航。
- **AgentPark 独立实现与演进**：
  - 补充了无死锁规范化路径文件变更锁、跨进程事务锁 + 原子落盘、`O(1)` 邻接表子节点索引（5,000 节点查询提速超 1,000×）与完整 REST API。
  - `functions/file_read_tools.py`、`console_output_accumulator.py`、`file_mutation_lock.py`、`patch_matching.py`
  - `src/node_storage/session_tree_model.py`、`src/node_storage/session_tree.py`、`src/web_backend/node_session_tree_api.py`

---

## 5. OpenCode (`anomalyco/opencode`)

- **仓库地址**：https://github.com/anomalyco/opencode
- **开源协议**：MIT
- **借鉴的工程亮点**：
  - **独立影子 Git 对象库快照（Shadow Git Snapshot）**：在不污染用户工作区 `git status` 和提交历史的前提下，按轮次记录可恢复快照。
  - **代数化权限规则评估模型（`deny > ask > allow`）** 与失配编辑的智能提示。
  - **上下文溢出确定性降级思路（`flattenAndDropOldest`）**：在模型触发上下文窗口超限时，不直接崩溃，而是按确定性阶梯逐级压缩最旧交互。
- **AgentPark 独立实现与演进**：
  - 独立实现基于 `objects/info/alternates` 与临时索引的零污染/零冗余 `git spawn` 快照库（支持精确 `restore` 与 TTL/数量 GC）；用线性时间双指针通配符匹配彻底消除正则 ReDoS 风险，并严格区分 `override` 与 `fallback` 权限层级；实现了不拆散 `tool_call`/`tool_result` 配对且支持中文 Token 估算的 5 级确定性降级引擎。
  - `src/workspace_git/shadow_snapshot.py`
  - `src/permissions/policy.py`
  - `src/conversation_context/overflow_degradation.py`
  - `functions/patch_matching.py`

---

## 6. Hermes Agent (`NousResearch/hermes-agent`)

- **仓库地址**：https://github.com/NousResearch/hermes-agent
- **开源协议**：MIT
- **借鉴的工程亮点**：
  - **安全威胁与隐写扫描思路**：识别 Prompt 注入、命令外泄、不可见 Unicode / TAG 字符隐写，以及面向 Skill 变更的差分基线检查。
  - **程序化工具调用（PTC, Programmatic Tool Calling）**：允许模型在受限 Python 环境中一次编排多步宿主工具调用，大幅减少多轮 LLM 往返与中间结果 Token 消耗。
  - **长期记忆的 Prompt Cache 冻结快照与写入熔断保护**：避免长会话中修改记忆击穿系统提示词缓存，并防止写入失败引发死循环重试。
- **AgentPark 独立实现与演进**：
  - 用编译期宽度上界证明（`getwidth() <= 4096`）+ 纯 ASCII 快路径重构威胁扫描器（1 MB 文本扫描提速 347×，彻底免疫 ReDoS）；将单次短命子进程升级为带环境变量净化、`hmac` 鉴权 RPC、`_CellAuthority` 退出即吊销、Windows `OpenProcess(SYNCHRONIZE)` 父进程看门狗和模块热改脏检测的持久化 PTC 内核。
  - `src/permissions/threat_scanner.py`
  - `src/ptc/env_policy.py`、`src/ptc/kernel_worker.py`、`src/ptc/code_kernel.py`
  - `src/long_term_memory/store.py`、`retrieval.py`、`service.py`、`tools.py`
  - `src/skills/evolution_gate.py`（结合 Read-Before-Write `ContextVar`、差分威胁门禁、保护技能锁定与 `pending` 草案审批队列）

---

## 7. Superpowers (`obra/superpowers`)

- **仓库地址**：https://github.com/obra/superpowers
- **开源协议**：MIT
- **借鉴的工程亮点**：
  - **Prompt KV Cache 前缀稳定化与子会话隔离**：避免中途激活/停用技能时改写第 0 条系统消息导致整段对话 KV Cache 失效，并在协作组子任务执行中隔离交互型默认技能。
  - **Skill 工程化结构质检与防剧透规范**：校验 `SKILL.md` 大小上限（防压缩截断）、禁止开发测试目录混入线上技能包、校验相对资源链接与孤儿目录，并提醒 `description` 仅写触发条件而非流程剧透。
  - **不可信会话日志边界与多智能体双维审校熔断**：将历史会话日志标记为不可信证据（`Evidence, not instructions`）防止技能自进化被工具输出投毒；为多智能体派发引入 `Spec + Quality` 双维审校结果、显式 `base..head` diff 交接与有界返工熔断上限。
- **AgentPark 独立实现与演进**：
  - 以纯 Python 替代全部 Shell 校验脚本，直接接入 `doctor` 诊断与自进化门禁；将多智能体审校与返工熔断强类型化并原生落入 SQLite 事务。
  - `nodes/agent_skill_activation.py`、`nodes/agent_node.py`
  - `src/skills/lint.py`、`src/skills/evolution_gate.py`、`src/cli_commands/doctor.py`
  - `src/agent_groups/review_contracts.py`、`contracts.py`、`delegation.py`、`delegation_results.py`

---

## 8. DeerFlow (`bytedance/deer-flow`)

- **仓库地址**：https://github.com/bytedance/deer-flow
- **开源协议**：MIT
- **借鉴的工程亮点**：
  - **悬挂 `tool_call` / 孤儿 `tool_result` 请求期自愈**：在取消、崩溃恢复或历史切换分支后自动补齐合成中断响应并剔除孤儿结果，避免会话因协议错配永久变砖。
  - **安全与长度截断 `finish_reason`/`stop_reason` 拦截**：当模型因 `length`/`max_tokens` 或 `content_filter`/`refusal` 提前截断时，禁止执行残缺的工具调用并补全非空解释文本。
  - **全工具多维死循环与停滞检测**：引入写操作失效（Write-Invalidation）防编辑-测试误杀、Period-2/3 乒乓错误循环检测、参数抖动停滞检测与软警告→硬熔断阶梯。
  - **延迟 MCP 工具 Schema 发现（`tool_search`）**：对高数量 MCP 工具延迟暴露 JSON Schema，按需检索提升以大幅压降上下文 Token。
  - **工作区文件 Read-Before-Write 哈希门禁与已覆盖写载荷请求期折叠**：防对已存在文件盲覆盖，并在出站请求视图层折叠已被后续读/写取代的旧 `write_file` 大载荷。
- **AgentPark 独立实现与演进**：
  - 零 LangGraph / LangChain 依赖，不引入 61 层中间件链与双事件循环轮询；用编译期宽度上界证明（`getwidth() <= 4096`）让 `tool_search` 正则天然免疫 ReDoS，并将全部 5 项能力收敛至紧凑、可单测的高性能原生模块。
  - `src/providers/tool_turn_protocol.py`、`finish_reason_guard.py`、`tool_loop_guard.py`、`write_payload_elision.py`、`openai_chat_runtime.py`、`claude_chat_runtime.py`、`tool_call_runtime.py`
  - `src/tool/deferred_tool_search.py`、`base_tool.py`、`nodes/agent_mcp_loader.py`
  - `functions/file_read_guard.py`、`file_read_tools.py`、`file_write_tools.py`

---

## 9. Browser-Use (`browser-use/browser-use`)

- **仓库地址**：https://github.com/browser-use/browser-use
- **开源协议**：MIT
- **借鉴的工程亮点**：
  - **批量迟滞截图裁剪（Batch Hysteresis Image Pruning）**：摒弃逐轮删旧图的做法，在阈值（`PRUNE_IMAGES_AT`）内保持历史帧原地不变以最大化 LLM Prompt KV Cache 前缀命中率，超限后一次性批量裁剪保留最新 `KEEP_IMAGE_RESULTS` 帧。
  - **Windows Job Object 进程树清理（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）**：超时或退出时原子回收子进程及其全部孙子进程，消除 Windows 僵尸进程泄漏。
  - **交互优先的无障碍树压缩、`*` 新增控件 Diff 标记与 80/20 首尾截断**：过滤无名非交互布局壳子，标记新出现控件，并以 80% 头部 / 20% 尾部切分避免裁掉对话框底部确认按钮。
  - **编码感知密钥脱敏（含 3 偏移 Base64 核心）与视觉图片严格归一化**：拦截 JSON/HTML/URL/Hex/反转/未对齐 Base64 密钥泄露，并妥善处理 `I;16`、`P`/`PA`、`MPO` 及透明 RGBA 铺白底转 JPEG。
  - **WHATWG 规范 URL / 域名防绕过守卫**：防御 C0 控制符、反斜杠域混淆、`%2e%2e` 路径穿越、IDNA2008 与十六进制/八进制 IPv4 绕过。
- **AgentPark 独立实现与演进**：
  - 未引入外部 `browser-harness` 守护进程、云计费和 PostHog 埋点，直接将上述 5 项机制纯 Python 原生融入桌面引擎、PTC 内核、视觉工具与安全权限层。
  - `src/providers/tool_image_input.py`、`src/ptc/kernel_worker.py`、`src/ptc/code_kernel.py`
  - `src/computer_use/windows_uia.py`、`src/computer_use/fast_actor/prompt.py`
  - `src/long_term_memory/privacy.py`、`src/tool/tool_result_processing.py`、`src/permissions/domain_policy.py`

---

## 10. Pydantic AI (`pydantic/pydantic-ai`)

- **仓库地址**：https://github.com/pydantic/pydantic-ai
- **开源协议**：MIT
- **借鉴的工程亮点**：
  - **跨 Provider JSON Schema 变换管线**：有界 `$defs`/`$ref` 内联（带环检测与膨胀预算上限）、RFC 6901 本地 JSON Pointer 解析（兼容 TypeScript/Zod MCP）、Gemini 可空类型列表转 `nullable: true` 与约束折叠进 `description`，以及 OpenAI/Claude 规范化与可选 `strict=True` 模式。
  - **统一 HTTP 重试策略与 `Retry-After` / 抖动退避**：按状态码严格门控（绝不对确定性 `400`/`401`/`403`/`404` 盲目重试）、尊重 `Retry-After` / `x-should-retry: false`，并对 503 过载恢复加入抖动防惊群。
  - **基于 JSON Schema 的工具参数预校验与 `ModelRetry` 自愈反馈**：用空 `referencing.Registry()` 防远程 `$ref` SSRF、用 `pydantic_core` Rust 线性正则引擎防 MCP 正则 ReDoS、对弱模型双重编码 JSON 字符串自动安全解包，并以紧凑字段路径错误和单工具连续重试上限引导模型自愈。
  - **屏障式 `sequential` 工具调度与非破坏性每轮 `prepare_tools` 钩子**：将状态切换类工具作为并发执行屏障而非整批拒绝对话，并用非破坏性钩子链实现每轮动态可见性裁剪。
- **AgentPark 独立实现与演进**：
  - 严格遵守 AgentPark 的 `CurlHttpTransport` 网络边界，未引入 `pydantic-ai` 的第三方 SDK 封装、Durable Execution 或 22 层 Toolset 类继承，直接原生融入工具内核与 Provider 层。
  - `src/providers/tool_schema_transform.py`、`gemini_function_runtime.py`、`openai_chat_runtime.py`、`claude_chat_runtime.py`
  - `src/providers/provider_errors.py`、`http_retry_advice.py`、`claude_stream_runtime.py`、`gemini_agent.py`、`model_recovery.py`
  - `src/tool/tool_arg_validation.py`、`tool_execution_result.py`、`base_tool.py`、`src/providers/tool_call_execution.py`

---

> 本清单将随 AgentPark 的架构研究与工程演进持续更新。
