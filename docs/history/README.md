# 历史实验、修复与验收记录

[返回文档索引](../README.md)

本页集中索引历史证据，原文件保留原位置以避免破坏引用。报告中的版本、路径、测试成绩和部署状态只适用于记录时的环境；当前操作先查主指南。含实现说明的报告可以帮助追溯设计，但不能代替当前源码合同。

## 协作组与界面演进

当前入口：[协作组指南](../agent-groups-guide.md)、[Group 设置](../settings/groups.md)。

- [初期实现与验收计划](../agent-groups-implementation.md)
- [逐项验收](../agent-groups-acceptance.md)
- [验证过程](../agent-groups-validation.md)
- [2026-09-27 发布与游戏验收](../agent-groups-release-20260927.md)
- [分组操作与通知修复](../group-toggle-notifications-fix.md)
- [组框缩放](../group-frame-resize.md)
- [任务与动态双栏](../group-panel-columns.md)
- [任务保存反馈](../group-task-save-feedback.md)
- [对话回复与滚动](../group-chat-replies-scroll.md)
- [共享输入框与附件](../group-composer-attachments.md)
- [共享对话窗口及当时验证](../conversation-window-unification.md)
- [移动组聊及云端修正](../mobile-group-chat.md)
- [定向协作及实际开发练习](../group-directed-collaboration.md)

## Agent、模型和 Harness

当前入口：[模型与 Harness](../settings/models.md)、[Harness 合同](../harness.md)、[运行状态](../runtime-state-machine.md)。

- [AgentNode R30 冻结基线](../r30-agent-baseline.md)
- [Chat 模式分类调整](../chat-mode-simplification.md)
- [普通 Agent 与 Hermes 记忆比较](../agent-hermes-memory-comparison.md)
- [MiniMax Code / Codex 同模型实测](../benchmarks/minimax-codex-2026-09-20.md)
- [2026-10-21 Harness / Provider 验证](../validation/harness-provider-2026-10-21.md)
- [2026-10-21 OpenClaw 启动调查](../validation/openclaw-startup-2026-10-21.md)
- [2026-10-22 Harness 进程生命周期](../validation/harness-process-lifecycle-2026-10-22.md)
- [长期记忆机制与历史对比](../node-long-term-memory.md)

## 工具、桌面与性能诊断

当前入口：[能力系统](../capability-system.md)、[命令会话](../console-sessions.md)、[Computer Use](../computer-use.md)、[诊断](../settings/diagnostics.md)。

- [2026-09-20 工具烟测](../tool-smoke-2026-09-20.md)
- [2026-10-21 工具超时审计](../tool-timeout-audit.md)
- [2026-09-20 Computer Use 事故](../computer-use-incident-20260920.md)
- [节点打开与实时文本诊断](../node-open-diagnostics.md)
- [Linux 合并验收方法](../linux-merge-acceptance.md)
- [P2P 部署与 TURN 路径验证](../peer-network.md)

历史报告不随产品文案重写测试结果。后续复验应追加明确日期、代码版本、环境和证据边界，或新建报告并补充本索引。
