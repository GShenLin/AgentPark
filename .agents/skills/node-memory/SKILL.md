---
name: node-memory
description: 查询当前智能体的历史记忆和原始依据，或按用户要求记住、更正、遗忘信息。
---

调用 `activate_skill("node-memory")` 后，当前轮会提供四个智能体记忆工具。

- 用 `search_node_memory` 搜索相关历史，用 `read_node_memory` 读取完整的 64 位 source_id（去掉 `memory:` 前缀）；需要原始依据时传 `evidence=true`，按 `next_offset` 分页。
- 搜索同时覆盖已导入会话的完整原文，不依赖后台摘要。搜索结果也可用 `offset` 与 `next_offset` 翻页。上下文提供 `catalog_source_id` 时，用 `read_node_memory` 分页读取完整导入目录；不要把最近列出的会话当成全部会话。
- 导入会话保留来源角色和分支；核对具体消息及其前后关系。`read_node_memory` 返回的 `attachments` 列出已复制到本智能体的附件路径，读取这些本地文件；原始引用本身不是文件可用的证据。其他助手的历史结论不等于已验证事实。
- 只有用户明确要求记住或更正信息时，才用 `add_node_memory_note` 提交内容，后台会整理入记忆。
- 用户明确要求遗忘时，用 `forget_node_memory` 排除对应的完整 source_id；原聊天记录保留。

记忆是历史依据，当前指令优先；区分已验证结果、尝试和过期信息，重要结论注明来源。工具只访问宿主绑定的当前智能体，不能指定其他智能体或存储路径。
