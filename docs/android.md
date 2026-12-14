# Android 独立客户端与 APK 构建

[中文介绍](../README.zh.md) · [个人账号](personal-accounts.md) · [设备消息](device-chat.md) · [文档索引](README.md)

<p align="center">
  <img src="assets/ui-mobile-workspace.png" alt="AgentPark 移动端工作台 — 会话、对话与设备切换" width="100%" />
</p>

## 架构与定位

从 `0.4.0` 起，`android/` 不再只是远程网页壳，而是**可独立运行智能体并参与 P2P 设备互联的完整 AgentPark 独立端**（当前版本 **`0.4.9`，versionCode 35**）：

```mermaid
flowchart TB
  UI["WebView 双模工作台（本机工作台 127.0.0.1 / 远程设备中心 HTTPS）"]
  UI <-->|回环 HTTP + WebMessagePort 通知/绑定| SVC["AgentParkRuntimeService（前台保活 dataSync）"]
  SVC --> PY["Chaquopy 内嵌 Python 3.12 后端\nFastAPI · 智能体调度 · SQLite 知识库 · Cron · DeviceChat"]
  PY --> HTTP["AndroidHttpBridge\n（原生 HttpURLConnection + 自定义 CA / SPKI）"]
  PY --> RTC["AndroidRtcBridge\n（原生 Google libwebrtc DataChannel）"]
  RTC <-->|E2EE P2P / TURN| PEER["电脑工作台 / 其他手机 / 设备中心"]
```

- **内嵌 Python 3.12 后端（Chaquopy）**：打包 `src/`、`nodes/`、`functions/`、WebUI 静态资源、内置 Skills、专家预设与已验签的公开默认配置及根证书，直接在手机应用沙盒内运行 FastAPI + Graph 调度 + 自有智能体 + SQLite 知识库 + 定时任务 + `PeerNetworkService` + `DeviceChat`。
- **内置技能自动初始化**：启动时自动将只读资产包中的 `.agents/skills/*` 原子初始化到手机可写工作区，同时保留用户已修改过的技能。
- **原生前台保活服务（`AgentParkRuntimeService`）**：以 `foregroundServiceType="dataSync"` 常驻前台通知，切后台或息屏时持续保持运行中的智能体任务、503 自动重试、设备消息与 P2P 连接在线。
- **原生 HTTP/SSE 与 WebRTC 桥接**：
  - `AndroidHttpBridge` 接入 `CurlHttpTransport` 平台后端，使用 Android 原生 `HttpURLConnection`/`HttpsURLConnection` 执行模型请求、SSE 流式输出、自定义 CA 与 SPKI 公钥固定，无需系统 `curl`。
  - `AndroidRtcBridge` 基于 `io.github.webrtc-sdk:android`（原生 Google `libwebrtc`）接入 `src/peer_network/rtc_backend.py`，无需交叉编译 `aiortc`/FFmpeg 即可与桌面端及云端浏览器互通 WebRTC DataChannel。
- **独立设备身份与双向互联**：
  - 手机持有持久化 Ed25519 设备身份（保存在应用私有工作区 `.auth/peer-network/identity.json`）、独立设备名称与 64 位 `peer_id`。
  - 支持与电脑及其他手机互发 **设备消息**（私聊/群聊、头像、消息撤回、已读回执，详见 [设备消息手册](device-chat.md)）、通过 `peer_network_tools` 跨设备协作，并允许授权的电脑反向打开手机工作台。
- **本机与远程双模无缝切换**：
  - 默认启动直达**手机本机工作台**（`http://127.0.0.1:<port>/`，明文 HTTP 仅限回环放行）。
  - 在「我的 → 更换设备 / 远程设备中心」可随时切换到远程电脑工作台，并随时一键「返回手机本机工作台」。
- **消息通知与界面体验**：
  - 在「我的 → 消息通知」管理 Android 通知权限。在线时智能体会话回复与设备聊天未读消息会推送到系统通知栏，点击直达对应设备与会话（远程工作台离线时不提供系统推送）。
  - 模型遇到 HTTP `503` 或 `server_is_overloaded` 过载时，手机端会话页面同步展示「等待模型恢复」与 5 秒自动重试倒计时，保留本轮进度并支持随时停止。
  - 在「我的 → 偏好设置」中支持配置移动端皮肤外观（跟随电脑或独立手机皮肤）、字体大小与队列发送方式。

<p align="center">
  <img src="assets/cross-device-mesh.png" alt="AgentPark 跨端互联与 Android 独立节点架构" width="100%" />
</p>

## 在手机本机创建智能体

手机本机拥有独立的模型提供商配置。进入「我的 → 模型提供商」添加服务或登录账号后，即可直接在手机创建智能体。在设备列表中点击自己的手机会自动直达手机本机工作台。

内置 30 个智能体模板在手机端按运行边界清晰区分：

| 分类 | 可用模板与运行条件 |
| --- | --- |
| **手机本机直接可用（19 类）** | **AI 智能体**（配置手机可达的模型与凭据即可）；**流程与调度类**（手动触发、间隔触发、定时触发、事件分发、循环、多路合并、固定回复、回显、追加文本、输入输出测试、保存文件）；**工具与通道类**（命令执行、频道发送、频道接收，依赖对应环境或服务）；**媒体生成类**（三维生成、模型贴图、视频换人、图像抠图，需对应服务与额度，抠图另有魔棒模式）。 |
| **需外部桌面运行环境（11 类）** | ACP、Antigravity、Claude Code、Codex、DeepSeek Harness、Gemini CLI、Hermes、MiniMax Code、OpenClaw、OpenCode 和 Pi。手机端创建菜单会明确标出外部运行环境依赖；需要时可从设备目录切换至已安装对应 CLI 的电脑使用。 |

### 模型账号与授权方式

| 服务商 | 手机端接入方式 |
| --- | --- |
| **ChatGPT（套餐 OAuth）** | 通过开源本机应用动态注册 + 系统浏览器 PKCE + 回环回调完成登录，自动拉取账号可用模型列表并经公开 Responses API 推理。[注册与登录](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) · [模型与推理](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference) |
| **DeepSeek、Kimi、智谱** | 使用对应开放平台或套餐的个人 API Key（本机保存密钥别名）；可用模型与功能以所选端点为准。[DeepSeek](https://api-docs.deepseek.com/) · [Kimi](https://www.kimi.com/en/help/kimi-code/membership-guide) · [智谱](https://zcode.z.ai/en/docs/configuration) |
| **豆包 / 火山方舟、通义千问、MiniMax** | 使用各平台 API Key 及对应地域/套餐端点；方舟选 `doubao` 适配器，OpenAI 兼容接口选 `openai` 适配器。[方舟](https://docs.volcengine.com/docs/ark/base-url-and-authentication?lang=zh) · [千问](https://github.com/QwenLM/qwen-code/blob/main/docs/users/configuration/auth.md) · [MiniMax](https://platform.minimax.io/subscribe/token-plan) |
| **Claude、Gemini、Grok** | 手机本机以独立模型提供商接入时，使用各自开发者 API Key 与配额。[Claude](https://platform.claude.com/docs/en/manage-claude/authentication) · [xAI](https://docs.x.ai/) |
| **Agnes、Hyper3D** | 使用服务商鉴权 API（Hyper3D 用于 3D 任务）。[Agnes](https://github.com/AgnesAI-Labs/skills) · [Hyper3D](https://docs.hyper3d.ai/en/get-started/quick-start) |
| **alpha_matting、WorkBuddy** | `alpha_matting` 依赖本机回环抠图服务（APK 不内置）；WorkBuddy 依赖桌面 CLI 或 ACP。 |

> 模板创建、账号授权、模型列表拉取和实际模型响应是四项独立检查；请使用真实有效账号完成首轮对话验证。

## 安装、安全与个人账号自动绑定

- **安装包规格**：包名 `app.agentpark.mobile`，当前版本 **`0.4.9`（versionCode 35）**，最低 Android 8.0 / API 26，compile/target SDK 34，默认 ABI `arm64-v8a`（模拟器构建可传 `-Pagentpark.abiFilters=arm64-v8a,x86_64`）。
- **个人账号登录自动添加本机**：在「我的 → 切换账号」登录个人账号后，手机通过受信任 `WebMessagePort` 自动签发一次性绑定码并将本机注册到该账号的设备列表；重复登录复用同一设备记录，退出登录后设备页仅显示本机。详见 [个人账号说明](personal-accounts.md)。
- **传输与打包安全**：
  - `network_security_config.xml` 仅对 `127.0.0.1` 放行明文流量，所有外部连接强制 HTTPS，禁止混合内容与忽略 TLS 校验。
  - 发布构建仅打包经签名的公开默认配置与受信任公开 CA（文档示例默认地址 `203.0.113.10`；自建服务请替换为自有端点与证书信任），**绝不**将开发机私钥、`.auth/`、个人配置或聊天数据打入 APK。
  - 音视频与文件选择权限仅对当前可信源（本机回环工作台或当前所选 HTTPS 设备中心）开放，且经过显式同意与系统权限检查。

## 在电脑浏览器预览手机界面

在本机工作台地址后附加 `?mobile_preview=1` 打开，可在桌面浏览器中按 `360px`、`390px`、`430px` 宽度实时预览手机端布局（复用当前工作台数据）。Android 原生前台保活、通知栏跳转、账号自绑定和系统更新需在真机或模拟器 APK 中验收。

## 构建 APK

需要 **JDK 17**、**Android SDK Platform 34**、**Build Tools 34.0.0**、**Python 3.12**（供 Chaquopy 构建期解析依赖）及 WebUI 所需的 Node.js/npm。首次构建前先执行 `npm --prefix webui ci`。Gradle Wrapper 固定为 `8.7`，AGP 固定为 `8.5.2`，Chaquopy 固定为 `16.1.0`。

**Windows PowerShell：**

```powershell
.\scripts\build_android.ps1 `
  -JavaHome 'C:\Program Files\Java\jdk-17' `
  -SdkRoot "$env:LOCALAPPDATA\Android\Sdk"
```

参数省略时自动读取 `JAVA_HOME` / `ANDROID_HOME` 或标准安装路径。脚本依次执行 `bundlePortal`、`bundlePythonSource`、`bundleRuntimeAssets`、`assembleDebug`、`policyTest`、`lintDebug`，并校验 APK 签名、Chaquopy 原生共享库布局后输出到 `artifacts/android/`。

**Linux / macOS：**

```sh
sh android/gradlew -p android :app:assembleDebug :app:policyTest :app:lintDebug
```

## 核心源码职责

- **Python 侧**：
  - `src/android_runtime.py`：嵌入式 Android Uvicorn/FastAPI 生命周期、内置技能初始化、手机绑定码与工作区引导
  - `src/android_http_adapter.py` + `src/providers/platform_http_backend.py`：`CurlHttpTransport` 的 Android 原生 HTTP/SSE 桥接
  - `src/android_rtc_adapter.py` + `src/peer_network/rtc_backend.py`：`PeerNetworkService` 的 Android 原生 WebRTC DataChannel 桥接
- **Android 原生侧（`android/app/src/main/java/app/agentpark/mobile/`）**：
  - `runtime/AgentParkRuntimeService.java`：前台保活服务与 Chaquopy Python 宿主
  - `runtime/AndroidHttpBridge.java` / `runtime/AndroidRtcBridge.java`：Java 原生 HTTP/SSE 与 `libwebrtc` 桥接
  - `runtime/RuntimeAssetExtractor.java` / `runtime/RuntimeState.java`：版本化只读资源解压与运行态模型
  - `MainActivity.java` / `BoardWebViewClient.java` / `PhoneAccountBinding.java` / `ConversationNotifications.java` / `EndpointPolicy.java`：双模 WebView 宿主、账号自绑定、系统消息通知与安全导航合同
