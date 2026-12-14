# Android: local and remote workspaces

A fresh install opens the embedded phone workspace without a remote server. To
connect to a self-hosted device center, choose **远程设备中心** or **服务器** in the
app menu and enter the HTTPS root URL supplied by your administrator. You can
also open or share a desktop-generated **连接手机** link with AgentPark and
confirm the destination. The app remembers the selected server for your next
visit; switching back to the phone workspace does not require signing in.

The remote center serves its own web UI and needs a certificate trusted by
Android's system trust store. The APK includes neither a preset coordinator nor
a deployment-specific CA. Plain HTTP is allowed only for the loopback workspace.

See the [Android architecture and build guide](../docs/android.md) for build
requirements and platform details.
