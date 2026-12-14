# Android 独立客户端与 APK 构建

## 架构与定位

从 `0.4.0`（versionCode 24）起，`android/` 不再只是远程登陆器，而是**可独立运行 Agent 并参与设备通信的完整 AgentPark 独立节点**：

- **内嵌 Python 后端运行时（Chaquopy + Python 3.12）**：打包 `src/`、`nodes/`、`functions/`、WebUI 静态资源、Skills、预设与公开根证书，直接在手机沙盒内运行 FastAPI + Graph 调度 + 自有 Agent + SQLite 知识库 + 定时任务 + `PeerNetworkService` + `DeviceChat`。
- **原生前台保活服务（`AgentParkRuntimeService`）**：以 `foregroundServiceType="dataSync"` 常驻前台通知，切后台或息屏期间持续保持运行中的 Agent 任务、设备消息收发与 P2P 互联在线。
- **原生 HTTP/SSE 与 WebRTC 桥接**：
  - `AndroidHttpBridge` 注册到 `CurlHttpTransport` 平台后端，使用 Android 原生 `HttpURLConnection`/`HttpsURLConnection` 执行模型请求、SSE 流式输出、自定义 CA 与 SPKI 公钥固定，无需系统 `curl` 二进制。
  - `AndroidRtcBridge` 基于 `io.github.webrtc-sdk:android`（原生 Google libwebrtc）接入 `src/peer_network/rtc_backend.py`，无需交叉编译 `aiortc`/FFmpeg 即可与桌面端及云端浏览器互通 WebRTC DataChannel。
- **独立设备身份与双向互联**：
  - 手机拥有持久化 Ed25519 设备身份（保存在应用私有工作区 `.auth/peer-network/identity.json`）、独立设备名称与 64 位 `peer_id`。
  - 可接入设备中心或局域网互联，与电脑/其他手机互发**设备消息（私聊/群聊）**、通过 `peer_network_tools` 跨设备调用 Agent，并允许已授权的电脑/浏览器反向打开手机工作台 Board。
- **本机工作台与远程设备中心无缝双模切换**：
  - 默认启动进入**手机本机工作台**（`http://127.0.0.1:<port>/`，仅限回环地址放行明文 HTTP）。
  - 在「我的 → 更换设备 / 远程设备中心」可随时切换到远程设备中心（HTTPS）操控电脑，并在远程设备列表或切换菜单一键「返回手机本机工作台」。
- **消息通知**：
  - 在「我的 → 消息通知」中可管理 Android 通知权限。工作台连接在线时，Agent 会话回复与设备聊天未读消息会推送到系统通知栏，点击通知可直接打开原设备的对应会话；设备聊天的分会话通知需要服务端提供按会话查询未读接口。
  - 远程工作台的在线通知依赖当前连接，系统挂起 WebView 或回收进程后无法提供离线推送。

## 安全与网络边界

### 在本机创建智能体

手机本机使用独立的模型配置。在「我的 → 模型提供商」添加自己的服务，在智能体中选择模型。设备列表通过设备身份识别当前手机，点自己的手机会直接打开本机工作台。

在荣耀 MTN-AN80 上，30 个内置模板均能读取。以下 19 类已逐一通过手机节点的创建和配置读取接口。AI 智能体还通过了界面创建及重新进入工作台后的持久化检查。

| 类型 | 运行条件 |
| --- | --- |
| AI 智能体 | 可以先创建。发送消息需配置能从手机访问的模型及凭证。 |
| 手动触发、间隔触发、定时触发、事件分发、循环、多路合并、固定回复、回显、追加文本、输入输出测试、保存文件 | 使用手机节点的调度器和工作目录。 |
| 命令执行、频道发送、频道接收 | 命令需存在于 Android 环境，频道需配置相应服务。 |
| 三维生成、模型贴图、视频换人、图像抠图 | 生成类任务需适配的服务、额度和输入。图像抠图另有本机魔棒模式。 |

另有 11 个模板依赖外部运行环境，包括 ACP、Antigravity、Claude Code、Codex、DeepSeek Harness、Gemini CLI、Hermes、MiniMax Code、OpenClaw、OpenCode 和 Pi。手机 APK 的创建界面会标出这些依赖。可以从设备目录打开已安装对应工具的电脑。

### 模型账号与授权

| 服务 | 手机端接入依据 |
| --- | --- |
| ChatGPT | 开源本机应用可动态注册，使用系统浏览器、PKCE 和回环回调取得该账号的模型列表，经公开 Responses API 推理。适用套餐及模型由 OpenAI 返回。[注册与登录](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) · [模型与推理](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference) |
| DeepSeek、Kimi、智谱 | 开放平台或相应套餐提供个人 Key。手机可保存 Key 别名。付费与可用功能按账号和所选端点确定。[DeepSeek](https://api-docs.deepseek.com/) · [Kimi](https://www.kimi.com/en/help/kimi-code/membership-guide) · [智谱](https://zcode.z.ai/en/docs/configuration) |
| 豆包／火山方舟、通义千问、MiniMax | 采用相应平台的 API Key 及对应地域和套餐端点。方舟使用 doubao 适配器，提供 OpenAI 兼容接口的服务可用 openai 适配器。[方舟](https://docs.volcengine.com/docs/ark/base-url-and-authentication?lang=zh) · [千问](https://github.com/QwenLM/qwen-code/blob/main/docs/users/configuration/auth.md) · [MiniMax](https://platform.minimax.io/subscribe/token-plan) |
| Claude、Gemini | 开发者 API 有独立的认证和配额。Firebase AI Logic 的 Android 集成还需要应用自己的 Firebase 项目及 App Check。当前未核实 AgentPark 已获得两家的消费订阅授权资格。[Claude](https://platform.claude.com/docs/en/manage-claude/authentication) · [Firebase](https://firebase.google.com/docs/ai-logic/app-check) |
| Grok | xAI 提供开发者 API。部分具名应用支持订阅设备码，目前未核实可供 AgentPark 使用的客户端注册。[xAI](https://docs.x.ai/) · [OpenClaw 已有集成](https://docs.openclaw.ai/providers/xai) |
| Agnes、Hyper3D | 服务商提供鉴权 API，Hyper3D 用于 3D 任务。[Agnes](https://github.com/AgnesAI-Labs/skills) · [Hyper3D](https://docs.hyper3d.ai/en/get-started/quick-start) |
| alpha_matting、WorkBuddy | alpha_matting 使用本机回环抠图服务，APK 未附带其服务进程。现有 WorkBuddy 接入依赖桌面 CLI 或 ACP。 |

模板创建、账号授权、取得模型列表和模型实际响应是四项独立检查。创建成功只覆盖节点和配置，具体模型仍需用相应服务商的有效账号实测。

Antigravity 的套餐额度由 Google 原版运行时计量。AgentPark 可通过 ACP 驱动运行原版 CLI 的节点。Google 限制把套餐凭证用于第三方模型后端。手机本机以独立 modelProvider 接入 Gemini 时，使用开发者 API 的凭证与配额。[Google 第三方接入说明](https://antigravity.google/docs/faq/)

### 安装与设备身份

- 包名 `app.agentpark.mobile`，版本 `0.4.8`（versionCode 34），最低 Android 8.0 / API 26，compile/target SDK 34，默认 ABI：`arm64-v8a`（模拟器构建可传 `-Pagentpark.abiFilters=arm64-v8a,x86_64`）。
- 在手机上通过「我的 → 切换账号」登录个人账号后，本机会自动加入该账号的设备列表。重复登录保留同一条设备记录，退出后设备页只显示本机。
- `network_security_config.xml` 仅对 `127.0.0.1` 放行本机回环明文流量；所有外部服务器严格要求 HTTPS，禁止混合内容与忽略 TLS 错误。
- 仅额外信任项目公开 CA（限定默认服务器 `203.0.113.10`）；构建过程**绝不**拷贝本机私钥、`.auth/`、个人配置或记忆数据进入 APK。
- 音视频权限与文件选择仅向当前可信源（本机回环工作台或当前所选 HTTPS 设备中心）开放，且均经显式同意与系统权限检查。

## 在电脑浏览器预览手机界面

在本机工作台地址后加 `?mobile_preview=1`，用电脑浏览器打开。预览支持 360、390 和 430 像素宽度，使用原工作台账号和项目数据。Android 的独立节点状态、服务器设置和安装更新操作在真机/模拟器 App 中测试。

## Windows 构建

依赖 JDK 17、Android SDK Platform 34、Build Tools 34.0.0、Python 3.12（供 Chaquopy 构建期解析依赖）及 WebUI 使用的 Node/npm。
首次构建先运行 `npm --prefix webui ci` 安装锁文件中的依赖。Gradle Wrapper 固定为 8.7，Android Gradle Plugin 固定为 8.5.2，Chaquopy 固定为 16.1.0。

```powershell
.\scripts\build_android.ps1 `
  -JavaHome 'C:\Program Files\Java\jdk-17' `
  -SdkRoot "$env:LOCALAPPDATA\Android\Sdk"
```

参数省略时读取 `JAVA_HOME` / `ANDROID_HOME`；未设置则使用上例标准 Windows 安装目录。
构建依次执行 `bundlePortal`、`bundlePythonSource`、`bundleRuntimeAssets`、`assembleDebug`、`policyTest`、`lintDebug`，随后用 `apksigner` 和 `aapt` 核验产物并复制到 `artifacts/android/`。

其他平台可设置对应 JDK/SDK 环境变量后执行：

```sh
sh android/gradlew -p android :app:assembleDebug :app:policyTest :app:lintDebug
```

## 源码职责

- **Python 侧**：
  - `src/android_runtime.py`：嵌入式 Android Uvicorn/FastAPI 生命周期与工作区引导
  - `src/android_http_adapter.py` + `src/providers/platform_http_backend.py`：`CurlHttpTransport` 的 Android 原生 HTTP/SSE 后端适配
  - `src/android_rtc_adapter.py` + `src/peer_network/rtc_backend.py`：`PeerNetworkService` 的 Android 原生 WebRTC DataChannel 后端适配
- **Android 原生侧（`android/app/src/main/java/app/agentpark/mobile/`）**：
  - `runtime/AgentParkRuntimeService.java`：前台保活服务与 Chaquopy Python 宿主
  - `runtime/AndroidHttpBridge.java` / `runtime/AndroidRtcBridge.java`：Java 原生 HTTP/SSE 与 libwebrtc 桥接
  - `runtime/RuntimeAssetExtractor.java` / `runtime/RuntimeState.java`：版本化只读资源解压与运行态模型
  - `MainActivity.java` / `BoardWebViewClient.java` / `EndpointPolicy.java` / `RuntimeStatusDialog.java` / `NativeDialogs.java`：双模 WebView 宿主、安全导航合同与原生控制弹窗
