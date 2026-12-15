# Windows 便携版更新与双端发布

[中文介绍](../README.zh.md) · [快速开始](GettingStart.md) · [Android 构建](android.md) · [文档索引](README.md)

## 1. 日常一键更新

在 Windows 便携版中，可通过以下任一入口检查并原地升级：

- 点击工作台左下角头像 → **更新软件**
- 打开 **系统设置 → 软件更新（`software-update`）**

应用会自动连接官方发布源，拉取并校验 Ed25519 签名清单，仅下载发生变化的文件。等待运行中的画板任务结束后，应用会在原目录和原端口自动重启；若已是最新版本，则直接展示当前版本号并继续运行。旧版本首次升级也可直接运行离线更新包内的 `AgentParkUpdater.exe`。

### 数据保留、冲突保护与失败回滚

- **用户数据零丢失**：更新器只处理签名清单内的发行文件；聊天记录、账号凭据（`.auth/`）、本机配置与新增技能完整保留。
- **修改冲突保护**：若用户编辑或删除过的内置文件与上游更新冲突，更新器会保留本机选择，并将上游新版文件另存至 `.agentpark-update/conflicts/<版本>/` 供人工比对（结果记入 `result.json`）。
- **自动回滚**：新版启动失败时自动还原备份并重新拉起旧版服务（日志位于 `.agentpark-update/startup.log`）；更新中途被中断后再次运行更新器可自动续接未完成的文件事务。

## 2. 发布新版 Windows 便携包

手动构建时，递增 `src/windows_package_update.py` 中的 `WINDOWS_BUILD`。自动发布会在构建副本中分配版本号，并通过 `stage_distribution_defaults()` 从已验签的 Windows 发行包提取默认 `config/config.json`。便携版和独立的 AgentParkRemote 均不捆绑部署证书。使用私有证书的部署请参阅[协调服务器信任配置](remote-portable-trust.md)。

发布机需安装项目依赖与 `.[windows-package]` 以及 WebUI 所需的 Node.js/npm，在仓库根目录执行：

```powershell
.\scripts\build_windows_release.ps1 `
  -BaselineZip .\dist\AgentPark-Windows-x64-20261206.zip `
  -BaselineVersion 2026120600 `
  -Key "$env:LOCALAPPDATA\AgentPark\ReleaseSigning\windows-ed25519.key" `
  -Notes "本版更新说明"
```

- 默认以旧版基线 ZIP 生成比对清单；当外置技能、智能体模板、桌面运行时、远程端或公开默认配置有变化时，传入 `-Payload` 指向干净的完整发行目录。
- 产物输出到 `dist/AgentPark-Windows-<版本>/`，包含便携完整版 ZIP、离线差量升级 ZIP 与静态 feed 目录。在线发布时保留不可变 `objects/`，上传新对象与 `AgentParkUpdater.exe` 后原子替换 `latest.json`。

## 3. Windows 与 Android 联动一键发布

拉取最新代码后，在发布机双击仓库根目录的 **`release_clients.bat`**，脚本会自动：

1. 基于当前 Git 提交拉取线上基线并自动分配 Windows 与 Android 新版本号（仅写入临时构建副本，不污染工作区）。
2. 在独立临时目录完成签名打包（Windows 完整包与离线包输出至 `dist/`，Android APK 输出至 `artifacts/`）。
3. 先用旧版 Windows 实包执行自动升级与故障回滚验收，再上传安装包并执行公网下载校验，最后原子切换双端更新清单并输出下载地址。

发布记录保存在 `.runtime/client-release/runs`。

## 4. 实包升级与回滚验收

```powershell
python -m scripts.windows_update.acceptance <旧版ZIP> <对应离线更新ZIP> <测试目录>
```

验收脚本会在隔离目录和独立端口启动旧版副本、写入并读取测试对话，随后人为占用端口触发新版启动失败以验证自动回滚，最后解除占用完成升级并校验新版版本号、文件哈希与完整对话内容（生成 `report.json`）。
