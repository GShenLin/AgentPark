const messages: Record<string, readonly [string, string]> = {
  // #8 Navigation history
  'navigation.back': ['Back', '后退'],
  'navigation.forward': ['Forward', '前进'],
  'navigation.backShortcut': ['Go back (Alt+Left / Alt+Shift+Left)', '后退（Alt+Left / Alt+Shift+Left）'],
  'navigation.forwardShortcut': ['Go forward (Alt+Right / Alt+Shift+Right)', '前进（Alt+Right / Alt+Shift+Right）'],
  'navigation.historyControls': ['Navigation history', '导航历史'],

  // #17 Declined command status & labels
  'memory.status.declined': ['Declined', '已拒绝'],
  'memory.status.rejected': ['Declined', '已拒绝'],
  'memory.status.permission_denied': ['Permission denied', '权限被拒绝'],
  'memory.detail.commandDeclined': ['Declined', '已拒绝'],
  'memory.detail.commandPolicyDeclined': ['Policy declined', '策略拦截'],
  'memory.detail.commandFailedExit': ['Failed (exit {code})', '失败（退出码 {code}）'],
  'memory.detail.commandSucceeded': ['Succeeded', '已成功'],
  'memory.detail.declineReason': ['Reason: {reason}', '原因：{reason}'],

  // #17 Persistent goal banner
  'goal.bannerLabel': ['Active goal', '当前目标'],
  'goal.armedSummary': ['Goal mode armed — next message starts the goal', '目标模式已就绪 — 发送下一条消息启动目标'],
  'goal.turnCount': ['Turn {count}', '第 {count} 轮'],
  'goal.stop': ['Stop goal', '停止目标'],
  'goal.disable': ['Disable', '关闭'],
  'goal.status.active': ['Active', '进行中'],
  'goal.status.armed': ['Armed', '待启动'],
  'goal.status.completed': ['Completed', '已完成'],
  'goal.status.stopped': ['Stopped', '已停止'],
  'goal.status.failed': ['Failed', '失败'],
  'goal.status.paused': ['Paused', '已暂停'],

  // #7 Billing cost estimation
  'gateway.billingEstimatedCost': ['Estimated cost', '估算费用'],
  'gateway.billingCostCoverage': ['Cost coverage', '计价覆盖'],
  'gateway.billingCostComplete': ['Estimated total: {cost}', '估算总额：{cost}'],
  'gateway.billingCostPartial': ['Estimated total: {cost} (partial coverage; missing rates for: {models})', '估算总额：{cost}（部分覆盖；以下模型缺少费率：{models}）'],
  'gateway.billingCostMissingRate': ['Estimated cost unavailable — missing pricing rates for: {models}', '暂无费用估算 — 以下模型缺少费率：{models}'],
  'gateway.billingCostMissingModel': ['Estimated cost unavailable — missing model identifiers in usage records', '暂无费用估算 — 用量记录缺少模型标识'],
  'gateway.billingCostUnavailable': ['—', '—'],

  // #16 MCP runtime status
  'mcpStatus.title': ['MCP Runtime Status', 'MCP 运行状态'],
  'mcpStatus.refresh': ['Refresh status', '刷新状态'],
  'mcpStatus.empty': ['No active MCP lifecycle records.', '暂无 MCP 运行状态记录。'],
  'mcpStatus.poolSessions': ['Active stdio sessions: {count}', '活跃 stdio 会话：{count}'],
  'mcpStatus.toolsCount': ['{count} tools', '{count} 个工具'],
  'mcpStatus.updatedAt': ['Updated {time}', '更新于 {time}'],
  'mcpStatus.state.configured': ['Configured', '已配置'],
  'mcpStatus.state.starting': ['Starting', '启动中'],
  'mcpStatus.state.ready': ['Ready', '就绪'],
  'mcpStatus.state.failed': ['Failed', '失败'],
  'mcpStatus.state.stopped': ['Stopped', '已停止'],

  // #1 Turn file checkpoints
  'checkpoints.button': ['Checkpoints', '文件检查点'],
  'checkpoints.title': ['Turn File Checkpoints', '回合文件检查点'],
  'checkpoints.refresh': ['Refresh', '刷新'],
  'checkpoints.close': ['Close', '关闭'],
  'checkpoints.loading': ['Loading checkpoints…', '正在加载文件检查点…'],
  'checkpoints.empty': ['No file checkpoints recorded for this session.', '当前会话暂无回合文件检查点。'],
  'checkpoints.fileCount': ['{count} files', '{count} 个文件'],
  'checkpoints.preview': ['Preview file changes', '预览改动'],
  'checkpoints.restore': ['Undo turn file changes', '撤销本轮文件修改'],
  'checkpoints.restoredSummary': ['Restored {restored} file(s), deleted {deleted} file(s)', '已恢复 {restored} 个文件，删除 {deleted} 个新增文件'],
  'checkpoints.conflicts': ['Skipped {count} conflicted files', '已跳过 {count} 个冲突文件'],

  // #18 Imported session compaction resume
  'import.resumeSession': ['Resume as session', '创建续聊会话'],
  'import.resumedSession': ['Created resumable session "{title}" ({messages} imported messages compacted).', '已创建续聊会话「{title}」（已压缩 {messages} 条导入消息为检查点）。'],
}

export const workspaceEnhancementsEn = Object.fromEntries(
  Object.entries(messages).map(([key, value]) => [key, value[0]]),
)

export const workspaceEnhancementsZh = Object.fromEntries(
  Object.entries(messages).map(([key, value]) => [key, value[1]]),
)
