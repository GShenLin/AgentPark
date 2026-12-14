# 排查消息发送延迟

1. 打开 WebUI 开发者工具，保持当前标签页不刷新。发送一条普通文本，在 **Network** 中找到 `/emit`（移动端为 `…/messages`），从请求体复制 `trace_id`。分别在空闲及同会话已有一轮在运行时测试。不要用「立即发送」代替普通发送：它走的是当前轮的注入或中断路径。
2. 在同一标签页的 Console 查看点击、发请求和收到确认的浏览器单调时间。这些标记不包含正文；移动端有重试时，确认耗时包含重试。

   ```js
   const id = '在此粘贴 trace_id';
   const marks = performance.getEntriesByType('mark').filter(e => e.name.startsWith(`agentpark:send:${id}:`));
   console.table(marks.map(e => ({ stage: e.name.split(':').at(-1), msSinceClick: +(e.startTime - marks[0].startTime).toFixed(2) })));
   ```

3. 在服务端运行（把 `memories/default` 换成实际 Graph 目录）：

   ```powershell
   .venv/Scripts/python.exe scripts/report_message_send.py memories/default <trace_id>
   ```

   `admission_ms` 含后端校验与入队；`executor_submitted` 减 `enqueued` 得到入队后到调度的时间；`input_commit_ms` 是用户消息写入会话历史的耗时。`agent_preparation_ms` 拆分了能力解析、Agent 初始化、工具/MCP、技能和历史读取。HTTP Responses 的首包及智能体首个非空文字分开报告，缺失阶段显示 `null`，表示尚未发生或该路径没有此事件。

浏览器时间与服务器时间不能直接相减。移动端的确认还包含后端生成对话快照。外部服务的收包/排队/推理边界不能从客户端首包反推；测试桩可以记录请求体读完的时间，生产 Provider 不保证报告这个点。`first_output_delta` 是智能体侧首次发出文字，不是浏览器已绘制。工具回合、重试或改用「立即发送」另查对应 runtime 日志，不能把首次 Provider 调用的阶段套用到后续调用。

本地可用以下测试从冷 Runner 的 `/emit` 验证到真实 curl 发出请求、接收本机 SSE 数据及输出文字，不调用外部模型：

```powershell
.venv/Scripts/python.exe -m pytest -q -s tests/test_message_send_timing.py
```
