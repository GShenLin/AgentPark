# Settings 使用手册

[中文介绍](../../README.zh.md) · [GettingStart](../GettingStart.md) · [Docs 索引](../README.md)

Settings 是配置 AgentPark 模型连接、运行时、能力、协作策略、界面偏好与运维诊断的集中入口。建议先读 [平台概念](../platform-concepts.md) 理解核心对象边界，再按本手册查找对应入口与保存方式。下表保留各面板的内部 `ID`，方便在中英文界面下精准定位。

## 1. 头像菜单与工作台目录

### 左下角头像菜单（桌面端） / 「我的」（手机端）

| 入口 | ID | 用途与详细说明 |
| --- | --- | --- |
| **设备互联** | `peer-network` | [设备中心、局域网直连、访问账号、共享与远程执行](connectivity.md#peer-network) |
| **模型提供商** | `model-provider` | [11 种 Provider、OAuth / 套餐 / 原生 CLI 账号、模型与协议](models.md#model-provider) |
| **账单明细** | `billing` | [按日/模型/同账号跨设备 Token 与请求用量汇总](access-gateway.md#billing) |
| **网关设置** | `gateway` | [公共模型网关、Endpoint Key、内置测试与 503 备用路由](access-gateway.md#gateway) |
| **偏好设置** | `preferences` | [桌面/手机皮肤、字体、语音入口、队列发送、进度显示与高级皮肤编辑](events-theme.md#preferences) |
| **系统设置** | — | 打开右侧完整设置工作区（详见下节） |
| **切换账号** | — | 个人账号登录、切换与扫码绑定（见 [个人账号说明](../personal-accounts.md)） |
| **软件更新** | `software-update` | Windows 便携版一键校验签名并原地升级（见 [Windows 更新](../windows-update.md)） |

### 左侧工作台目录（手机端在「发现」）

| 入口 | 用途与详细说明 |
| --- | --- |
| **技能管理** | [加载来源、说明、依赖、分类整理、回收与恢复](skills.md) |
| **专家预设** | [预设字段、指令、能力、事件元数据与本机模型映射](presets-companion.md#node-presets) |
| **定时任务** | [创建、编辑、暂停与查看 AI 智能体的 Cron 定时任务](../workflows.md) |
| **网关设置 / 账单明细** | 也可从工作台目录或手机端「发现」直接进入（见 [权限与公共网关](access-gateway.md)） |

## 2. 系统设置侧栏完整对照

| 分组 | 入口名称 | ID | 用途与详细说明 |
| --- | --- | --- | --- |
| **模型与 Agent** | 本地服务 / LocalModel | `local-model` | [本机服务登记、进程启停、Strata 与 ComfyUI](local-services.md) |
| **模型与 Agent** | 上下文压缩 | `context-compaction` | [自有智能体对话历史预算与后台摘要策略](defaults.md#当前对话上下文) |
| **模型与 Agent** | 智能体长期记忆 | `long-term-memory` | [单任务提取、多来源合成、预算与周期策略](defaults.md#智能体长期记忆) |
| **模型与 Agent** | 默认设置（含「伴侣」标签页） | `defaults` / `companion` | [存储、粘贴预设、任务完成提醒、新建/子智能体默认模型、布局与网络](defaults.md) · [Companion 设置](presets-companion.md#companion) |
| **工具与知识** | 分组 / Group | `group` | [协作组任务推进自动通知与协作提示词](groups.md) |
| **工具与知识** | Harness与工具包管理 / Harness | `harness` | [10 个 Provider Harness 与 10 个 ACP 目标的检查、安装与升级](models.md#harness) |
| **工具与知识** | 工具 / Toolset | `toolsets` | [工具集合、成员管理与工具提示词覆盖](toolsets.md) |
| **工具与知识** | MCP 服务器 | `mcp-servers` | [本地子进程与远程 MCP 服务器登记与管理](defaults.md#mcp-服务器) |
| **工具与知识** | 知识库 / Knowledge | `knowledge` | [文件夹知识库、自动专属库、Embedding、扫描、合并与 MCP 开放](knowledge.md) |
| **连接与权限** | 账号管理 / 权限 | `authorization` | [工作台设备账号、远程用户、Developer 身份与工具过滤](access-gateway.md#authorization) |
| **连接与权限** | 记忆同步 | `node-sync` | [单智能体或整图预览冲突、增量提交与断点续传](connectivity.md#node-sync) |
| **运行与诊断** | 提供商测试 / Test | `provider-test` | [模型目录发现、协议参数探测与结果诊断](diagnostics.md#provider-test) |
| **运行与诊断** | 压力测试 / Pressure | `pressure` | [实时并发、排队、RPM/TPM 限流与峰值监控](diagnostics.md#pressure) |
| **运行与诊断** | 工具统计 / Statistics | `tool-stats` | [全链路执行审计、工具成功率、模型轮次与记忆清理](diagnostics.md#statistics) |
| **运行与诊断** | 运行事件 / Runtime Events | `events` | [事件处理规则、文件变更过滤、上下文 TTL 与编译诊断](events-theme.md#runtime-events) |
| **界面与系统** | 偏好设置 / 高级皮肤编辑 | `preferences` / `theme` | [皮肤外观、手机皮肤、字体、发送偏好与面板级主题编辑](events-theme.md#preferences) |
| **界面与系统** | 显示语言 | `language` | 切换中英文工作台界面语言 |
| **界面与系统** | 软件更新 / 退出 | `software-update` / `exit` | [Windows 便携版更新](../windows-update.md) · [安全退出与重启](diagnostics.md#exit) |

> 注：语音字段按能力在模型与智能体配置中显示，豆包音色管理嵌入对应 Provider 表单；高级主题编辑器（`theme`）从「偏好设置 → 高级皮肤编辑」进入，不再单独占用系统设置一级侧栏。

## 3. 保存与生效方式速查

| 面板 | 保存 / 执行按钮 | 生效时机 |
| --- | --- | --- |
| 分组、Toolset、模型提供商、默认设置、伴侣、上下文压缩、长期记忆、MCP | 页顶 **保存** | 后续新请求与新执行读取；修改记忆目录、监听地址或代理后需重启 |
| 运行事件 | 页顶 **应用** | 校验并编译应用规则；失败时查看编译诊断 |
| 偏好设置 / 高级皮肤编辑 | 即时切换或页顶 **保存** / Load Preset | 立即更新界面主题，无需重启后端 |
| 专家预设 | **Save Profile** | 影响后续基于该预设新建的智能体与按 ID 引用的后台推理 |
| 网关设置 | 保存选项（Endpoint Key 添加/删除即时提交） | 网关选项与公开模型需保存后生效 |
| 本地服务、知识库、技能、设备互联、权限 | 各面板独立操作按钮 | 以作业完成状态与接口返回为准 |
| 提供商测试、Harness与工具包管理 | 测试 / 安装 / 升级按钮 | 发起后台作业，等待完成并核对日志输出 |

> 「高级 JSON」编辑的是当前草稿，「格式化」仅整理文本，最终仍需点击 **保存** 或 **应用**；「重新加载」会从磁盘重读并丢弃未保存修改。

## 4. 推荐首次配置顺序

1. **模型提供商**：配置至少一个可用 Provider、授权（API Key / OAuth / 原生 CLI 同步）与模型列表。
2. **创建并验证智能体**：在画板或侧栏新建普通 AI 智能体，完成一次测试对话。
3. **默认设置、伴侣、上下文压缩与长期记忆**：设定本机默认模型、后台摘要与记忆预设，以及任务完成提醒方式。
4. **能力装配**：按需挂载 Toolset、Skill、MCP 服务器、知识库或安装所需 Harness / ACP 目标。
5. **流程与协作**：在画板配置连线或按 `G` 建协作组，并在 **分组** 设置通知策略。
6. **跨端与治理**：按需配置个人账号、设备互联、公共网关、503 备用路由，并通过 **工具统计** 审计真实执行。

源码依据：`webui/src/components/settings/SettingsPage.vue`、`webui/src/components/settings/settingsSections.ts`、`webui/src/workspaceDirectoryFeatures.ts` 与后端 `SETTINGS_SECTIONS`。
