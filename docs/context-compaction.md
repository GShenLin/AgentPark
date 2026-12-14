# 上下文压缩配置

系统设置 → 上下文压缩集中管理历史对话、工具上下文、运行中的整会话压缩，以及工具结果提交长度。供应商页面不再保存这些参数。

第一份是默认配置，适用于所有未单独指定的模型。添加配置时复制默认值，随后独立编辑；填写完整模型 ID，可每行一个或用逗号分隔。同一个模型 ID 只能分配到一份配置，同名模型在不同供应商下使用相同配置。不支持前缀、通配符或供应商优先级。删除专用配置后，对应模型恢复使用默认配置。

配置保存在 `config/config.json` 的 `conversationContext`：

```json
{
  "conversationContext": {
    "input_tokens": 24000,
    "retain_tokens": 6000,
    "summary_tokens": 4000,
    "profile_id": "ConversationCompaction",
    "runtime": {
      "toolContextCompactionEnabled": true,
      "toolContextCompactionEveryToolCalls": 30,
      "toolContextCompactionInputTokens": 200000,
      "toolContextCompactionOutputTokens": 0,
      "toolResultSubmissionMaxChars": 50000,
      "modelContextWindowTokens": 0,
      "sessionContextCompactionEnabled": false
    },
    "overrides": [
      {
        "id": "large-window",
        "name": "大窗口模型",
        "model_ids": ["model-id-a", "model-id-b"],
        "policy": {
          "input_tokens": 48000,
          "retain_tokens": 8000,
          "summary_tokens": 4000,
          "profile_id": "ConversationCompaction",
          "runtime": {
            "modelContextWindowTokens": 200000,
            "sessionContextCompactionEnabled": true,
            "sessionContextCompactionThresholdPercent": 80,
            "sessionContextCompactionRetainPercent": 16,
            "sessionContextCompactionMaxAttempts": 3
          }
        }
      }
    ]
  }
}
```

示例窗口仅用于说明配置结构，不能据此认定某个真实模型支持该大小。专用配置是完整策略，缺省字段使用系统默认值，而不是动态继承第一份；界面新增时会复制当前默认配置中的全部值。

## 各组参数

- 历史对话压缩：每次完成输出落盘后检查历史预算。`input_tokens` 至少为 4096；近期原文 `retain_tokens` 加摘要 `summary_tokens` 必须比历史预算至少小 1025。`profile_id` 指定后台摘要 AgentProfile。预算估算为 UTF-8 字节数 / 4，不是计费 token。历史记录不包含前面任务的工具审计明细。
- 工具上下文压缩：`toolContextCompactionEnabled` 控制开关；`EveryToolCalls`、`InputTokens`、`OutputTokens` 分别按普通工具次数和自上次压缩后的累计输入、输出触发；`CurrentInputTokens` 按单次输入触发；0 禁用相应条件。内部压缩工具不计入普通工具次数。
- 工具窗口占比：`toolContextCompactionContextPercent` 为 1–100 时按 `modelContextWindowTokens` 的占比触发，需要正整数窗口，且 `toolContextCompactionCurrentInputTokens` 必须为 0。占比为 0 表示不启用此条件。
- 整会话压缩：`sessionContextCompactionEnabled` 启用后必须填写真实窗口大小。`ThresholdPercent`、`RetainPercent` 默认 80、16，均为 1–100；`MaxAttempts` 默认为 3，允许 1–5。请求预算包含指令、工具定义、历史及当前输入。
- 工具结果长度：`toolResultSubmissionMaxChars` 默认 50000，必须为正整数，控制提交给模型的单条工具结果。完整产物按原有规则保留。
- 工具压缩内容上限：`toolContextCompactionMaxPromptChars` 默认 200000，`toolContextCompactionMaxCandidateChars` 默认 50000，最小 1000；`toolContextCompactionReplacementMaxChars` 默认 50000，最小 4000。

配置以实际选中的模型 ID 匹配，包括供应商配置多个模型时的非默认模型。Agent 创建和配置重读时解析运行时策略，后台历史检查独立解析同一模型策略。保存不会重写已经构造的请求；后续任务和后续配置读取使用新值。

## 一次性迁移

服务启动入口迁移旧供应商参数，先保留原历史预算及摘要预设，再将运行时压缩字段从 `modelProvider.json` 移出。原文件以 `.before-context-compaction-时间戳` 备份。写供应商文件失败时恢复工作区文件；迁移可重复执行。

不同供应商为同一模型 ID 配置了不同值时，迁移会明确报告冲突，不猜测优先级。可在 `config/.context-compaction-migration.json` 写入一次性选择，例如 `{"preferred_provider":"DaBaoJi"}`。启动成功迁移后删除该选择文件。不同模型的其他旧策略转换成专用配置。已有显式 `conversationContext.runtime` 时以工作区策略为准。

已迁移后，设置 API 拒绝再次在供应商配置中保存压缩字段，运行时只使用工作区匹配的策略。`agentStepLedgerEnabled` 是副作用审计与恢复开关，仍属于供应商配置。
