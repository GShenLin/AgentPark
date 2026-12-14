# AgentPark 设备互联的服务器公钥验证

主程序与 Remote 访问默认授权中心 `203.0.113.10:443` 时，客户端在 HTTPS 或 WSS 连接上验证服务器叶证书公钥的 SHA-256 指纹（DER SubjectPublicKeyInfo）。新电脑运行更新后的客户端即可连接默认中心，无需安装根证书。首次接入时，协调服务验证设备签名，验证通过后自动登记。

Remote 填写默认 IP 时直接访问 HTTPS 443。主程序和 Remote 的 WSS 连接会在发送 WebSocket 升级请求前核对公钥。其他 HTTPS/WSS 地址使用常规证书验证。通过浏览器访问管理员页面时，浏览器仍需信任服务器证书。

预置指纹位于 `src/peer_network/coordinator_tls.py`。使用同一密钥续签证书无需更新客户端。更换服务器密钥前需安排客户端指纹更新，否则客户端将拒绝新密钥。发布独立版 Remote 时需重新构建可执行文件。
