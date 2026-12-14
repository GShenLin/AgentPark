# Agent 运行时缓存与存储热路径说明

本文记录 AgentPark 智能体运行时在会话列表、Skill 加载与记忆写入路径上的当前实现方案、适用边界与可复现验证方式。

## 定位与总体思路

这组改动以**工程结构与存储边界优化**为主，配合局部**时间复杂度收敛与批量摊销**：

- **工程结构层面**：将原本每次调用都直接穿透到磁盘目录扫描、多文件 JSON/YAML 解析、Windows `realpath` 路径解析以及深拷贝的操作，收敛为“有界进程内缓存 + `os.stat` 戳校验 + 写入穿透更新”，避免重复的 I/O 与对象构造。
- **算法与复杂度层面**：
  - 会话列表读取与去重追加从随对象数线性增长的 $O(N)$ 全量目录/文件扫描，转为冷启动后 $O(1)$ 内存索引命中与集合查重。
  - 活跃记忆归档从固定低阈值触发的频繁整表重写，转为带滞回区间的批量归档（保持活跃区不拆分当前未完成轮次）。

所有改动均保留既有约束：磁盘文件格式与目录结构不变、跨进程文件锁与原子写策略不变、返回给调用方的可变对象继续做副本隔离，且支持在外部进程修改文件后通过 `stat` 戳或短周期校验恢复一致性。

---

## 一、会话索引缓存

- 相关模块：[node_session_cache.py](../src/node_storage/node_session_cache.py)、[node_session_store.py](../src/node_storage/node_session_store.py)

### 实现机制

1. **按节点目录分片的有界 LRU 索引**：`_CACHE`（上限 `MAX_CACHED_NODES = 256`）以规范化节点目录为键缓存默认会话（`default.json`）、附加会话字典、排序规则（`order.json`）以及预排好序的列表投影。
2. **冷扫描改用 `os.scandir`**：冷加载与增量刷新阶段遍历 `sessions/` 时跳过逐个构造 `Path.resolve()`，结合单文件 `(size, mtime_ns, ctime_ns)` 戳跳过未变化 `session.json` 的重新读取与 JSON 解析。
3. **写通（Write-Through）与分层校验**：
   - `write_session()` 与 `move_session()` 落盘后分别调用 `on_session_written()` 和 `on_order_written()` 同步更新内存投影。
   - `list_sessions()` 与 `_additional_sessions()` 命中缓存前仅检查 `sessions/` 目录、`default.json`、`order.json` 三处 `stat` 戳，每 5 秒（`REVALIDATE_INTERVAL_SECONDS = 5.0`）做一次全量重校验。
   - 单条读取 `read_cached_document()` 每次直接核对目标 `default.json` 或 `session.json` 的文件 `stat` 戳，变化则立即重载并回填缓存。
4. **隔离副本**：返回前执行浅拷贝及 `completion_cursor` 拷贝（`_clone_session`），防止调用方原地修改污染缓存。

### 边界与取舍

- 若其他进程在节点目录内新增/删除会话目录、修改 `default.json` 或 `order.json`，下一次 `list_sessions()` 会因 `stat` 变化立即刷新；若外部进程仅原地改写某个已存在会话的 `session.json` 内容，`read_session()` 会立即感知，`list_sessions()` 最多在 `REVALIDATE_INTERVAL_SECONDS`（5 秒）窗口后感知。

---

## 二、Skill 加载与配置/发现缓存

- 相关模块：[agent_skill_cache.py](../nodes/agent_skill_cache.py)、[agent_skill_loader.py](../nodes/agent_skill_loader.py)、[workspace_settings.py](../src/workspace_settings.py)、[discovery_cache.py](../src/capabilities/discovery_cache.py)

### 实现机制

1. **Skill 根定位与定义双层 LRU 缓存**：
   - 根解析缓存（`_ROOT_CACHE`，上限 512）：记录 `(roots_tuple, workspace_skill_root, ref_key)` 到命中根目录的映射及前序高优先级根的检查戳，避免每轮重新跨多级根目录探测。
   - 定义缓存（`_SKILL_CACHE`，上限 256）：缓存不可变字段为主的 `SkillDefinition`，并缓存根目录规范路径（`_REALPATH_CACHE`），消除命中路径上对 `_resolve_skill_dir()` / `nt._getfinalpathname` 的重复调用。
2. **分级失效校验**：
   - 每次命中实时校验 `skill_dir`、`SKILL.md`、`skill.json` 与 `agents/*.yaml` 的 `stat` 戳，确保主指令与依赖/脚本声明编辑后立即可见。
   - `references/`、`scripts/`、`assets/` 下静态资源列表在 `RESOURCE_REVALIDATE_SECONDS = 2.0` 秒窗口内跳过叶子文件逐个 `stat`，超过窗口后再校验。
   - 通过 `register_discovery_cache_invalidator` 接入 [cache_hooks.py](../src/skills/cache_hooks.py)，响应 `invalidate_discovery_cache("skills")` 显式清理。
   - 返回时对可变字段 `mcp_server_configs` 执行副本克隆，并保留越界路径与符号链接安全校验（`_load_skill_uncached`、`_load_workspace_skill`）。
3. **工作区配置与能力选项发现去重开销**：
   - [workspace_settings.py](../src/workspace_settings.py) 对 `load_workspace_settings()` 增加基于 `config/config.json` 文件 `stat` 戳的缓存，并在 `save_workspace_settings()` 时同步刷新，返回递归浅克隆字典/列表。
   - [discovery_cache.py](../src/capabilities/discovery_cache.py) 对工具/Skill 选项列表（原始类型扁平字典构成的列表）使用 `[dict(item) for item in value]` 替代通用的 `copy.deepcopy`。

### 边界与取舍

- `_load_skill()` 热命中耗时降至 ~1.4 ms（8 个 Skill），剩余开销主要来自每轮构建 `default_skill_roots()` 列表与对 `SKILL.md` / 目录的实时 `os.stat` 校验；保留实时校验以兼顾本地开发期修改 `SKILL.md` 后无需重启立即生效。

---

## 三、活跃记忆滞回归档与提交热路径

- 相关模块：[node_memory_limits.py](../src/node_storage/node_memory_limits.py)、[node_memory_archive.py](../src/node_storage/node_memory_archive.py)、[writer.py](../src/node_storage/memory/writer.py)、[node_memory_active_state.py](../src/node_storage/node_memory_active_state.py)、[node_conversation_activity.py](../src/node_storage/node_conversation_activity.py)

### 实现机制

1. **滞回批量归档（Hysteresis Batch Archiving）**：
   - 将 `DEFAULT_MAX_ACTIVE_MEMORY_ENTRIES` 由 `20` 调整为 `200`。
   - 在 `_archive_end_for_complete_turns()` 中区分两类阈值：当配置上限 `<= 20` 时按精确溢出条数归档（兼容小阈值配置与测试断言）；当上限 `> 20` 且触发归档时，目标保留容量设为 `max(20, limit // 2)`，并在完整用户轮次起点 `user_starts` 处切分，将频繁的单条触发 rewrite 摊销为批量归档，同时维持“不拆散最新进行中用户轮次”的既有契约。
2. **活跃区 ID 索引去重**：
   - `append_node_memory_entry_once()` 引入 `_ACTIVE_IDS = ArchiveIdIndex(max_files=64)`，按活跃 `messages.jsonl` 文件身份与修订戳缓存已有记录 ID 集合，仅在未发生归档轮转的增量追加后原地追加集合，避免每次去重都全量解析整份活跃 JSONL。
3. **状态缓存复用与轻量提交时间戳**：
   - `load_committed_active_memory_state()` 复用 `_STATE_CACHE`（校验 `.active-memory-state.json` `stat` 戳），减少只读检查时的重复 JSON 解析。
   - `record_conversation_commit()` 在仅写单一正整数时间戳的热路径上省略 Pydantic 模型实例化序列化，直接以一致格式写入 `.conversation-activity.json`；读取侧 `read_conversation_commit()` 保留 `ConversationActivity.model_validate` 严格校验。

### 边界与持久性下限

- `.node-memory.lock` 跨进程文件锁、`messages.jsonl` 与 `memory.md` 追加写盘，以及 `.active-memory-state.json` 和 `.conversation-activity.json` 的原子替换（`atomic_write_text`）均未放宽。因此单条持久化追加在本地 Windows NTFS 下仍存在约 `1.4–2.0 ms` 的物理落盘下限，本次主要消除了超限归档改写长尾毛刺与重复全表扫描。

---

## 四、可复现基准与验证记录（2026-12-07）

本地 Windows 隔离基准脚本为 [perf_agent_benchmark.py](../scripts/perf_agent_benchmark.py) 与 [perf_agent_bench_cases.py](../scripts/perf_agent_bench_cases.py)，相关自动化回归位于 [test_agent_perf_optimizations.py](../tests/test_agent_perf_optimizations.py)。

| 指标（临时目录隔离实测） | 优化前 | 优化后 | 变化 |
| --- | ---: | ---: | --- |
| `list_sessions`（100 会话 P50 / P95） | 41.590 / 72.568 ms | 0.103 / 0.209 ms | 403.8x / 347.2x |
| `list_sessions`（100 会话冷首次 Max） | 1273.595 ms | 440.544 ms | 2.9x |
| `load_node_skills`（8 个 Skill Warm Mean） | 19.327 ms | 1.395 ms | 13.9x |
| `append_node_memory_entry`（200 条 Mean / P95） | 12.037 / 21.393 ms | 1.993 / 1.928 ms | 6.0x / 11.1x |
| `append_node_memory_entry_once`（200 条 Mean / P95） | 17.124 / 21.541 ms | 1.780 / 2.172 ms | 9.6x / 9.9x |
| 多智能体并发轮次（4 Agents Mean / 吞吐） | 89.148 ms / 44.69 turns/s | 47.100 ms / 84.57 turns/s | 1.89x |

复现命令：

```powershell
.\.venv\Scripts\python.exe scripts/perf_agent_benchmark.py --json
.\.venv\Scripts\pytest.exe tests/test_agent_perf_optimizations.py tests/test_node_session_management.py tests/test_queue_reorder_and_sessions.py tests/test_node_session_copy.py tests/test_agent_skill_loader.py tests/test_skill_lifecycle.py tests/test_skill_roots.py tests/test_skill_script_tools.py tests/test_node_memory_store.py tests/test_deletion_undo.py tests/test_clear_log_script.py tests/test_architecture_boundaries.py tests/test_http_transport_boundary.py -v
```
