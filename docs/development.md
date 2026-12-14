# 开发与扩展

[架构概览](architecture/agentpark-architecture-overview.md) · [平台概念](platform-concepts.md) · [文档索引](README.md)

AgentPark 的扩展点覆盖智能体、工具、Skill、Plugin、Provider 和 Harness。先确定要改变的行为与数据所有者，再选择边界。已有配置可以表达的需求，优先通过配置验证；需要新的执行语义时，再增加对应实现。

## 选择扩展点

| 需求 | 扩展位置 | 合同与参考 |
| --- | --- | --- |
| 改角色、模型和可用能力 | 智能体与 Profile | [预设](settings/presets-companion.md) |
| 重新组织已有工具、编辑描述 | Toolset 与工具提示词 | [Toolset](settings/toolsets.md)、[提示词合同](tool-prompts.md) |
| 教 Agent 一套可复用的方法 | Skill | [编写指南](skill-plugin-authoring.md) |
| 增加一个确定的可调用操作 | Python 工具或声明式 Skill 脚本 | [能力系统](capability-system.md)、`functions/` |
| 接入外部工具服务 | MCP 配置与会话加载 | [MCP 设置](settings/defaults.md#11-mcp-服务器) |
| 组合一套能力资源 | Plugin 清单 | [Plugin 合同](skill-plugin-authoring.md#agentpark-plugin-manifest) |
| 增加有独立端口和执行语义的处理步骤 | `nodes/` 智能体类型 | `nodes/base_node.py`、`nodes/append_node.py` |
| 接入新的模型协议 | Provider 与参数映射 | [参数映射](agent-parameter-mapping.md)、[功能矩阵](provider-feature-matrix.md) |
| 接入原生 Agent 执行器 | Harness 适配 | [Harness](harness.md) |
| 在现有事件上追加动作 | Runtime Events 配置 | [运行事件](settings/events-theme.md#runtime-events) |

## 新能力应先定义的内容

1. 输入、输出和错误结构，以及能否处理附件或结构化消息。
2. 所需权限、工作目录和目标设备，是否产生外部副作用。
3. 配置由谁保存，何时生效，正在执行时是否允许修改。
4. 取消、超时、重试和进程退出时的状态语义。
5. 记录、诊断与可验证的成功条件。

指令和描述可以指导模型，但参数、权限与数据完整性应由代码校验。不能以更多提示词代替协议约束，也不能靠吞掉错误使扩展看起来成功。

## 扩展智能体

参考 [BaseNode](../nodes/base_node.py) 与 [Append](../nodes/append_node.py)：智能体实现提供名称、说明、`config_defaults`、`config_schema`、输入输出端口及 `on_input`。实例配置与运行时上下文由平台提供，输出应遵循既有消息和路由协议。

开发时分别验证 schema 生成、创建与保存、输入处理、输出端口、取消和错误。文本处理智能体应明确附件是否保留；有状态智能体应说明状态归属和并发语义。不要绕过 `NodeConfigService` 写入通用智能体配置或将进程内队列塞入持久化字段。

当前智能体发现与模板行为以 [node_catalog.py](../src/web_backend/node_catalog.py) 和 `nodes/` 装载路径为准。新增文件后要通过实际智能体目录与创建流程验证，不能只通过一次模块导入就宣称前端已注册。

## 扩展工具、Skill 与插件

工具应同时提供明确声明和可调用实现。Toolset 的成员使用 `module:function` 引用，不嵌套集合；模型看到展开后的工具声明。脚本仅放入 Skill 的 `scripts/` 不会自动成为工具，必须按 [skill.json 合同](skill-plugin-authoring.md#executable-skill-scripts)声明。

能力应保留来源、依赖和加载错误。验证工具注册时既要检查函数映射，也要检查发送给模型的声明列表；激活、停用和重建后仍应保持工具名称唯一。授权失败或服务启动失败不能伪装成空结果。

## 扩展 Provider 与 Harness

Provider 应通过现有工厂与显式参数映射接入；通用配置与 HTTP 协议字段分开。新增模型字段时同步智能体 schema、能力矩阵与协议测试，不通过捕获类型错误删除参数后重试。[参数映射](agent-parameter-mapping.md)给出已有调用范式和测试入口。

Harness 需定义发现与安装、授权、模型选择、工作目录、原生会话、流事件、工具结果、取消和退出语义。共享智能体界面不意味着工具、记忆或权限完全一致；用户文档应列出适配边界，验证报告应记录实际执行器版本。

## 本地验证

使用已安装依赖的同一 Python 解释器。以下是按改动范围选择的入口，不是每次修改都必须运行全套的清单：

```powershell
python -m src.cli doctor --json
npm --prefix webui run build
python -m pytest tests/test_http_transport_boundary.py -q
```

- 配置或能力变更：验证正常输入、无效字段、缺依赖以及生效时机。
- Provider/Harness 变更：先检查结构和协议，再执行受控的真实请求与工具任务。
- 前端交互：构建之后验证实际目标界面；构建成功不能替代点击和渲染验收。
- 网络变更：项目 HTTP/HTTPS 使用 [CurlHttpTransport](../src/providers/curl_transport.py)，必须运行传输边界检查。
- 文档变更：检查本地链接、章节锚点、源码入口与示例；历史测试结果不能改写成当前验证。

## 维护文档

README 说明平台定位与主要用途；[概念](platform-concepts.md)解释对象；[Settings](settings/README.md)说明操作和保存；专题文档维护技术合同；[历史索引](history/README.md)保存实验、事故与验收记录。未来方案集中在[长期架构](long-term-architecture.md)，明确实施状态。

变更字段、默认行为、入口或生命周期时更新对应主文档，并从 README / 索引可达。避免复制个人机器端口、精确文件数量和随时变化的模块行数。工程约束以 [AGENTS.md](../AGENTS.md) 为准。
