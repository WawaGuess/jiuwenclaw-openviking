# OpenViking 接管 JiuwenClaw Local 模式生命周期 — 设计方案

## Context

用户希望在不切换 `memory.mode` 的前提下（保持 `local`），通过子开关 `memory.openviking.enabled` 让 OpenViking 接管 JiuwenClaw 的 session 生命周期（读、写、压、回），实现与 OpenClaw plugin 类似的深度集成。部署方式为 **Local Embedded**（JiuwenClaw 内部启动 OpenViking 子进程），并保留 `history.json` 双写作为 UI 兼容后备。

## 关键代码发现

- `openjiuwen` 的 `ReActAgentConfig` 支持 `context_processors: List[Tuple[str, BaseModel]]`，在 `ReActAgent._init_context()` 中会自动传给 `ContextEngine.create_context()`。
- `ContextEngine.create_context()` 会实例化 `SessionModelContext`，并在 `get_context_window()` 时依次调用每个 `ContextProcessor.on_get_context_window()`。**这是实现 `assemble()` 语义最干净、侵入最小的点**。
- `MemoryRail` 的构造在 `JiuWenClawDeepAdapter._build_memory_rail()`（`interface_deep.py:928`）中硬编码，但可以通过修改该方法来返回自定义 `OpenVikingMemoryRail`。
- `session_history.py` 没有后端抽象，但用户选择**双写**，因此无需替换写路径；只需让 OpenViking 成为 LLM 上下文的「单一真相源」。
- `agent_ws_server.py` 的 `get_conversation_history()` 仍读取 `history.json`，双写策略下短期内无需修改。

## 推荐方案：Processor + Rail + Local Process Manager

### 1. 新增文件

| 文件 | 职责 |
|------|------|
| `agentserver/memory/openviking/config.py` | `OpenVikingConfig` Pydantic 模型，解析 `memory.openviking.*` 配置 |
| `agentserver/memory/openviking/client.py` | 异步 HTTP Client：health_check、find、get_session_context、add_session_message、commit_session、read_uri |
| `agentserver/memory/openviking/process_manager.py` | Local Embedded 子进程管理：端口分配、启动 `openviking.server.bootstrap`、健康检查轮询、SIGTERM 优雅关闭 |
| `agentserver/memory/openviking/session_mapper.py` | `open_claw_session_to_ov_storage_id(session_id, session_key)` Python 实现；`sanitize_agent_id()` |
| `agentserver/memory/openviking/processor.py` | `OpenVikingContextProcessor`（继承 `ContextProcessor`），在 `on_get_context_window()` 中完成 `assemble()` 语义 |
| `agentserver/memory/openviking/rail.py` | `OpenVikingMemoryRail`（继承 `DeepAgentRail`），负责 auto-recall、afterTurn、显式工具注册 |
| `agentserver/memory/openviking/tools.py` | 显式工具实现：`memory_recall`、`memory_store`、`ov_archive_expand` |
| `agentserver/memory/openviking/__init__.py` | 统一导出与模块级注册（`ContextEngine.register_processor`） |

### 2. 修改文件

| 文件 | 修改点 |
|------|--------|
| `agentserver/memory/config.py` | 新增 `is_openviking_enabled()`；在 `get_memory_mode()` 不变的前提下解析 `memory.openviking` 子树 |
| `agentserver/deep_agent/interface_deep.py` | ① `_build_memory_rail()`：当 `is_openviking_enabled()` 为 true 时返回 `OpenVikingMemoryRail`，否则保持现有逻辑；<br>② `_update_rails_for_mode()`：plan 模式下注册 OpenViking rail；<br>③ `create_instance()`：在 `mode != "code"` 分支中，若启用 OpenViking local embedded，调用 `process_manager.start()` 并等待健康检查；将 `[("OpenVikingContextProcessor", OpenVikingProcessorConfig())]` 注入 `common_kwargs["context_processors"]`；<br>④ `destroy_instance()` / `shutdown()`：调用 `process_manager.stop()` |
| `agentserver/interface.py` | 在 session reset（`/new`）路径前调用 `openviking_client.commit_session(ov_id, wait=true)`，确保未归档消息不丢失 |

### 3. 核心数据流（一次用户请求）

```
1. 用户输入 → AgentWebSocketServer
   ├→ append_history_record(role="user") → history.json（UI 后备）
   └→ JiuWenClaw.process_message_stream()

2. 构建 inputs & adapter
   ├→ local 模式，但 is_openviking_enabled() == true
   ├→ JiuWenClawDeepAdapter.create_instance() 启动 OpenViking 子进程（若尚未启动）
   └→ ReActAgentConfig.context_processors 包含 OpenVikingContextProcessor

3. ReActAgent 运行前
   ├→ OpenVikingMemoryRail.before_invoke()
   │   └→ 启动异步 recall prefetch（find viking://user/memories + agent/memories）
   ├→ OpenVikingMemoryRail.before_model_call()
   │   └→ 等待 recall，将 <relevant-memories> 注入 system_prompt_builder
   └→ ReActAgent._init_context() → ContextEngine.create_context(processors=...)

4. LLM 调用前 assemble
   ├→ SessionModelContext.get_context_window() 执行 processor 链
   ├→ OpenVikingContextProcessor.on_get_context_window()
   │   ├→ client.get_session_context(ov_session_id)
   │   ├→ 将 latest_archive_overview → [Session History Summary]（UserMessage）
   │   ├→ 将 pre_archive_abstracts → [Archive Index]（UserMessage）
   │   └→ 将 ctx.messages（活跃消息）追加到末尾，替换原始 context_messages
   └→ 返回压缩后的 ContextWindow 给 ReActAgent

5. LLM 生成 → 流式 chunk 返回

6. Turn 结束 afterTurn
   ├→ append_history_record(role="assistant") → history.json（UI 后备）
   ├→ OpenVikingMemoryRail.after_invoke()
   │   ├→ 提取本轮新增消息 → client.add_session_message(ov_id, role, parts)
   │   └→ 若 pending_tokens >= threshold：client.commit_session(ov_id, wait=false)
   └→ 异步归档在 OpenViking 后台进行

7. 下次请求 → assemble 读取的已经是压缩后的摘要视图
```

### 4. 关键技术细节

#### 4.1 `OpenVikingContextProcessor`（assemble 语义）
- 使用 `@ContextEngine.register_processor(OpenVikingProcessorConfig)` 在模块导入时全局注册。
- `trigger_get_context_window()` 永远返回 `True`（当 OpenViking 启用时）。
- `on_get_context_window()` 内部：
  1. 通过 `context.session_id()` 解析出 `ov_session_id`。
  2. 调用 `client.get_session_context(ov_session_id, token_budget)`。
  3. 若存在 `latest_archive_overview`，构造 `UserMessage(content="[Session History Summary]\n" + overview)` 插入 `context_messages` 最前。
  4. 若存在 `pre_archive_abstracts`，构造 `UserMessage(content="[Archive Index]\n" + abstracts)` 插入其后。
  5. 将 `ctx.messages`（OpenViking 返回的活跃消息）转换为 `BaseMessage` 列表追加。
  6. 调用 `sanitize_tool_use_result_pairing()` 修复 tool 调用配对（从 OpenClaw plugin 移植逻辑）。
  7. 替换 `context_window.context_messages` 并返回。

#### 4.2 `OpenVikingMemoryRail`（recall + afterTurn）
- 继承 `DeepAgentRail`。
- `init(agent)`：向 agent 注册显式工具（`memory_recall`、`memory_store`、`ov_archive_expand`）。
- `before_invoke(ctx)`：提取最新用户文本作为 query，启动 `asyncio.create_task(recall_prefetch(...))`。
- `before_model_call(ctx)`：等待 prefetch task，将结果格式化为 `<relevant-memories>\n...\n</relevant-memories>`，通过 `ctx.system_prompt_builder.add_section(...)` 注入。
- `after_invoke(ctx)`：
  1. 从 `ctx.context.get_messages()` 获取当前全部消息，减去 `pre_prompt_message_count`（需要在 rail 中缓存或从 ctx 推断）得到新增消息。
  2. 清洗 `<relevant-memories>` 块，避免将 recall 内容误写入历史。
  3. 调用 `client.add_session_message()` 增量写入 OpenViking。
  4. 调用 `client.get_session(ov_id)` 获取 `pending_tokens`；若 `>= commit_token_threshold`，调用 `client.commit_session(ov_id, wait=false)`。

#### 4.3 Local Embedded 进程管理
- `process_manager.py` 维护模块级缓存（`Map[workspace_dir, ProcessEntry]`），防止多次 `create_instance()` 重复启动。
- 启动流程：
  1. 探测可用端口（默认从 `memory.openviking.port` 开始，冲突则顺延）。
  2. 构造环境变量：`OPENVIKING_START_HOST=127.0.0.1`、`OPENVIKING_START_PORT=<port>`、`OPENVIKING_CONFIG_FILE=<configPath>`。
  3. 使用 `asyncio.create_subprocess_exec` 启动 `python -m openviking.server.bootstrap`（或等效入口，需确认 OpenViking Python 包结构）。
  4. 轮询 `client.healthCheck()` 直到成功或超时（默认 30s）。
- 停止流程：`destroy_instance()` 时发送 `SIGTERM`，等待 5s 后 `kill()`。

#### 4.4 Session 映射与 Agent ID
- `session_mapper.py` 复刻 OpenClaw plugin 逻辑：
  - 若 `session_id` 是标准 UUID，直接复用。
  - 否则对 `session_key` 或 `session_id` 做 SHA-256，生成稳定的 `ov_session_id`。
  - 非法字符（`:`, `<`, `>` 等）替换为 `-`。
- Agent ID 解析优先级：
  1. Hook 中显式绑定的映射（若后续增加 session_start hook）。
  2. `session_key` 中 `agent:` 前缀提取。
  3. `memory.openviking.agent_id` 配置值（默认 `default`）。
  4. 若配置为 `default`，则使用 session-scoped agent id。

### 5. 配置示例

```yaml
memory:
  mode: local
  openviking:
    enabled: true
    # Connection
    base_url: "http://127.0.0.1:9045"   # 若 port 冲突会自动顺延
    api_key: ""
    agent_id: "default"

    # Local embedded
    port: 9045
    config_path: "~/.openviking/ov.conf"
    startup_timeout_ms: 30000

    # Session behavior
    commit_token_threshold: 4000

    # Recall behavior
    recall_token_budget: 2048
    recall_max_content_chars: 2000
    recall_prefer_abstract: true
    recall_score_threshold: 0.0
    recall_limit: 10

    # Capture
    auto_capture: true
    capture_max_length: 10000
```

### 6. 风险与缓解

| 风险 | 缓解措施 |
|------|---------|
| `ContextProcessor` 注册失败（旧版 openjiuwen 不兼容） | 在导入时使用 `try/except` 包裹 `@ContextEngine.register_processor`，失败时降级为仅使用 Rail 的 recall + afterTurn，assemble 收益延后。 |
| OpenViking 子进程启动失败 | `create_instance()` 捕获异常并回退到原生 `MemoryRail`；记录 ERROR 日志。 |
| `after_invoke` 中获取新增消息困难 | 在 `before_invoke` 中缓存当前 `context.message_count`；`after_invoke` 时计算 delta。 |
| Tool call / result 配对被破坏 | 在 `OpenVikingContextProcessor` 最后一步运行 `sanitize_tool_use_result_pairing()`，与 OpenClaw plugin 保持一致。 |
| 双写导致 history.json 与 OpenViking 内容不一致 | `history.json` 仅作为 UI 后备，LLM 上下文以 OpenViking 为准；在读取历史时不做校验。 |

### 7. 验证计划

1. **单元测试**
   - `session_mapper.py`：验证各种 `session_id` / `session_key` 的映射结果。
   - `client.py`：使用 `respx` / `httpx` mock OpenViking HTTP API。
   - `processor.py`：mock `get_session_context` 返回，验证 `on_get_context_window()` 输出的消息列表结构。

2. **集成测试**
   - 启动 JiuwenClaw（`jiuwenclaw-start`），配置 `memory.openviking.enabled: true`。
   - 进行一次多轮对话（>10 轮），触发 `commit_token_threshold`。
   - 检查 OpenViking 日志确认异步 commit 被触发。
   - 检查 `history.json` 仍正常写入。
   - 使用 `/compact` 或发送长对话，验证 `get_context_window()` 返回的消息条数显著少于原始历史条数。

3. **LOCOMO 风格 benchmark（可选）**
   - 构造一个 50 轮的长对话 session，观察启用 OpenViking 前后 LLM 输入 token 的变化。

## 实施顺序

1. **基础设施**：`config.py`、`client.py`、`session_mapper.py`、`process_manager.py`
2. **上下文接管**：`processor.py` + 修改 `interface_deep.py` 注入 `context_processors`
3. **记忆 Rail**：`rail.py`、`tools.py` + 修改 `interface_deep.py` 替换 `_build_memory_rail()`
4. **生命周期收尾**：`interface.py` 的 `before_reset` 同步 commit
5. **测试与验证**
