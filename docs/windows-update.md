# Windows 便携版更新

## 日常更新

在本机 Windows 打包版点击左下角头像，再点「更新软件」。应用自动连接官方发布源，下载并校验修改的文件。运行中的图任务结束后，应用会在原目录和原端口重启。头像菜单显示检查、下载和安装状态。如果已经是最新版，应用会显示版本号并继续运行。

旧版本首次升级也可以使用对应离线更新包内的 AgentParkUpdater.exe。需要自行分发离线更新时可继续使用独立更新器。

更新器只处理签名清单里的发行文件。聊天记录、账号凭据和新增技能保留在原工作区。已有配置保留本机内容。用户编辑或删除过的内置文件与上游变更冲突时，更新器保留本机选择，在 `.agentpark-update/conflicts/<版本>/` 留下可比较的新版文件；上游删除的冲突也记入 result.json。主程序启动失败会恢复备份，原先正在运行的旧版重新启动。可在 `.agentpark-update/startup.log` 查看具体错误。更新中断后，重新运行更新器会处理未完成的文件事务。本次版本沿用原有数据格式，未来涉及数据迁移的版本需配套实现迁移和恢复。

## 发布新版

更新 `src/windows_package_update.py` 中的 WINDOWS_BUILD，每个正式构建使用递增的新值。发布机的 Python 环境需安装项目和 `.[windows-package]`，前端构建使用项目要求的 Node/npm。可用 -UpdaterPython 指定独立的小环境，安装 pyinstaller、psutil、pydantic、cryptography、pyyaml 并确保 Python 带 Tk。

在仓库根目录运行以下 PowerShell 命令。替换更新说明，使用与更新器内置公钥对应的发布私钥。私钥由发布方单独备份并保管。

```powershell
.\scripts\build_windows_release.ps1 -BaselineZip .\dist\AgentPark-Windows-x64-20261129.zip -BaselineVersion 2026112900 -Key "$env:LOCALAPPDATA\AgentPark\ReleaseSigning\windows-ed25519.key" -Notes "本版更新说明"
```

默认从原始 ZIP 取外置资源，重新构建主程序、内嵌 WebUI 和更新器。外置技能、节点、桌面运行时、远程端或默认配置有更新时，传入 `-Payload` 指向完整的干净发行目录，里面放本版要发布的全部外置文件。使用旧版 ZIP 生成比对基准可以保留用户编辑和删除的文件。发行树应来自干净的分发素材，开发机工作区含本机设置和运行时数据。

脚本在 `dist/AgentPark-Windows-<版本>/` 生成便携完整版 ZIP、从指定旧版升级的离线 ZIP 和静态 feed 目录。离线包适用于文件清单匹配的指定基线。在线发布时，保留不可变的 objects 文件，上传新增对象及 AgentParkUpdater.exe，最后原子替换 latest.json。将固定的清单 HTTPS 地址传给 `-SourceUrl`，新安装的完整版会自动带上它。已安装的更新器通过可信公钥验证清单，并按需取回变化的文件。单独下载的首个更新器应通过发布方的可信渠道分发。Ed25519 发行清单签名与 Windows 可执行文件的 Authenticode 签名分别管理。

## Windows 和 Android 一起发布到云端

拉好代码后，在发布机上双击仓库根目录的 **`release_clients.bat`**。它会发布启动时的 Git 提交，自动取得线上基线、分配两端新版本号，在临时目录打包并签名。Windows 完整包和离线升级包保存在 `dist`，安卓 APK 保存在 `artifacts`。版本号只写入构建副本，工作区内未提交的设置和源码不会混入发行包。

脚本先用旧版 Windows 实包验证升级和回滚，再上传安装包、通过公网下载校验，最后切换两个平台的更新清单并输出下载地址。失败后修复窗口中显示的问题，再双击同一个文件即可继续。此入口已成功发布过的提交，如果仍是线上版本，再次双击会直接显示已发布。

发布机使用 Git、uv、Node/npm、JDK 17、Android SDK 34、同一 Android 签名身份、Windows 发行密钥及已登录的阿里云 Workbench。Python 构建环境由脚本创建。版本分配和发布记录在 `.runtime/client-release/runs`。

## 实包验收

```powershell
python -m scripts.windows_update.acceptance <旧版ZIP> <对应离线更新ZIP> <测试目录>
```

验收脚本以不同的用户目录和端口启动旧包副本。它通过项目的聊天存储写入用户和助手各一条消息，再从服务接口读取。测试先占用旧端口使新版启动失败，检查恢复后的服务、文件哈希和聊天内容，再解除故障升级，并从原端口检查新版的版本号与聊天。输出 report.json 记录原包哈希、数据哈希、接口读取结果和重复检查结果。
