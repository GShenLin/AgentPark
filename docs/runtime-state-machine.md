# 运行状态、停止与恢复

[平台概念](platform-concepts.md) · [配置合同](config-contract.md) · [诊断](settings/diagnostics.md)

本文以当前执行路径为准。智能体运行状态由 `RuntimeStateMemoryStore` 保存在进程内，磁盘配置和追加日志承担不同职责。旧说明中“启动时从每个 config.json 恢复 pending/inflight”的描述不适用于当前主路径。

## 状态与字段

| 字段 | 含义 |
| --- | --- |
| `state: idle` | 智能体可由 runner 取出待处理工作 |
| `state: working` | 当前有执行；Clock 等类型还可能表示等待周期触发 |
| `state: stop` | 当前运行时中的停止/挂起状态，按智能体控制入口处理 |
| `pending` / `pending_count` | 内存队列与对应数量 |
| `inflight` | 串行智能体的当前工作项，或并行会话中供智能体级视图使用的一项 |
| `inflight_sessions` | 支持会话的智能体中，各会话当前拥有的工作项 |
| `_stop_requested` | 对当前工作发出的取消标记 |

配置读取接口可合并这些状态字段，但 `NodeConfigService` 写入时将持久化配置与运行状态拆开。不要直接编辑磁盘 config.json 的状态字段来模拟停止、入队或恢复。

同一 Agent 或 Codex 智能体的不同会话可以同时执行。每个会话按自己的队列推进，同一会话同时只运行一轮。会话里的停止按钮只取消该轮，智能体级停止仍清理整个智能体的队列并请求取消所有活动轮次。请求仍受 Provider 的并发和速率限制。

## 正常启动与进程内修复

当前 `NodeConfigStore.recover_startup_runtime_state()` 清空智能体的内存状态，报告 `runtime_state_memory_reset`。普通启动不会从旧队列字段自动重放所有任务。

进程运行期间，runner 会检查不一致的 `working` 状态：缺失 `inflight` 时可以回到 `idle` 并保留当前待处理工作；存在 `inflight` 时不因耗时就自动重新入队，避免仍在运行的操作被重复执行。正在等待的 Clock 有单独处理。

`node_state_machine.py` 中仍存在状态规划函数；实际启动入口由 `node_config_store.py` 决定，不能仅阅读规划函数就宣称该恢复路径已启用。

## 受管理重启

受管理重启通过 `RestartRecoveryCoordinator` 显式保存检查点，与普通进程启动的内存重置分开：

1. 捕获符合条件的 `working` 智能体及其所有活动工作项、队列和恢复数据。
2. 在工作区缓存的 `restart/` 下保存带版本、身份和状态引用的记录。
3. 新后端启动后验证检查点，认领恢复工作，重建内存状态并唤醒图 runner。
4. 恢复执行完成后清理对应检查点；失败保留错误与可追查状态。

捕获逻辑跳过不在 `working` 的智能体，以及没有 `inflight` 的等待 Clock；其他 `working` 智能体缺失可恢复 `inflight` 会报错。因此不能据此声称所有空闲智能体的待处理队列或所有状态均已保存。突然崩溃、断电和直接结束进程，也不保证先执行检查点捕获。

恢复时会重建/重新入队工作，不是恢复进程指令位置。外部命令、桌面动作、文件写入或远程请求可能已经产生效果；再次执行前应核对原始结果与外部状态。

## 停止与取消

非 Clock 智能体的停止执行路径清理待处理队列。有 `inflight` 时请求取消，当前执行在观察到取消并完成清理前仍可能显示 `working`；没有活动工作时返回 `idle`。Clock 使用对应类型的停止逻辑。

收到停止请求、外部工具停止、智能体状态回到空闲是不同阶段。原生 Harness 的取消与进程释放遵循适配器实现，不能只凭按钮点击认定外部进程已经退出。关闭浏览器或智能体小窗不会自动停止后端智能体。

## 与记忆、ledger 和 Harness 会话的区别

| 机制 | 作用 | 边界 |
| --- | --- | --- |
| 对话与事件日志 | 保存用户消息、结果与过程依据 | 不是完整的待处理队列备份 |
| 对话摘要与长期记忆 | 保留上下文、检索历史经验 | 不重建原生进程 |
| Responses step ledger | 记录模型步骤和工具开始/结束，暴露未完成结果的不确定性 | 需显式启用；不能撤销已发生的外部效果 |
| 整会话压缩检查点 | 在上下文压力下保存继续任务所需内容 | 与后端重启检查点不同 |
| Harness session | 按原生协议保存/续接对话 | 不保证所有原生交互、工具进程或权限流程可恢复 |

字段设置见[模型高级 JSON](settings/models.md#高级-json执行记录与整会话压缩)、[记忆设置](settings/defaults.md)和[Harness](harness.md)。

## 排查与源码入口

从智能体 **复制智能体路径** 找到记录目录，核对 API 当前状态、智能体运行记录与 Graph 的 `runner.events.jsonl`。受管理重启检查 `restart_recovery_enqueued`、检查点失败与启动日志；不要从旧磁盘字段推断当前进程状态。

- [运行状态存储](../src/web_backend/runtime_state_memory_store.py)
- [智能体状态存取与启动重置](../src/web_backend/node_config_store.py)
- [状态修复规则](../src/web_backend/node_state_machine.py)
- [受管理重启](../src/web_backend/restart_recovery.py)
- [应用启动顺序](../src/web_backend/facade.py)

上述说明来自源代码核对，不构成所有运行时的实际崩溃恢复验收。带日期的生命周期测试见[历史记录索引](history/README.md)。
