# DouBaoWork 会话记忆导入

2026-11-08，在本机 DoubaoWork 2.35.19 上实现并验证。独立来源 ID 为 `doubaowork`，与普通豆包 App (`doubao`) 和 WorkBuddy 分开。

## 原生连接

用户已明确同意开启仅本机调试连接，并手动退出 App；随后运行 `scripts/start_doubaowork_memory_connection.cmd` 重新打开原账号，实际确认 `127.0.0.1:9227` 可用。不安装浏览器扩展，不读取 Cookie 或提取登录令牌。

启动器检测正在运行的 DoubaoWork 和端口冲突；不会强制结束进程或改变用户配置。退出 App 后从普通入口重开，即关闭此次调试连接。调试接口能力大于会话读取，本机其他程序也可能访问它。

安装位置为 `%LOCALAPPDATA%/DoubaoWork/Application/app`，不是 Electron ASAR 布局。`sdk_storage` 的 `.db` 文件没有标准 SQLite 文件头，因此没有把该缓存当作完整历史或尝试提取解密密钥。实际连接精确选取 `doubaowork://doubaowork-chat/chat` 主窗口，排除 launcher、background 与 iframe。

## 读取与保存契约

- `doubaowork_connection.py` 验证安装版本、主窗口和回环地址，只公开固定的 list/info/messages 读取操作。通过客户端自带 IM SDK 完成认证；HTTP 连接探测使用 CurlHttpTransport。
- 普通、置顶和归档会话列表按 `next_conv_version` 与置顶分页状态继续读取。消息链按 `index_in_conv` 向前翻页至 `has_more=false`。重复、停滞、缺少分页状态、延迟加载占位、生成中或协议不匹配都明确报错。
- 原始 `messages`、`regen_messages` 和 `regen_msg_list` 全部保留，核实分支引用完整性；保存原始字段，不调用展示层转换器或用页面文本替代。原生纯文本消息和结构化内容块有独立校验。
- `doubaowork_attachments.py` 复制明确交付的 `local_file_block`，本机来源目录为 `%USERPROFILE%/DoubaoWork`；不是仅保存文件路径。文件不存在、越出来源目录、超过既有容量限制或复制期间发生变化则拒绝。工具读取的普通文件路径不自动当成附件。
- 当前未适配云端图片、文件、生成媒体等交付块；出现这些块或无法识别的内容类型时拒绝导入，不能假称已复制全部附件。
- `info` 原始响应仍保存为依据，但其中请求 ID、过期头像 URL 和机器人配置会随请求变化。去重版本由会话 ID、标题、全部原始消息与附件字节确定，避免同一会话反复导入。
- 读取附件后再次核对 `latest_index` 与 `update_time`，来源变化要求重新预览。预览、原子提交、记忆检索与原文回读复用统一导入模块。

“完整”指接口实际返回的原始消息链及重新生成记录。来源已删除的消息、未持久化内容、来源自身省略的工具输出无法恢复。例如实际会话中的部分工具展示结果原本就包含“完整内容暂不支持展示”，导入保留这份原始内容，不能声称恢复了隐藏的完整工具运行日志。
