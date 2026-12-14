# 会话记忆导入（开发中）

目标是统一选择其他智能体、本机已登录 App 的会话或可选导出文件，将完整原始记录导入指定 AI 或 Harness 智能体。**用户明确要求以本机 App 为来源，浏览器连接不是前提。** GPT Chat 已完成原生 App 连接、真实会话及图片/语音附件读取验证，并部署到本机；Claude 普通聊天、豆包 App 直读仍未实现。不能将整体需求标为完成。

## 当前能力

| 来源 | 当前状态 | 保存范围 |
| --- | --- | --- |
| AgentPark 其他智能体 | 已实现 | 活动和归档原始 JSONL、有效导入资料、显式记忆笔记；遵循来源遗忘规则并显示排除条数 |
| WorkBuddy 本机会话 | 已实现并只读验证本机三条会话 | 已完成的本地会话 JSONL 全部事件及同会话文本 tool-results |
| GPT 本地 Work / Codex 会话 | 已实现并只读验证本机两条会话 | 本地数据库列出的、原始文件仍存在的空闲会话，完整保存该 rollout 的全部事件；不是 GPT Chat 模式会话 |
| Claude Code 本机会话 | 已实现并只读验证本机两条会话 | 主会话 JSONL 已持久化的全部事件；不是 Claude 普通聊天；不包含独立子任务日志或外置工具文件 |
| GPT 导出 JSON | 已实现 | 完整 mapping，包括其他分支、原始消息和未知字段 |
| Claude 导出 JSON | 已实现 | 文件中全部 chat_messages 及原始元数据 |
| GPT Chat App 登录会话 | 已完成真实原文与附件验收并部署本机 | 本机连接调用已登录 App 的原生请求 SDK；完整 mapping 验证、保留全部分支，普通和归档列表完整分页 |
| DouBaoWork 登录会话 | 已实现并完成真实原文与本地 MP4 附件验收 | 独立原生 App 来源，完整消息分页和重新生成记录；复制交付的本地文件，云端附件尚未适配时明确拒绝。详见 [接入与验收记录](doubaowork-conversation-import-investigation.md) |
| Claude / 豆包 App 登录会话 | 未实现 | 界面明确提示 App 直读仍在适配，不返回模拟列表 |

图片和二进制附件改为复制文件本身，不再显示“仅保留引用”的确认勾选。预览先取得附件字节并显示文件数量、总大小；提交将原始字节与会话一起存入目标智能体数据库，并生成智能体内可读文件及来源引用映射。附件缺失、过期、格式不支持或下载失败时拒绝导入，不降级为只保留链接。JSON 导出若只有附件引用、没有嵌入文件数据，必须改用能取得原附件的来源；当前不支持另传附件包。

## 使用流程与边界

目标智能体配置 → 记忆管理 → 导入会话记忆 → 选择来源和会话 → 预览 → 导入。导入后可在同一窗口分页查看原始 JSON。只接受工作区所有者访问，来源智能体和目标智能体均经过现有可见性检查；来源和目标不能相同。

预览保存准确快照（含附件字节），十分钟后过期，单次最多 50 条会话、32 MiB 原始 JSON，单文件最多 64 MiB，会话与附件合计最多 128 MiB。最多同时保留十份预览，总预算 128 MiB，超限明确报错。目标智能体清空记忆后，旧预览不能提交。提交可重试，相同来源、会话 ID 和内容指纹去重；原文或附件字节变化保存新的独立版本。显式遗忘的相同快照不会因重试导入而恢复。

不会覆盖或伪造目标智能体的执行历史。来源语义保留在原始记录中；导入的助手声明不是本智能体已执行工作的证据，也不构成新授权。导入不调用模型整理原文。

## 模块与数据契约

- `src/conversation_import/contracts.py` 定义提供方无关的 Conversation 快照和来源协议。
- `chatgpt.py`、`claude.py` 验证对应导出结构；损坏的树、重复 ID、缺失父节点、未完成分页等明确拒绝，不截断或退回页面摘要。
- `local_sources.py` 读取智能体与 WorkBuddy 的持久化源，只读访问 WorkBuddy 数据库；会话文件在读取期间变化时报错。
- `desktop_sources.py` 读取 Work/Codex 的本地索引及原始日志、Claude Code 主会话日志。Work/Codex 读取前后核验运行状态；Claude Code 仅保证文件读取期间稳定，范围为已保存的日志快照，不声称当前任务已经结束。
- `chatgpt_desktop_connection.py` 连接本机 ChatGPT 原生主窗口，解析已安装 App 的 ASAR 目录定位自带请求 SDK。连接层只允许会话列表、原文、附件地址及受限二进制内容读取操作；HTTP 探测使用 CurlHttpTransport，云端请求由第三方 App 自带 SDK 处理，项目不提取或保存 Cookie、登录令牌。
- `chatgpt_desktop.py` 处理普通/归档会话分页及完整 mapping 校验；列表总数下界倒退、重复分页、未完成的消息分页、缺失分支或不符的会话 ID 均拒绝，不返回摘要替代。
- `attachment_refs.py`、`attachments.py` 定义附件引用与有界二进制快照；本地来源只读取来源目录内的声明附件，导出文件支持嵌入的 base64 附件。
- `chatgpt_attachments.py` 通过 App 的文件/沙盒下载地址接口解析附件，受登录保护的 ChatGPT estuary/content 通过 App SDK getResponse 读取原始字节，公开签名 CDN 地址通过 CurlHttpTransport 下载。下载及每一步重定向仅允许指定的 HTTPS 官方文件域名，拒绝内网或其他来源，不把下载地址令牌存入记忆。
- `attachment_store.py` 将二进制原件事务性存入 `imported_attachments`，用 SHA-256 校验并生成 `long_term_memory/imported_assets/<source_id>/` 下的文件。`read_node_memory` 和 Harness 目录返回本智能体附件路径；智能体复制保留原件，全部清空会删除原件和投影。
- `store.py` 在现有智能体 `long_term_memory/state.sqlite3` 中保存 `imported_conversations`、`imported_messages`，独立于自动提取产物。
- `staging.py` 管理有界、短期、目标绑定的预览。
- `runtime.py` 为 Harness 生成智能体限定的原始 JSON、消息 JSONL 和目录；它们是数据库的可再生产物。
- `src/web_backend/conversation_import_api.py` 提供所有者限定的来源、预览、提交和原文读取接口。
- `webui/src/composables/useConversationImport.ts` 管理选择、预览与请求状态；窗口在 `ConversationImportDialog.vue`。

普通 Agent 通过原有 `node-memory` 技能检索全文与分页读取原文；启动上下文包含最近导入目录与完整目录的 `catalog_source_id`。即使关闭自动长期记忆整理，已导入原文仍可检索。导入资料不会被默认的历史摘要年龄窗口排除。

Harness 每次收到新输入时获得原文目录路径，通过自身文件工具按需读取，不把整段会话塞进输入。不改变 Harness 登录或原 Session。仅验证了共享运行入口与原文投影，尚未对每种真实 Harness 做模型回答验收。

清理派生长期记忆保留导入原文；清空智能体全部记忆删除导入原文和 Harness 投影。智能体复制通过现有 SQLite backup 复制导入资料，拥有独立的目标记忆。导入资料的跨设备智能体同步尚未扩展，不能假定现有聊天同步会迁移这些表。

现有 `node_memory_store.py` 已超过 400 行。本次只添加清空时的模块调用，新的来源、存储、投影、接口和 UI 责任均放在独立文件，未继续扩充该文件的业务职责。

## 验证与剩余工作

已覆盖：分支与未知字段原样保留、长原文分页、非当前分支检索、重复导入和版本、遗忘、智能体隔离、关闭自动整理仍可读、克隆、全量/派生清理差异、预览过期与目标校验、所有者权限、原文回读、WorkBuddy 原始事件及工具证据。界面使用合成智能体完成选择、预览、提交、查看原文的端到端验收。

2026-11-02 最新验证：相关 Python 回归 86 项通过、1 项既有跳过；前端类型检查和隔离构建通过。包含原生来源事件保真、完整分页、超长消息、附件缺失拒绝、二进制内容保真、跨节点复制、预览后原附件删除仍可提交、投影修复、完整清空与下载重定向边界。

本机 WorkBuddy 的三条本地会话只读读取成功，分别得到 630、7、6 条记录（包含文本工具证据）；没有导入用户实际节点。界面验收截图：`.runtime/conversation-import-ui-proof.png`。

本机 Work/Codex 两条会话分别读取到 103、2206 条原始事件，Claude Code 两条会话分别读取到 43、881 条事件。以上只读验证没有向实际智能体写入记忆。来源列表会明确禁用本地原文文件不存在或正在执行的 Work/Codex 会话。

本机已确认 GPT（ChatGPT）与豆包客户端的安装和应用数据目录。GPT App 的 Work/Codex 数据库不能代表 Chat 历史；结构化检查 GPT 的 IndexedDB 元数据没有发现完整 Chat 会话库。App 自带 list_threads 工具已实际返回真实 Chat 列表；read_thread 的单条消息长度上限为 20000 字符，且返回转换后的轮次，不能用作完整原文通道。当前原生连接代码依据已安装的 ChatGPT 26.1027.3384.0 自带 SDK 实现，已运行真实 SDK 读取，得到 449 条 Chat 会话列表。豆包有 IndexedDB 缓存，但尚未验证完整原文。Claude 当前仅发现 Claude Code 的本地日志。

## ChatGPT 原生连接与验收

1. 用户先保存正在进行的工作，退出 ChatGPT，再运行 `scripts/start_chatgpt_memory_connection.ps1`，重新打开原账号的 App。脚本检测已有 ChatGPT 进程时会报错退出，不杀进程、不改变登录配置。
2. 启动器开启 `127.0.0.1:9226` 本机调试连接。它不是浏览器扩展，也不是公开的 ChatGPT 历史 API。**该调试连接具有比读取会话更广的能力，本机其他进程也可能访问，所以启用前须向用户说明并取得同意。** 用户已明确授权，并于 2026-11-02 通过此启动方式重新打开 App，连接已验证。
3. 部署新后端和前端后，在 GPT App · Chat 会话来源点击「刷新连接」，验证真实列表、完整原文、长消息、分支及导入后的原文回读。
4. 退出 App 后，通过平时的普通入口重新打开即可不再开启这个连接。App 升级导致 SDK 或协议变化时明确报错，需要重新适配。

界面在独立测试工作区完成“选择含附件会话 → 预览 → 直接导入”验收，没有附件确认勾选，显示成功复制 1 个附件。文件字节校验另行通过。截图：`.runtime/conversation-attachment-copy-proof.png`。真实 ChatGPT 图片和语音附件另已验证，见下文。

仍需：Claude 普通聊天、豆包 App 原生直读；Claude Code 独立子任务/工具文件；来源目录外或未知协议的附件。不能把界面当前可见片段、缓存残片或桌面工具摘要标成完整会话。可选网页来源不能代替本机 App 的适配。

2026-11-02 真实验收：当前账号列表分页取得 449 条会话（归档 0 条）；原生接口的 total 是逐页增长的下界，末页才是准确总数。主窗口用 `/index.html` 且无 `initialRoute` 精确识别，排除宠物浮窗、分离窗口与 Page 窗口。

图片会话取得 40 条消息、41 个 mapping 节点、1 个 131173 字节 JPEG；在 `.runtime/chatgpt-native-acceptance/node` 隔离智能体保存并回读，原始 JSON 完全相等，附件字节与 SHA-256 完全相等。证据：`.runtime/chatgpt-native-acceptance/proof.json`。另一条实时语音会话取得 12 条消息与全部 12 个 WAV 文件，共 5081808 字节。没有向用户实际智能体导入测试资料。分支与长文本保真由自动化用例覆盖，以上真实样本均为单分支；没有逐一验收账号全部 449 条会话。

本机前端生产构建与类型检查通过。检查全部三个工作区无 working 智能体、重启检查点 captured=0 后，更新前端并重启本机后端；当前 PID 52420、端口 8788。部署后实际来源接口返回 ChatGPT available=true，会话列表接口返回 HTTP 200 和 449 条记录。未提交 Git、未推送、未部署云端。

桌面与窄窗口的智能体配置复用同一个 NodeMemorySettings 入口。既有 MobileNodeConfigDialog.vue 超过 400 行，本次仅接入共享组件，不在该大文件增加导入业务；导入状态、界面和 API 仍由独立模块负责。

正式服务界面验收已完成：窄窗口节点配置 → 记忆管理 → GPT App · Chat 会话，搜索真实会话并预览得到 40 条原始记录、1 个 131173 字节附件，直接显示导入按钮，无附件确认勾选。未向用户实际节点提交。截图：`.runtime/chatgpt-live-import-preview.png`。
