# 个人账号、自动设备发现与登录验证

[中文介绍](../README.zh.md) · [设备互联与同步](settings/connectivity.md) · [Android 客户端](android.md) · [文档索引](README.md)

<p align="center">
  <img src="assets/cross-device-mesh.png" alt="个人账号与跨设备互联生态" width="100%" />
</p>

## 1. 账号体系与自动设备发现

AgentPark 设备中心支持 **账号密码、手机短信、邮箱验证码** 以及 **手机扫码确认** 登录，并采用**无手工审批的自动设备登记 + 按账号隔离的设备目录**：

```mermaid
flowchart LR
  DEV["电脑 / Android 独立端\n（Ed25519 设备身份）"] -->|签名挑战自动登记\n分配 A10001+ 设备 ID| COORD["云端设备中心\n（账号与信令协调）"]
  ACC["个人账号\n（密码 / 短信 / 邮箱 / 扫码）"] --> COORD
  ANDROID["Android 端登录个人账号"] -->|自动签发一次性绑定码| COORD
  PC["电脑工作台二维码"] -->|扫码绑定指定电脑| COORD
  COORD -->|仅返回该账号已绑定设备| LIST["「我的设备」列表（独立只读/可操作权限）"]
```

- **无需管理员手工审批**：设备接入协调服务时通过 Ed25519 私钥签名挑战**自动完成登记**并获得从 `A10001` 起顺序分配的设备账号 ID（历史手工审批流程已移除）。
- **按个人账号隔离可见性**：
  - 登录个人账号后，「我的设备」仅展示该账号名下已绑定的设备；
  - 手机端未登录的游客仅看到并进入手机本机工作台；
  - 通过单台电脑工作台二维码登录的会话仅可见该台电脑。
- **Android 端登录自动绑定本机**：在 Android App 中通过「我的 → 切换账号」登录个人账号后，手机会自动将本机注册到该账号的设备列表；退出登录后恢复仅显示本机。
- **精细访问权限**：个人账号对已绑定电脑默认拥有完整工作台工具权限。电脑主人可在电脑本机 **左下角头像 → 设备互联 → 访问本机的账号** 中随时将某个账号切换为 **只读** 或恢复 **可操作**，切换后已有连接立即重新鉴权；用户也可在「我的设备」中自行解绑电脑。

### 注册与登录方式

- **账号密码注册**：填写账号、密码（至少 8 位，支持纯数字）并确认即可进入「我的设备」，独立于短信与邮箱通道；注销时使用当前密码确认。
- **手机短信 / 邮箱验证码**：在欢迎页或「用户登录 → 其他登录方式」选择短信或邮箱，输入 6 位验证码（有效期 5 分钟）完成注册或登录。
- **浏览器扫码登录**：桌面浏览器打开用户登录页默认展示扫码登录码（有效期 2 分钟），使用已登录的 Android 端扫码确认即可登录同一账号。
- **换绑与注销**：在「我的 → 账号管理」换绑手机号会核验原号码与新号码并保留设备授权；注销会删除账号及设备授权并令已有会话失效。

---

## 2. 自建设备中心：短信验证码配置（阿里云号码认证）

在企业实名认证的阿里云账号中打开 [号码认证服务控制台](https://dypns.console.aliyun.com/)，开通「短信认证」，选取赠送签名与登录验证码模板（变量 `code`、`min`，6 位数字，5 分钟有效），并为专用 RAM 用户授予以下权限：

```json
{
  "Version": "1",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["dypns:SendSmsVerifyCode", "dypns:CheckSmsVerifyCode"],
    "Resource": "*"
  }]
}
```

在设备中心主机的 `/etc/agentpark/signaling.env`（权限 `0600`）配置：

```dotenv
AGENTPARK_SMS_ACCESS_KEY_ID=<专用 RAM 用户的 AccessKey ID>
AGENTPARK_SMS_ACCESS_KEY_SECRET=<对应的 AccessKey Secret>
AGENTPARK_SMS_SIGN_NAME=<控制台签名原文>
AGENTPARK_SMS_TEMPLATE_CODE=<配套模板 CODE>
AGENTPARK_SMS_DAILY_LIMIT=1000
```

内置限流保护：单号码 60 秒最多 1 次、24 小时最多 10 次；单来源 IP 每小时最多 30 次；全站 24 小时默认上限 1000 次；每条验证码最多核验 5 次。

---

## 3. 自建设备中心：邮箱验证码配置（SMTP）

在同一份 `/etc/agentpark/signaling.env` 中添加发信账号配置（仅服务端读取）：

```dotenv
AGENTPARK_SMTP_HOST=<企业邮箱或服务商 SMTP 主机>
AGENTPARK_SMTP_PORT=465
AGENTPARK_SMTP_SECURITY=ssl
AGENTPARK_SMTP_USERNAME=<发信账号>
AGENTPARK_SMTP_PASSWORD=<SMTP 密码或授权码>
AGENTPARK_SMTP_FROM=<获准发信地址>
AGENTPARK_EMAIL_DAILY_LIMIT=1000
```

支持隐式 TLS（`ssl`，默认端口 465）与 `starttls`（默认端口 587）。邮箱与短信额度分别统计；验证码有效期 5 分钟。

---

## 4. 部署与验收要点

- 协调服务以单进程运行，账号、设备授权与扫码绑定保存在 `AGENTPARK_SIGNALING_STATE/personal-accounts.sqlite3`；重启 `agentpark-signaling` 后登录会话与待确认浏览器扫码请求需重新登录。
- 部署云端时需同步更新 `src/`、`webui/dist/` 及系统 `curl`（排除本机配置与密钥）；移动端请安装匹配版本的 APK。
- 上线验收应覆盖：账号密码注册与注销、短信/邮箱真实验证码到达与错误码拦截、Android 登录自动注册本机、桌面扫码绑定与扫码登录，以及电脑主人切换只读权限后的即时鉴权生效。

参考文档：[阿里云发送验证码接口](https://help.aliyun.com/zh/pnvs/developer-reference/api-dypnsapi-2017-05-25-sendsmsverifycode) · [核验验证码接口](https://help.aliyun.com/zh/pnvs/developer-reference/api-dypnsapi-2017-05-25-checksmsverifycode)
