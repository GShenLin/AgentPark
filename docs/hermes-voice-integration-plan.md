# Hermes 智能体语音接入准备

日期：2026-10-31。状态：设计准备，尚未实施、未做真实通话验证。

本次仅记录代码落点、边界和验收项，不放开语音入口，不修改运行时代码。

## 1. 接入边界

复用 AgentPark 已有的语音 Provider、通话管理和任务委派流程；Hermes 继续负责文本任务执行。
不要在 Hermes 子进程中启动 CLI 麦克风模式，也不要新增一套音频传输协议。

```text
智能体输入区 / 现有语音 UI
  → 语音 Provider 通话（语音交互）
  → 任务委派事件 / voiceTaskRunner
  → NodeVoiceApi.delegate
  → enqueue_node_instance_pending（保留原访问控制与幂等语义）
  → HarnessNode.on_input → HarnessProcesses → Hermes adapter
  → 智能体完成记录 / 公开进度
  → NodeVoiceApi.task / deliver_update → 语音 Provider 反馈
```

这是“语音助手委派 Hermes 任务”的方案，不等于每句话都由 Hermes 推理。
若以后要求“每句话都直接交给 Hermes，再逐段合成语音”，需另行定义 STT/TTS、分段输出和打断契约；不把两种模式混在本次接入中。

## 2. 已核对的落点与拟议修改

下表的“拟议修改”均未实施；位置用文件和符号定位，避免依赖易变化的行号。

| 层 | 现有位置 / 符号 | 拟议修改或复用方式 |
| --- | --- | --- |
| Hermes 智能体配置 | `nodes/hermes_agent_node.py`：`Node.config_defaults`、`config_schema` | 增加独立语音配置，不混用 Hermes 推理 Provider / model。只对明确支持的智能体启用，不让全部 Harness 自动获得语音能力。 |
| 配置数据契约 | `src/voice_settings.py`：`VoiceSettings`、`NODE_VOICE_DEFAULTS`、`node_voice_settings` | 复用 `voice_provider_id`、`voice_model`、`voice`，继续严格校验。 |
| 动态配置 schema | `nodes/agent_voice_schema.py`：`VOICE_CONFIG_SCHEMA`、`materialize_voice_schema`；`nodes/agent_node_schema.py`；`src/harness/node.py`：`get_config_schema` | 将通用语音 schema 职责迁到共享模块，再由普通 Agent 和 Hermes 显式组合；保留 Provider 可见性过滤，不直接读取未过滤的全量配置。 |
| 前端入口 | `webui/src/components/agent-board/NodeInputDock.vue`：`audioInputEnabled` | 从 `isAgentNode` 判断改为消费后端显式语音能力；不要顺带修改 `goalEnabled`。 |
| 配置 UI | `webui/src/components/agent-board/NodeConfigFields.vue`；`webui/src/voice/voiceSettingsFields.ts` | 复用语音字段及 Provider / 模型 / 音色联动，验证 Hermes schema 下的分组展示与保存。 |
| 通话准入与初始上下文 | `src/web_backend/node_voice.py`：`NodeVoiceApi._context`、`describe`、`start` | 替换 `agent_node` 专属判断，使用共享能力解析；按智能体类型取正确指令，继续执行 Provider 校验及协议协商。 |
| 任务入口 | `src/web_backend/node_voice.py`：`delegate`；`src/web_backend/node_instance_queue.py`：`enqueue_node_instance_pending` | 复用原队列，不直接调用 Hermes adapter；确认 developer-only 执行约束不会被语音路径绕过。 |
| Hermes 执行边界 | `src/harness/node.py`：`on_input`；`src/harness/process_manager.py`：`execute`；`src/harness/adapters/hermes_input.py` | 保留文本 turn / redirect 边界，不向其中塞麦克风流；验证正在执行时的新语音任务关联。 |
| 结果及进度 | `src/web_backend/node_voice.py`：`task`、`deliver_update`；`src/web_backend/node_voice_progress.py`；`webui/src/voice/voiceTaskRunner.ts` | 复用请求级结果查询及两种结果投递路径，验证 Hermes 完成记录、trace_id 和公开工具事件。 |
| 历史同步与结束 | `src/web_backend/node_voice_context.py`；`src/web_backend/node_voice_records.py`；`NodeVoiceApi.finish/end` | 验证智能体公开历史、通话记录与 Hermes 自有会话的衔接；保留结束通话与停止智能体任务的区别。 |

## 3. 先定义的共享契约

建议新增 `src/node_voice_capabilities.py`（拟议文件），集中负责智能体语音能力声明和指令字段映射，而不是在前后端分别维护类型白名单。

- 支持状态是显式能力，不从 `resource:audio` 输入声明推断。
- 初期仅普通 Agent 与 Hermes 显式登记；其他 Harness 保持不支持。
- 普通 Agent 使用 `system_prompt`；Hermes 使用 `instruction`，来源可核对 `src/harness/config.py` 的 `CLI_SCHEMA` / `load_cli_request`。
- 前端拿到的能力只用于显示入口；后端必须独立验证，不能信任浏览器传入的能力值。
- “支持语音”和“配置已就绪”分离：未配置 Provider 不等于智能体不支持；缺配置时明确提示，不能静默选择其他 Provider。
- 智能体能力元数据具体挂到哪个现有返回结构，实施时先核对智能体目录/schema API 和对应 TS 类型；本次尚未确定，不临时扩展无类型字典。
- Provider 是否支持任务委派仍由现有 `provider.delegation` 决定。Hermes 执行依赖委派能力，不能把仅通话成功当作 Hermes 接入成功。

语音配置和智能体推理配置保持独立：更换音色或语音 Provider 不应重置 Hermes 工作目录、推理配置或既有会话。此项需实施测试确认。

## 4. 不能遗漏的语义与安全检查

1. **上下文映射**：现有 `_context` 仅读取 `system_prompt`，必须显式映射 Hermes 的 `instruction`，不可用模糊 fallback 掩盖缺失。
2. **历史边界**：`node_voice_context.py` 读取 AgentPark 智能体公开 user/assistant 记录；这不证明 Hermes 自有会话已收到完整通话转写。明确哪些语音内容仅存为记录、哪些通过任务委派进入 Hermes，避免重复注入。
3. **执行中的追问**：Hermes 开启 `live_user_input`。需要验证语音任务在排队或被当前执行消费后，仍能按 request_id 得到正确完成结果，不能错报取消、串单或只返回上一轮结果。
4. **访问控制**：保留 graph/node/owner 会话隔离、智能体可见性与原执行权限；智能体描述注明 developer access required，实际拦截位置需在实现前补充追踪和测试。
5. **幂等**：保留 delegation_id、请求内容一致性检查和 `voice:{session_id}:{delegation_id}`；网络重试不能重复执行。
6. **进度保密**：只回传公开工具活动；不得播报思考内容、工具秘密参数或 Provider 凭据。
7. **通话生命周期**：结束或断开通话不自动等同于取消已委派的 Hermes 任务；取消智能体任务仍走原控制路径，失败和取消不得报告成功。
8. **附件与屏幕**：文本表示不等于实际音频/图像解码能力。带附件草稿、截图等扩展工具在 Hermes 中需单独验收；未验证前不能承诺完整支持。
9. **网络边界**：复用已有语音传输；如需修改项目 HTTP 请求，仍使用 `CurlHttpTransport`，并运行网络边界测试。

## 5. 实施顺序与验收

### 第一阶段：能力与配置

- 定义共享能力契约和智能体元数据字段；普通 Agent 行为不回退，其他 Harness 不误开放。
- 提取共享语音 schema；Hermes 增加默认值、动态目录与持久化配置。
- 完成后端能力校验和 `instruction` 上下文映射，再让前端消费能力。
- 在 UI 放开前，补齐非 developer、跨智能体/graph/owner 和不支持类型的拒绝测试。

### 第二阶段：任务闭环

- 用可控 Provider / Hermes 替身验证：提交 → 排队 → 执行 → 完成 / 失败 / 取消 → 语音结果回传。
- 覆盖重复 delegation_id、同 ID 不同内容、运行中的第二个任务以及 trace_id 隔离。
- 同时验证客户端 data-channel 回传与服务端 `deliver_update` 路径；不宣称一个路径通过代表全部 Provider 已通过。
- 验证历史增量同步、通话落盘、结束后重拨，以及通话结束后的任务状态。

### 第三阶段：真实通话

- 使用已配置的、支持委派的语音 Provider 和可运行 Hermes 智能体，完成麦克风 → 委派 → Hermes 执行 → 语音反馈。
- 验证断线/重连、停止任务和切换智能体，确认不串音、不重复执行、不越权。
- 语音 Provider 的普通聊天回复与 Hermes 的任务结果在语义上明确区分。

已有回归落点：

- `tests/test_voice_settings.py`、`tests/test_node_voice.py`
- `tests/test_node_voice_context.py`、`tests/test_node_voice_records.py`
- `tests/test_voice_providers.py`、`tests/test_doubao_node_voice.py`、`tests/test_volcengine_rtc_voice.py`
- `webui/src/voice/voiceSettingsFields.test.ts`、`webui/src/voice/voiceProtocol.test.ts`
- `webui/src/voice/voiceRecovery.test.ts`、`webui/src/voice/voiceFailureIsolation.test.ts`

建议新增 `tests/test_hermes_node_voice.py` 覆盖 Hermes 特有配置/指令映射与执行闭环，以及前端智能体语音能力显示测试。
现有测试文件已定位，但本次没有运行测试；未来实现不能仅凭文件存在就认定覆盖充分。

## 6. 本次交付界限

- 已完成：源码落点、复用路径、拟议契约、未验证风险和验收清单。
- 未完成：能力契约编码、运行时接入、测试执行、真实音频联调。
- 不修改 Hermes 上游、不开放功能、不提交或推送版本。
