# Toolset：工具组合与提示词

[Settings 索引](README.md) · [能力系统](../capability-system.md) · [Skill 管理](skills.md)

设置入口 ID 为 `toolsets`，界面文案可能显示为 Tools / 工具。配置保存到 `config/toolsets.json`，用于组合已有 Python 工具与覆盖模型看到的工具描述。工具实现和参数 schema 仍由代码定义。

## 创建或修改工具集合

1. 打开工具设置，在 Toolset 编辑区选择已有集合或新建集合 ID。
2. 填用途说明，搜索并勾选所需工具，核对每个工具的来源模块。
3. 点击页顶保存。
4. 在目标普通 Agent 的 Tools 中选择该集合，保存智能体并发起新任务。
5. 查看实际工具声明和调用结果，确认集合展开后的能力符合预期。

集合 ID 使用 Python 标识符形式：字母或下划线开头，后续为字母、数字或下划线。集合成员是 `module:function`，每个引用必须指向实际导出的工具，不支持嵌套 Toolset，也不允许同一集合重复引用。

```json
{
  "toolsets": {
    "project_reader": {
      "description": "项目资料读取工具",
      "tools": []
    }
  },
  "deleted_toolsets": [],
  "tool_prompts": {}
}
```

这是结构示例，空集合不提供工具。通过当前工具目录选择真实引用，不从显示名称猜模块名。智能体保存集合名，运行时展开为独立工具，继续应用既有权限过滤。

## 删除与恢复

删除集合需要确认并保存。`deleted_toolsets` 记录删除状态；已有智能体继续引用被删除集合会明确报错，不会悄悄重新启用同名模块的默认工具。

先检查并调整引用智能体。需要恢复时可用相同 ID 重新创建并配置，保存后再验证。未知工具引用在编辑器中保留错误提示，可显式移除或修复对应实现。

## 工具提示词

在 Tool prompts 编辑工具描述并保存；键是完整的模型可见工具名。未列出的 MCP、插件和 Skill 工具可通过完整名称添加覆盖。覆盖只修改描述，不修改参数、调用实现、权限或集合成员。

新创建的 Agent 运行时读取一份提示词快照；当前执行中稍后激活的 Skill 也沿用该快照。空字符串表示明确使用空描述，删除覆盖键才恢复源码默认。详细格式见[工具提示词合同](../tool-prompts.md)。

## 失败定位与源码

保存失败先检查集合 ID、重复/失效引用、未知字段和描述类型；加载失败检查实际 Python 声明和函数。修改集合不意味着外部服务已授权，也不替原生 Harness 配置工具目录。

源码：[toolset_registry.py](../../src/tool/toolset_registry.py)、[ToolsetSettingsForm.vue](../../webui/src/components/settings/ToolsetSettingsForm.vue)。运行时选择和 Skill 激活的区别见[能力系统](../capability-system.md)。
