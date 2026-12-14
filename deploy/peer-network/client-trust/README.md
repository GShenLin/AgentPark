# AgentPark 私有证书：新设备首次配置

向部署管理员确认访问地址（`https://<部署 IPv4>/`）和根证书指纹。不要把示例地址作为默认协调器。

本目录只有公开根证书、核对信息和 Windows 安装脚本，不包含任何私钥或登录密码。

## Windows

在当前用户下运行 `install-windows.ps1`，将根证书加入当前用户的受信任根存储。
此脚本仅供使用这套私有 CA 的部署手动运行。`build_and_run.bat` 不会安装或检查私有 CA，缺少本目录的证书文件不会阻止本地启动。
或者手动导入 `AgentPark-Root-CA.crt`，选择“当前用户 → 受信任的根证书颁发机构”。
安装后重新打开浏览器页面。不要通过关闭证书验证或忽略浏览器警告来代替安装信任。
Remote 默认使用各传输层的常规证书验证，不内置协调服务器或部署证书。若不安装私有 CA，也可由管理员按[原生客户端信任说明](../../../docs/remote-portable-trust.md)在客户端本机配置单个端点的公钥指纹。
使用独立证书存储的浏览器或程序，需要在该程序里单独导入根证书。

## 手机和其他系统

把 `AgentPark-Root-CA.crt` 传到自己的设备，按系统的 CA 证书安装流程添加信任。
不同系统和应用对用户安装的 CA 支持不同，需要在目标设备上实际验证。
不要把 `.auth/private-ca` 或服务器上的签发私钥复制到手机。

## 指纹核对

安装前将 `certificate-info.json` 中的 `root_sha256` 与部署管理员在离线电脑上的记录核对；`server_ip` 是此部署的 IPv4。
ECS 的下级签发证书只允许签发该 IPv4 的证书，不允许签发 DNS 名称或下级 CA。
服务端叶证书定期更新，仍由同一根证书信任，不需要每次更新都重新安装根证书。

## 部署管理员：配置单一 IPv4

使用同一个部署 IPv4 配置 Nginx、服务器 CSR（`/var/lib/agentpark-tls/server.csr`，SAN 必须仅包含该 IP）、签发和证书安装。脚本没有地址默认值；下列变量由管理员显式设置。

- ECS：`python private_ca_server.py prepare --server-ip "$AGENTPARK_PUBLIC_IP"` 生成下级 CA 的 CSR。
- 离线 Windows：`python create_private_root.py <issuer.csr 路径> --server-ip $env:AGENTPARK_PUBLIC_IP` 签署 CSR 并生成公开证书和核对信息。
- ECS：将签发证书 `issuer.pem` 和公开根证书 `root.pem` 放入 `/var/lib/agentpark-tls/private-ca/`，再依次运行 `python private_ca_server.py stage --server-ip "$AGENTPARK_PUBLIC_IP"` 和 `python private_ca_server.py activate --server-ip "$AGENTPARK_PUBLIC_IP"`。
- 私有 CA 定时更新：启用 `agentpark-private-certificate.timer` 前，在服务器的 `/etc/agentpark/tls.env` 写入 `AGENTPARK_PUBLIC_IP=<部署 IPv4>`（不含尖括号）。服务从该文件读取配置，不会使用缺省地址。
- 仅公共 ACME 部署：Windows 手动运行 `python renew_ip_certificate.py --server-ip $env:AGENTPARK_PUBLIC_IP`，或使用 `.\install-certificate-task.ps1 -ServerIP $env:AGENTPARK_PUBLIC_IP` 注册计划任务。不要与私有 CA 流程混用。

`nginx-ip.conf` 是模板，不能直接安装。以下命令从模板目录生成待检查的配置，只替换部署 IP，不替换 `$request_uri` 等 Nginx 变量：

```sh
export AGENTPARK_PUBLIC_IP
python3 -c 'import ipaddress, sys; ipaddress.IPv4Address(sys.argv[1])' "${AGENTPARK_PUBLIC_IP:?Set the deployment IPv4}" &&
    envsubst '${AGENTPARK_PUBLIC_IP}' < nginx-ip.conf > nginx-ip.rendered.conf
```

检查渲染结果后安装，并在启用前运行 `nginx -t`。
