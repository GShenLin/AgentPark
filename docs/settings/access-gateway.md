# 权限与公共模型网关

平台管理权限、Agent 工具权限、设备共享和模型网关 Key 属于不同边界。开放模型接口不自动开放 Graph 管理；模型能力配置也不替代执行授权。整体关系见[平台概念](../platform-concepts.md)与[架构](../architecture/agentpark-architecture-overview.md)。

[Settings 索引](README.md) · [设备互联](connectivity.md)

<a id="authorization"></a>
## 权限 / Authorization

入口：**Settings → 权限**，策略保存在 `.auth/access-control.json`。这里管理访问身份和非 Developer 的工具过滤，不是模型服务的 OAuth 登录。

### 用户列表

普通远程客户端首次访问会登记用户名及客户端/IP，同用户名的设备归入同一用户。表单显示：

| 字段/按钮 | 用途 |
| --- | --- |
| Username | 用户显示身份与归属名称；修改后保存 |
| Developer | 是否保留开发者级智能体配置工具及相关权限 |
| Clients / IP | 已登记客户端标识和地址，帮助核对来源 |
| Last access | 最近访问记录 |
| Delete | 移除该用户记录；不删除其机器或 Graph 数据 |
| Reload / Save | 重新读取策略 / 保存当前策略 |

操作流程：先用远程浏览器访问并登记用户名，再从本机权限页找到用户，核对客户端记录，按需要调整 Developer 和工具过滤并保存，最后在远程端新任务中验证。

本机访问视作 Developer。普通 IP 访问、已授权设备之间的 P2P 调用、云端管理员打开的 Board，具有不同身份来源。云端管理员 Board 按专用拥有者身份管理设备；后端之间共享请求仍受非 Developer 和共享权限约束。

### 非 Developer 过滤工具

1. 在工具列表勾选要对非 Developer 隐藏的工具模块或函数。
2. 已注册列表之外的精确名称，可通过 Additional tool 输入后添加。
3. 点击本面板 Save。
4. 从对应远程身份发起新消息，查看实际允许的工具与拒绝原因。

这里的勾选表示“过滤”，不是“授予”。Developer 不应用这组过滤；Provider 的 private 属性、公开 Graph/智能体规则、共享权限和不同 Harness 的执行权限还会分别约束请求。

该面板管理本机工作台设备账号与普通远程用户访问策略。**个人账号访问权限**（电脑主人将已绑定个人账号设为只读或恢复可操作）则在 **左下角头像 → 设备互联 → 访问本机的账号** 中管理，详见 [个人账号说明](../personal-accounts.md) 与 [设备互联](connectivity.md)。删除用户名记录不等于回滚已经排队的任务；对执行中的任务应使用智能体停止操作。

<a id="gateway"></a>
## 网关设置 / Gateway Settings

在桌面工作台点击左下角头像（或左侧工作台目录）选择 **网关设置**，手机端从「发现」或「我的」打开。外部模型客户端可通过 AgentPark 请求选定模型提供商。模型映射保存在 `config/publicGateway.json`，网关 Key 管理数据在 `.auth/gateway/keys.json`。

### 1. 启用与配置公开模型

1. 先在模型提供商中配置并验证上游账号及模型。
2. 打开 Gateway，勾选 Enable 和是否 Require API Key。
3. 添加 Provider Group，选择 Provider。
4. 在「模型提供商」里选择并保存账号。网关的新请求自动使用对应 Provider 的账号。
5. 填 Public model IDs，选择允许协议，启用该组。
6. 点击网关页的保存选项；有 Unsaved 标记时测试仍按已保存配置执行。

| 字段 | 含义 |
| --- | --- |
| Enable | 开放/关闭公共模型网关 |
| Require API Key | 外部调用是否要求 Endpoint Key |
| Provider | 请求使用哪个本地连接与凭据 |
| Enabled | 该组模型是否允许访问 |
| Public model IDs | 外部请求的模型 ID，按实际上游模型名称填写 |
| Protocols | 该组允许的客户端协议，仅显示当前 Provider 可支持的集合 |

同一组可有多个模型 ID，共用连接和账号。图片协议明确使用请求中的实际模型名，不把它当作 Provider 默认模型的任意别名。不要将未知或重复的模型 ID 当作自定义路由规则。

### 2. 网关协议与地址

外部客户端的 Base URL 使用实际可达的 AgentPark 地址加 `/v1`，例如本机 `http://127.0.0.1:8766/v1`。页面显示的地址来自浏览器 origin；从云端 P2P Board 打开时，不能据此推断同一个 origin 已提供普通 HTTP 模型代理。外部客户端需有能直接到达网关的 HTTP(S) 入口。

| 接口 | 作用 |
| --- | --- |
| `GET /v1/models` | 列出公开模型 |
| `POST /v1/responses` | Responses 对话入口 |
| `POST /v1/chat/completions` | Chat Completions 对话入口 |
| `POST /v1/messages` | Anthropic Messages 形式入口 |
| `POST /v1/images/generations` | JSON 图片生成 |
| `POST /v1/images/edits` | JSON 图片编辑 |

对话协议按网关适配器处理；图片仅对实现对应 wire contract 的 Provider 开放，不因某个服务能生成图就宣称兼容 Images API。图片编辑当前用 JSON `images` 数组，不接受 multipart，也不读取网关主机本地路径。

### 3. Endpoint Key

1. 填 Key name。
2. Custom value 留空由服务生成，或填明确的自定义 Key。
3. 点击添加，立即复制返回的完整 Key；常规列表只显示元数据和前缀。
4. 在外部客户端配置独立网关 Key，而不是泄露上游 OAuth token 或真实服务 Key。
5. 不再使用时删除对应 Key，持有它的客户端后续请求将失败。

Key 添加/删除是独立即时操作，不随模型草稿的丢弃操作撤回。Require API Key 开启时，外部 OpenAI 兼容客户端按 Bearer Key 配置；具体协议头由客户端和入口适配负责。

### 4. 内置请求测试

1. 先保存网关配置，确保有启用的公开模型。
2. 在测试区选模型和允许协议，填写短提示词。
3. 图片编辑还需可用参考图 URL 或 data URL。
4. 点击 Test，查看 HTTP 状态、JSON、生成图片或原始错误。
5. 再从实际外部客户端验证 Base URL、Key、模型与协议。

测试会真实请求上游并可能产生费用。设置页内部测试成功，不等于外部网络入口、外部 Key 和客户端格式已经验证成功。Source unavailable 应先修复对应 Provider，而不是重复添加模型组。

OpenAI OAuth 对话请求在上游返回 HTTP 401、尚未输出内容时，会在同一绑定账号上续期并重试一次；不会切换账号，也不会重放已经开始输出的请求。若上游拒绝刷新令牌，AgentPark 会读取后端本机 Codex 的文件凭据，核对用户与工作区后自动更新绑定账号，继续原请求。若本机没有可用的同账号凭据，请在模型提供商中重新登录该账号。测试界面的 HTTP 502 包含上游 HTTP 401 时，失败来自上游账号认证，而非公共网关 Endpoint Key。网关同时透传上游重试提示头（如 `Retry-After`），并支持 DeepSeek / 豆包（火山方舟）等已接入的 OAuth 提供商。

在网关机器上切换并保存 Provider 的 ChatGPT 账号后，局域网客户端可以用原 Endpoint Key 和模型继续聊天。下一条请求使用新账号。对于通过 `/v1/responses` 回传消息历史的客户端，如果新账号在输出前返回 `invalid_encrypted_content`，网关会保留消息、工具调用和工具结果，移除历史中的加密推理项，在新账号上重新请求一次。仅凭旧账号的响应 ID 或加密压缩记录，网关无法还原原文。

<a id="gateway-503"></a>
### 4.5 503 备用路由（503 Alternate Egress）

在网关设置的 **503 备用路由** 标签页中，可以实时查看已互联设备的模型请求数、排队数、活动隧道与容量，以及最近 100 条故障转移记录（本机保留最近 2000 条）：

- 当上游返回 HTTP `503` 或结构化 `server_is_overloaded` 且尚未输出内容或启动工具时，符合条件的公网 HTTPS `443` 请求（OpenAI Responses HTTP/SSE 与公共网关 HTTPS 对话请求）可通过已建立云端或局域网互联的对等设备转发加密 TCP 出口；发起端保留原模型、账号与 HTTPS 证书校验。
- 若公共网关最终仍向智能体返回 `503`，智能体会继续按每 **5 秒**自动重试并展示倒计时。详见 [模型请求备用出口](../peer-network.md#模型请求备用出口)。

<a id="billing"></a>
### 5. 账单明细与排错

在桌面工作台点击左下角头像（或左侧工作台目录）选择 **账单明细**，手机端从「发现」或「我的」打开。表头可选择月份、统计维度、视图、统计对象和模型。点击「日期范围」可指定起止日期，表尾合计随筛选更新。点击「今日任务」、每日用量中的日期或设备用量数字，可查看当日的任务消耗。展开任务可查看各模型的 Token 和请求数。本网关的外部请求按请求编号列出，共享设备的任务按任务编号展示。

要比较使用同一个模型账号的设备，在「统计维度」中选「同账号设备用量」，再选择月份和模型提供商账号。「设备用量」按天列出每台设备的用量，表底显示本月合计。点击某天的用量可按模型查看明细。显示的是 AgentPark 收到的 Token 用量和请求数。

报表按设备公钥编号识别工作台，自动列出同一协调服务中已互联设备与本机登记的局域网设备。在每台要分享账单的设备上，打开 **设备互联**，在对应设备的共享授权中勾选 **共享本机用量账单（`share_billing`）** 并保存。报表会标出离线、待授权或读取失败的设备，合计只包含已读取的用量。外部客户端直接请求网关时，按网关记录的连接来源地址分组，多台客户端共用同一地址时计入同一列。

用量按服务端日期归档。每行按日期、统计对象和模型汇总请求数、输入、输出、缓存输入、总 Token 及未回传用量的请求数。已有记录仍计入设备用量。

| 现象 | 先检查 |
| --- | --- |
| 401 | 网关 Require Key、使用的 Endpoint Key，以及上游账号授权，区分错误来自哪一层 |
| 模型不可用 | 已保存且启用、ID 与协议正确、Provider 无 source error |
| 图片编辑失败 | JSON images 格式、参考图可访问、不是 multipart 或主机路径 |
| 内部成功、外部失败 | 外部 Base URL 是否真实可达、是否用错浏览器 P2P origin、请求格式与 Key |
| 用量为部分/缺失 | 上游是否返回 usage；结合请求日志查看，不用零值推断免费 |

访问日志在 `.runtime/public-gateway-access.log`，通过响应 `x-request-id` 关联请求路径、状态与耗时。图片协议与边界见 [网关图片](../public-gateway-images.md)。
