# OpenViking 对接方案对比：JiuwenClaw vs OpenClaw

## 结论

**核心语义基本一致，但工程实现和部署细节有差异。**

JiuwenClaw 的 OpenViking 集成在数据流和生命周期语义（assemble / afterTurn / recall / 工具 / 映射）上与 OpenClaw plugin 对齐，但进程管理、接入文件和 `history.json` 双写策略是 JiuwenClaw 特有的工程实现。

---

## 一致的地方（对齐 OpenClaw plugin 逻辑）

| 能力 | 说明 |
|------|------|
| `assemble()` | 两者都通过 `ContextProcessor.on_get_context_window()` 拦截，调用 `get_session_context` 获取压缩视图，并把 `latest_archive_overview`、`messages` 转换成 openjiuwen `BaseMessage` 替换原始上下文。 |
| `afterTurn()` | 都在 `DeepAgentRail.after_invoke()` 中实现：提取本轮新增消息 → `add_session_message()` 增量写入 → 检查 `pending_tokens` → 触发异步 `commit_session()`。 |
| `auto-recall` | 都在 `before_invoke()` 启动异步 `find()` prefetch，在 `before_model_call()` 等待结果并注入 `<relevant-memories>` prompt block。 |
| 显式工具 | 都注册了 `memory_recall`、`memory_store`、`ov_archive_expand`（以及 `ov_read_uri`）供 Agent 主动调用。 |
| Session/Agent 映射 | `session_mapper.py` 直接**复刻了 OpenClaw plugin 的映射规则**（SHA-256 生成稳定 ID、非法字符替换、`agent:` 前缀解析等）。 |
| Tool 消息配对修复 | `_sanitize_tool_use_result_pairing()` 的逻辑与 OpenClaw plugin 保持一致。 |

---

## 不一样的地方（因 JiuwenClaw 架构差异）

| 差异点 | JiuwenClaw 当前实现 | 原因/背景 |
|--------|---------------------|-----------|
| **进程管理** | 新增了 `process_manager.py`，由 JiuwenClaw 内部启动 `openviking.server.bootstrap` 子进程（Local Embedded）。 | 方案要求“JiuwenClaw 管理 OpenViking 生命周期”，所以要在 `create_instance()` 时自动拉起、在 `cleanup()` 时优雅关闭。 |
| **接入点** | 挂载在 `interface_deep.py` 的 `create_instance()` 和 `interface.py` 的 `before_reset()` 上。 | JiuwenClaw 的 Facade + DeepAdapter 架构与 OpenClaw 的入口不同。 |
| **history.json 双写** | 明确保留 `history.json` 作为 UI 后备，OpenViking 只作为 LLM 上下文的“真相源”。 | 为了兼容现有 Web UI 的历史记录读取逻辑（`agent_ws_server.get_conversation_history()` 仍读 `history.json`）。 |
| **Processor 注入时机** | 在 `create_deep_agent()` 完成后，通过修改 `react_agent._config.context_processors` 动态追加。 | 因 JiuwenClaw 的 `common_kwargs` 不直接暴露 `context_processors` 字段，所以采用后置注入；OpenClaw 可能是在构造 `ReActAgentConfig` 时直接传入。 |

---

## 文件清单

### 新增文件
- `jiuwenclaw/agentserver/memory/openviking/config.py`
- `jiuwenclaw/agentserver/memory/openviking/client.py`
- `jiuwenclaw/agentserver/memory/openviking/session_mapper.py`
- `jiuwenclaw/agentserver/memory/openviking/process_manager.py`
- `jiuwenclaw/agentserver/memory/openviking/processor.py`
- `jiuwenclaw/agentserver/memory/openviking/rail.py`
- `jiuwenclaw/agentserver/memory/openviking/tools.py`

### 修改文件
- `jiuwenclaw/agentserver/memory/config.py`
- `jiuwenclaw/agentserver/deep_agent/interface_deep.py`
- `jiuwenclaw/agentserver/interface.py`
