# JiuwenClaw Agent 运行时记忆生命周期详解

> 基于源码级梳理，覆盖记忆的保存、摘要/压缩、读取检索及触发事件，供二次开发参考。

---

## 一、整体分层：原始历史 vs. 语义记忆

JiuwenClaw 的记忆持久化是**两层架构**：

| 层级 | 存储位置 | 内容形态 | 用途 | 写入主体 |
|------|---------|---------|------|---------|
| **原始会话历史** | `sessions/{session_id}/history.json` | JSON 数组，逐条 user/assistant 消息 | UI 展示、会话恢复、上下文拼接 | 系统（`session_history.py`）自动写入 |
| **语义记忆文件** | `memory/YYYY-MM-DD.md`<br>`memory/USER.md`<br>`memory/MEMORY.md` | Markdown，结构化知识/摘要/索引 | 长期记忆检索、跨会话知识召回 | **Agent 自身**通过 `write_memory` 工具写入 |

**关键结论**：代码仓里**不存在**自动把 `history.json` 归档总结成 `memory/YYYY-MM-DD.md` 的离线任务。`memory/*.md` 文件是由 Agent 在 ReAct 循环中主动调用 `write_memory` 工具写进去的。`history.json` 只供前端历史查询和会话元数据使用。

---

## 二、保存（Save）的生命周期

### 2.1 原始历史保存 — `history.json`

**触发时刻**：每次用户发送消息、以及 Agent 最终输出内容后。

**执行链路**（以流式请求为例，`agentserver/interface.py`）

1. **用户消息落盘**：`JiuWenClaw.process_message_stream()` 在构造 `inputs` 之前，先调用 `append_history_record(role="user", content=query, ...)`。
2. **Assistant 消息落盘**：当 Agent 输出最终内容后，再次调用 `append_history_record(role="assistant", event_type="chat.final", content=content_str, ...)`。

**实现机制**（`agentserver/session_history.py`）：
- 使用一个**后台线程 + `queue.Queue`**（`_WRITE_QUEUE`，容量 20000）做异步写入，避免阻塞主事件循环。
- 写入格式为 `sessions/{session_id}/history.json`，JSON 数组，每次 `append` 都是先读全文件、追加元素、再写回。
- 同一次写入会联动更新 `session_metadata.py` 里的 `metadata.json`（消息计数、最后消息时间、自动生成标题等）。

### 2.2 语义记忆保存 — `memory/*.md`

**触发时刻**：Agent 在推理过程中自主决定调用 `write_memory` 工具时。

**执行链路**：
1. `write_memory` 是注册给 DeepAgent 的一个 `@tool` 装饰器工具（`agentserver/tools/memory_tools.py`）。
2. Agent 可以将对话摘要、用户偏好、待办事项、关键决策等写入：
   - `memory/YYYY-MM-DD.md` — 当日会话摘要
   - `memory/USER.md` — 用户画像/长期偏好
   - `memory/MEMORY.md` — 记忆索引目录
3. 工具内部直接做文件 IO（`open(..., "a" / "w")`），写入工作区 `memory/` 目录。
4. **文件变更被索引**：`MemoryIndexManager` 通过 `watchdog` 文件监控器（`manager.py`）检测到 `memory/*.md` 变更后，会在 debounce（默认 2s）后触发 `sync(reason="watch")`，重新对变更文件做 embedding 和 FTS5 索引。

### 2.3 会话元数据保存 — `metadata.json`

与 `history.json` 异步联动更新，使用独立的 `_METADATA_QUEUE`（`session_metadata.py`），维护 `title`、`message_count`、`last_message_at` 等。

---

## 三、摘要/压缩（Summary/Compression）的生命周期

这里有两条完全不同的压缩链路：

### 3.1 上下文压缩 — `ContextEngineeringRail`（运行时动态压缩）

这不是把历史写成 memory 文件，而是**在 ReAct 循环内部对过长的对话上下文进行实时压缩/卸载**，以控制 token 长度。

**触发条件**：
- 仅当 `mode == "plan"` 且 `context_engine_config.enabled == true` 时启用（`interface_deep.py`）。
- `agent` 模式下也会注册一个轻量版 `JiuClawContextEngineeringRail`，但 `preset=False`，通常不启用积极压缩。

**执行链路**：
1. `JiuClawContextEngineeringRail` 继承自 openjiuwen 的 `ContextEngineeringRail`，在 `before_model_call` 时注入系统提示（`context_engineering_rail_ext.py`）。
2. 当上下文长度超过阈值时，openjiuwen 内部会调用配置的 Processor（如 `MessageSummaryOffloader`、`DialogueCompressor`、`CurrentRoundCompressor` 等）把旧消息替换为摘要或 `[OFFLOAD: handle=..., type=...]` 占位符。
3. 压缩事件通过 `JiuClawStreamEventRail` 向前端发射 `context.compressed` 事件（`stream_event_rail.py`），前端会显示「上下文已压缩」提示。
4. Agent 仍可通过 `reload_original_context_messages` 工具按需还原被 offload 的内容。

**注意**：这种压缩产物是**内存中的临时摘要块**，不会自动落盘到 `memory/YYYY-MM-DD.md`。

### 3.2 技能自演进摘要 — `SkillEvolutionRail`

当 `evolution.enabled == true` 且 `mode == "plan"` 时启用（`interface_deep.py`）：
1. 对话结束后，`SignalDetector`（openjiuwen 内置）扫描对话历史，检测用户纠正、失败、重复请求等信号。
2. `SkillEvolver` 调用 LLM 生成最多 2 条演进条目，作用于 Skill 的 `description` 或 `body`（Instructions/Examples/Troubleshooting）。
3. 用户审批后合并到 `.skill` 包。

这属于**技能层面的记忆进化**，而非用户个人记忆。

---

## 四、读取/检索（Read/Retrieve）的生命周期

JiuwenClaw 的记忆读取有两条互斥路线，取决于 `memory.mode` 配置（`local` 或 `cloud`）。

### 4.1 Local 模式（默认）— `MemoryRail` + `MemoryIndexManager`

**核心组件**：
- `MemoryRail`：openjiuwen 提供的 Rail，在 ReAct 循环的 `before_invoke` / `before_model_call` 钩子中执行。
- `MemoryIndexManager`：本地 SQLite（`sqlite-vec` + `FTS5`）混合检索引擎。

**触发时刻与执行链路**：

| 阶段 | 钩子 | 行为 |
|------|------|------|
| **before_invoke** | 每次调用 Agent 前 | 提取最后一条用户消息作为 query，启动异步 `prefetch_task` 做向量检索（`MemoryIndexManager.search()`） |
| **before_model_call** | 每次调用 LLM 前 | 等待 `prefetch_task` 完成，把检索到的 top-k 记忆片段注入 `system_prompt_builder` 的 `memory` section |

**模式差异**（`interface_deep.py`）：
- **`plan` 模式**：注册 `MemoryRail`。只要 embedding 配置完整，每次用户提问前都会自动检索相关记忆并注入系统提示。
- **`agent` 模式**：**显式卸载** `MemoryRail`。因此 agent/fast 模式下不会自动注入记忆；如果 Agent 想查记忆，必须**显式调用** `memory_search` 工具。
- **`team` 模式**：TeamAgent 的生命周期由 `TeamManager` 管理，绕过 SessionManager，但 rail 的注册/卸载逻辑与主 Adapter 一致（plan 下保留，agent 下卸载）。

**检索细节**（`MemoryIndexManager.search()`）：
- 数据源：`memory/*.md`（包括 `YYYY-MM-DD.md`、`USER.md`）以及 `sessions/*.jsonl`。
- 混合检索：向量相似度（`sqlite-vec`）+ 关键词 BM25（`FTS5`），默认权重 0.7:0.3。
- **排除规则**：`MEMORY.md` 和最近两天（today/yesterday）的 `YYYY-MM-DD.md` 在 `memory_search` 时会被排除（`manager.py`），因为近期的内容已经在系统提示或上下文中了。

### 4.2 Cloud 模式 — Extension Hook

**触发时刻**：

1. **MEMORY_BEFORE_CHAT**（`interface.py`）  
   在把请求提交给 DeepAgent **之前**，`JiuWenClaw` 门面会触发 `ExtensionRegistry.get_instance().trigger(MEMORY_BEFORE_CHAT, mem_ctx)`。  
   外部扩展（如对接向量数据库或知识图谱的插件）向 `mem_ctx.memory_blocks` 追加记忆文本，最后合并成 `memory_block` 字段注入 `inputs`。

2. **MEMORY_AFTER_CHAT**（`interface.py`）  
   在 Agent 输出完整回复后，触发 `MEMORY_AFTER_CHAT` hook。  
   扩展可以在此刻把本次对话的新知识写回外部记忆系统。

**特点**：
- Cloud 模式下**不注册** `MemoryRail`，也不使用本地 `MemoryIndexManager`。
- 记忆的读取和写入完全委托给外部 Extension。
- 适合需要统一云端记忆中心、或与企业知识库对接的场景。

---

## 五、完整时序图：一次用户请求的触发事件链

以 **`plan` + `local` 模式**、流式请求为例：

```
1. 用户输入
   ├─→ Gateway → MessageHandler._forward_loop()
   ├─→ E2AEnvelope → AgentWebSocketServer
   │
2. AgentServer 接收 (agent_ws_server.py)
   ├─→ JiuWenClaw.process_message_stream()
   │
3. 原始历史保存（用户消息）
   ├─→ append_history_record(role="user") → 入队 _WRITE_QUEUE → 异步写 history.json
   ├─→ update_session_metadata() → 异步写 metadata.json
   │
4. 构建 inputs (interface.py)
   ├─→ local 模式: 直接构造 inputs
   └─→ cloud 模式: 触发 MEMORY_BEFORE_CHAT → 组装 memory_block → 注入 inputs
   │
5. SessionManager 提交任务
   ├─→ DeepAgent.run_stream()
   │
6. ReAct 循环内部（openjiuwen）
   ├─→ before_invoke: MemoryRail 启动 prefetch_task（异步检索本地记忆）
   ├─→ before_model_call:
   │     ├─→ MemoryRail 等待 prefetch 完成，注入记忆到 system prompt
   │     └─→ ContextEngineeringRail（若启用）检查上下文长度，必要时压缩并发射 context.compressed
   │
7. LLM 生成 → 流式 chunk 返回 Gateway → 前端渲染
   │
8. 原始历史保存（Assistant 消息）
   ├─→ append_history_record(role="assistant", event_type="chat.final") → history.json
   │
9. Cloud 模式收尾
   └─→ 触发 MEMORY_AFTER_CHAT（local 模式跳过）
   │
10. 可能的记忆写入（异步）
    ├─→ 如果 Agent 在推理中调用了 write_memory → 写入 memory/*.md
    └─→ watchdog 检测到文件变化 → debounce 2s → MemoryIndexManager.sync(reason="watch")
        → 重新 embedding / FTS5 索引
```

---

## 六、关键源码速查

| 阶段 | 文件 | 关键函数/行 |
|------|------|------------|
| 原始历史写入 | `agentserver/session_history.py` | `append_history_record()`, `_WRITE_QUEUE` |
| 会话元数据 | `agentserver/session_metadata.py` | `update_session_metadata()`, `_METADATA_QUEUE` |
| Local 记忆检索 | `agentserver/memory/manager.py` | `MemoryIndexManager.search()`, `sync()`, `_index_chunk()` |
| 记忆工具 | `agentserver/tools/memory_tools.py` | `write_memory`, `memory_search`, `memory_get` |
| MemoryRail 注册 | `agentserver/deep_agent/interface_deep.py` | `_build_memory_rail()`, `_update_rails_for_mode()` |
| Cloud Hook 触发 | `agentserver/interface.py` | `process_message_stream()` 中 `MEMORY_BEFORE_CHAT` / `MEMORY_AFTER_CHAT` |
| 上下文压缩 | `agentserver/deep_agent/rails/context_engineering_rail_ext.py` | `JiuClawContextEngineeringRail.before_model_call()` |
| 流式事件发射 | `agentserver/deep_agent/rails/stream_event_rail.py` | `context.compressed`, `tool_call`, `tool_result` |

---

## 七、二次开发要点

1. **如果你要做「自动总结 history.json 到 memory」**：当前框架里没有这个闭环。你需要：
   - 在对话结束后（或定时任务中）读取 `sessions/{sid}/history.json`；
   - 调用 LLM 生成摘要；
   - 通过 `write_memory` 或直接用 `MemoryIndexManager` API 写入 `memory/YYYY-MM-DD.md`。

2. **如果你想让 agent 模式也自动注入记忆**：当前 `agent` 模式会卸载 `MemoryRail`。你可以修改 `_update_rails_for_mode()`，在 `agent` 模式下保留 `MemoryRail`，但这会增加每次请求的 token 开销。

3. **如果你想替换本地向量检索**：把 `memory.mode` 改为 `cloud`，然后写一个 `BaseExtension` 子类，注册 `MEMORY_BEFORE_CHAT` 和 `MEMORY_AFTER_CHAT` 事件即可。

4. **注意 `.jsonl` 与 `.json` 的不一致**：`MemoryIndexManager._sync_session_files()` 查找的是 `sessions/*.jsonl`（`manager.py`），但 `session_history.py` 写的是 `history.json`。这意味着**当前本地记忆索引不会自动包含原始会话历史**。如果你希望会话历史可被检索，需要让 Agent 主动把关键对话写入 `memory/*.md`，或者修改 `_sync_session_files()` 让它也读取 `history.json`。