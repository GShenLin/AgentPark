# 设备中心个人账号、短信和邮箱验证

设备中心支持账号密码、短信和邮箱三种个人账号。选择「账号密码注册」，填写账号、密码和确认密码即可进入「我的设备」。密码至少 8 个字符，可以全为数字。账号密码登录独立于短信和邮件服务，同名账号与用于验证的手机号或邮箱分别管理。注销密码账号时使用当前密码确认。


## 开通和配置

在企业实名认证的阿里云账号中打开[号码认证服务控制台](https://dypns.console.aliyun.com/)，开通「短信认证」。从控制台选取一对赠送签名和登录验证码模板。当前接入使用模板变量 `code` 和 `min`，由阿里云生成六位数字验证码，有效期五分钟。给 AgentPark 专用 RAM 用户授权以下两个操作，资源范围为 `*`。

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

在设备中心主机的 `/etc/agentpark/signaling.env` 中填写以下变量。文件保存权限设为 `0600`，由 systemd 读取。企业密钥仅供设备中心使用。

```dotenv
AGENTPARK_SMS_ACCESS_KEY_ID=<专用 RAM 用户的 AccessKey ID>
AGENTPARK_SMS_ACCESS_KEY_SECRET=<对应的 AccessKey Secret>
AGENTPARK_SMS_SIGN_NAME=<控制台赠送签名原文>
AGENTPARK_SMS_TEMPLATE_CODE=<配套模板 CODE>
AGENTPARK_SMS_DAILY_LIMIT=1000
```

最后一项是整个设备中心过去 24 小时允许的发送请求数，默认 1000，按预算调整。每个号码 60 秒可申请一次、24 小时最多 10 次，每个来源 IP 一小时最多 30 次。发送请求发往供应商前即占用额度，供应商故障后的重试也计入本地额度。每条验证码最多核验五次。运营商回执决定实际短信费用。

运行新版设备中心和桌面端，部署同一版本的 `webui/dist`，安卓用户安装包含新版 WebUI 的 APK。云端部署应包含项目 `src/` Python 源码（含共享 CurlHttpTransport 及其依赖）和系统 curl。复制代码时排除本机配置和密钥。默认部署以单个协调器进程运行，个人账号和管理员的登录会话以及待确认的浏览器登录均在服务重启后失效。账号、设备授权和扫码建立的手机绑定保存在 `AGENTPARK_SIGNALING_STATE/personal-accounts.sqlite3`。企业变量填齐后，在维护窗口重启 `agentpark-signaling` 使配置生效。

## 邮箱验证码配置

设备中心通过 SMTP 发送邮箱验证码。在同一份服务器环境文件中配置发信账号；凭证只在服务端读取。

```dotenv
AGENTPARK_SMTP_HOST=<企业邮箱或邮件服务商的 SMTP 主机>
AGENTPARK_SMTP_PORT=465
AGENTPARK_SMTP_SECURITY=ssl
AGENTPARK_SMTP_USERNAME=<发信账号>
AGENTPARK_SMTP_PASSWORD=<SMTP 密码或服务商提供的授权码>
AGENTPARK_SMTP_FROM=<该账号获准使用的发信地址>
AGENTPARK_EMAIL_DAILY_LIMIT=1000
```

支持隐式 TLS（`ssl`，默认端口 465）和 `starttls`（默认端口 587），按服务商提供的参数选择。发送额度按邮件和短信分别统计。验证码有效期五分钟，注册、登录和账号管理分别核验。协调器重启后需重新申请邮箱验证码。

## 使用与验收

1. 在欢迎页或「用户登录」中点「注册账号」，也可直接打开设备中心的 `/?auth=register`。选择手机短信或邮箱，填写收到的六位验证码并点「验证并注册」，成功后进入「我的设备」。已注册用户使用原手机号或邮箱登录；已有手机号账号及其设备授权沿用原身份。
2. 在已接入设备中心并开启 Board 的电脑上打开「连接手机」，在手机登录页选择「连接电脑」并扫码。手机即绑定电脑当前的工作台账号。手机下次打开时使用保存的绑定恢复远程连接。
3. 电脑浏览器打开用户登录页时，默认显示扫码登录码，可用已登录的安卓端扫描并确认，以登录同一账号。账号密码、手机号和邮箱位于「其他登录方式」。登录码及设备绑定码均在两分钟后过期。
4. 个人账号对已绑定的电脑默认拥有完整的工作台工具权限。电脑主人在本机「左下角头像 → 设备互联 → 访问本机的账号」选择账号，设为只读或恢复可操作。手机仅显示当前权限。切换后已有连接重新鉴权。用户可在「我的设备」中自行移除电脑。解除一个账号的授权保留其他账号的连接。个人账号的本机离线缓存遵循设备中心的离线记录机制。
5. 在「我的 → 账号管理」换绑手机号时核验原号码与新号码，设备授权随原账号保留。注销时核验当前账号的手机号或邮箱，删除该账号和设备授权。两种操作都会让已登录会话失效。

公网验收用企业配置向授权测试手机号发送一条真实验证码，确认到达、错误码被拒绝、正确码登录成功。另向授权的测试邮箱发送注册验证码，确认收到邮件并登录，再用安卓真机扫码完成绑定和网页授权。新版本正式对外提供服务时，应在隐私政策中填写实际运营企业、联系渠道、手机号处理用途、阿里云号码认证及保存期限。

[阿里云发送验证码接口](https://help.aliyun.com/zh/pnvs/developer-reference/api-dypnsapi-2017-05-25-sendsmsverifycode) · [核验验证码接口](https://help.aliyun.com/zh/pnvs/developer-reference/api-dypnsapi-2017-05-25-checksmsverifycode)
