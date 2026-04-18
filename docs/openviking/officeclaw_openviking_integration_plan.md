# OfficeClaw 分支对接 OpenViking 完整方案

## 一、当前现状分析

### 1.1 OfficeClaw 分支架构

```
Gateway ──WebSocket──→ AgentWebSocketServer
                              │
                              ▼
                       JiuWenClaw (interface.py)
                              │
                              ▼
                       JiuClawReActAgent (react_agent.py)
                              │
                              ▼
                       openjiuwen.ReActAgent
```

**关键特征**：
- **无 Adapter 模式**：`interface.py` 直接操作 `JiuClawReActAgent`
- **无 Rail/Processor 体系**：没有 `DeepAgentRail`、`ContextProcessor`、`ContextEngine` 的显式使用
- **Memory 为被动式**：通过显式 tools（`memory_search`/`write_memory`）供 agent 调用
- **上下文压缩**：`ContextCompactionManager` 在 `interface.py` 层手动管理

### 1.2 已有 OpenViking 代码

OfficeClaw 分支的 `agentserver/memory/openviking/` 目录下已有完整文件：

| 文件 | 状态 | 说明 |
|------|------|------|
| `config.py` | ✅ 可用 | `OpenVikingConfig` Pydantic 模型 |
| `client.py` | ✅ 可用 | `OpenVikingClient` HTTP 客户端 |
| `process_manager.py` | ✅ 可用 | 本地子进程生命周期管理 |
| `session_mapper.py` | ✅ 可用 | session ID ↔ OpenViking ID 映射 |
| `processor.py` | ⚠️ 需适配 | 依赖 `ContextProcessor`，officeclaw 无此体系 |
| `rail.py` | ⚠️ 需适配 | 依赖 `DeepAgentRail`，officeclaw 无此体系 |
| `tools.py` | ✅ 可用 | 显式工具（`memory_recall`/`memory_store`） |

> **结论**：基础设施可直接复用，但 `processor.py` 和 `rail.py` 的自动挂载机制无法直接使用，需要改为**手动插桩**方案。

---

## 二、方案总览

采用 **"手动插桩 + Tool 劫持"** 方案，在不引入 Rail/Processor 体系的前提下实现等效功能：

```
┌─────────────────────────────────────────────────────────────┐
│                     JiuWenClaw (interface.py)                │
│  ┌───────────────────────────────────────────────────────┐  │
│  │  生命周期管理                                          │  │
│  │  • create_instance() → start_openviking_process()     │  │
│  │  • shutdown() → stop_openviking_process()             │  │
│  └───────────────────────────────────────────────────────┘  │
│                           │                                  │
│  ┌────────────────────────▼──────────────────────────────┐  │
│  │  process_message / process_message_stream              │  │
│  │  ┌─────────────┐    ┌─────────────┐    ┌───────────┐ │  │
│  │  │ Before Chat │───→│   Agent     │───→│ After Chat│ │  │
│  │  │             │    │  (invoke)   │    │           │ │  │
│  │  │ • recall    │    │             │    │ • capture │ │  │
│  │  │ • inject    │    │             │    │ • commit  │ │  │
│  │  └─────────────┘    └─────────────┘    └───────────┘ │  │
│  └───────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────┐
│              JiuClawReActAgent (react_agent.py)              │
│  ┌───────────────────────────────────────────────────────┐  │
│  │  invoke() / stream() 覆盖                              │  │
│  │  • 从 OpenViking 获取 session context                  │  │
│  │  • 将 archive_overview + abstracts 注入 messages       │  │
│  │  • 调用 super().invoke()/stream()                      │  │
│  └───────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────┘
```

---

## 三、详细改动清单

### 3.1 保留文件（直接复用）

以下文件从 develop 分支原样复制到 officeclaw，**无需修改**：

```
agentserver/memory/openviking/
├── config.py          # OpenVikingConfig
├── client.py          # OpenVikingClient + get_global_client/set_global_client
├── process_manager.py # start_openviking_process / stop_openviking_process
├── session_mapper.py  # open_claw_session_to_ov_storage_id / resolve_agent_id
└── tools.py           # memory_recall / memory_store / ov_archive_expand
```

### 3.2 废弃文件（不迁移到 officeclaw）

以下文件依赖 develop 分支特有的 Rail/Processor 体系，在 officeclaw 中**不使用**：

- `processor.py` — 其 `assemble()` 语义改在 `react_agent.py` 中手动实现
- `rail.py` — 其 `auto-recall` + `afterTurn capture` 改在 `interface.py` 中手动实现

### 3.3 修改文件

#### ① `agentserver/memory/config.py`（已有，需确认）

OfficeClaw 分支已有 `is_openviking_enabled()` 和 `get_openviking_config()`：

```python
def is_openviking_enabled(config: Optional[Dict[str, Any]] = None) -> bool:
    memory_cfg = (config or _load_config()).get("memory", {})
    ov_cfg = memory_cfg.get("openviking", {})
    return bool(ov_cfg.get("enabled", False))

def get_openviking_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    memory_cfg = (config or _load_config()).get("memory", {})
    ov_cfg = memory_cfg.get("openviking", {})
    return dict(ov_cfg) if ov_cfg else {}
```

> 若 officeclaw 版本缺失，补充上述两个函数。

#### ② `agentserver/interface.py`

**改动 1：引入依赖**

```python
from jiuwenclaw.agentserver.memory.openviking.config import OpenVikingConfig
from jiuwenclaw.agentserver.memory.openviking.client import OpenVikingClient, set_global_client
from jiuwenclaw.agentserver.memory.openviking.process_manager import (
    start_openviking_process,
    stop_openviking_process,
)
from jiuwenclaw.agentserver.memory.openviking.session_mapper import (
    open_claw_session_to_ov_storage_id,
    resolve_agent_id,
)
from jiuwenclaw.agentserver.memory.config import is_openviking_enabled, get_openviking_config
```

**改动 2：`JiuWenClaw.__init__` 增加 OpenViking 状态**

```python
class JiuWenClaw:
    def __init__(self, gateway_push: GatewayPushTransport | None = None) -> None:
        # ... existing fields ...
        self._openviking_client: OpenVikingClient | None = None
        self._openviking_config: OpenVikingConfig | None = None
```

**改动 3：`create_instance` 启动 OpenViking 子进程**

在 `create_instance()` 方法末尾（agent 初始化完成后）添加：

```python
async def create_instance(self, config: dict[str, Any] | None = None) -> None:
    # ... existing logic ...
    
    # OpenViking local embedded startup
    if is_openviking_enabled(config):
        try:
            ov_cfg_dict = get_openviking_config(config)
            self._openviking_config = OpenVikingConfig(**ov_cfg_dict)
            self._openviking_client = await start_openviking_process(
                workspace_dir=self._workspace_dir,
                config=self._openviking_config,
            )
            set_global_client(self._openviking_client)
            logger.info("[JiuWenClaw] OpenViking local server ready")
        except Exception as exc:
            logger.error("[JiuWenClaw] OpenViking startup failed: %s", exc)
            # 降级：禁用 OpenViking，继续使用原生 memory
            self._openviking_client = None
            self._openviking_config = None
```

**改动 4：`process_message` 和 `process_message_stream` 注入 recall**

在 `_build_inputs()` 之后、调用 agent 之前，增加 recall 逻辑：

```python
async def _inject_openviking_memory(self, session_id: str, query: str) -> str:
    """异步 recall OpenViking 记忆并返回格式化字符串."""
    if not self._openviking_client or not self._openviking_config:
        return ""
    
    try:
        ov_session_id = open_claw_session_to_ov_storage_id(session_id)
        agent_id = resolve_agent_id(session_id, None, self._openviking_client.default_agent_id)
        
        all_memories = []
        for target_uri in self._openviking_config.recall_target_uris:
            result = await self._openviking_client.find(
                query, target_uri=target_uri,
                limit=self._openviking_config.recall_limit * 2,
                score_threshold=self._openviking_config.recall_score_threshold,
                agent_id=agent_id,
            )
            all_memories.extend(result.get("memories", []))
        
        # 去重、排序、截取（与 rail.py 中 _do_recall 相同逻辑）
        # ...
        
        return formatted_memories
    except Exception as exc:
        logger.warning("OpenViking recall failed: %s", exc)
        return ""
```

在 `process_message` 和 `process_message_stream` 的 `_build_inputs` 之后：

```python
# 启动异步 recall
ov_memory_block = ""
if is_openviking_enabled() and self._openviking_client:
    ov_memory_block = await self._inject_openviking_memory(session_id, raw_query)

if ov_memory_block:
    # 将 recall 结果注入 system prompt
    # 方式 A：追加到 inputs["query"] 前（简单）
    # 方式 B：通过 Agent 的 system_prompt_builder（如果可用）
    inputs["memory_block"] = ov_memory_block
```

**改动 5：afterTurn 捕获**

在 `process_message` 和 `process_message_stream` 的 agent 返回后、写入 `history.json` 后：

```python
# OpenViking afterTurn capture
if self._openviking_client and self._openviking_config:
    try:
        ov_session_id = open_claw_session_to_ov_storage_id(session_id)
        agent_id = resolve_agent_id(session_id, None, self._openviking_client.default_agent_id)
        
        # 将 user + assistant 消息写入 OpenViking session
        await self._openviking_client.add_session_message(
            ov_session_id, "user", [{"type": "text", "text": query}], agent_id=agent_id
        )
        await self._openviking_client.add_session_message(
            ov_session_id, "assistant", [{"type": "text", "text": content}], agent_id=agent_id
        )
        
        # 检查 pending_tokens，超阈值触发异步 commit
        session_info = await self._openviking_client.get_session(ov_session_id, agent_id=agent_id)
        pending_tokens = session_info.get("pending_tokens", 0)
        if pending_tokens >= self._openviking_config.commit_token_threshold:
            asyncio.create_task(
                self._openviking_client.commit_session(ov_session_id, agent_id=agent_id),
                name="ov_commit",
            )
    except Exception as exc:
        logger.warning("OpenViking afterTurn capture failed: %s", exc)
```

**改动 6：session reset 前同步 commit**

```python
async def before_reset(self, session_id: str) -> None:
    """在 /new_session 或 session reset 前调用，确保未归档消息不丢失."""
    if self._openviking_client:
        try:
            ov_session_id = open_claw_session_to_ov_storage_id(session_id)
            agent_id = resolve_agent_id(session_id, None, self._openviking_client.default_agent_id)
            await self._openviking_client.commit_session(ov_session_id, agent_id=agent_id)
            logger.info("[JiuWenClaw] OpenViking pre-reset commit: %s", ov_session_id)
        except Exception as exc:
            logger.warning("OpenViking pre-reset commit failed: %s", exc)
```

**改动 7：shutdown 时停止 OpenViking**

```python
async def shutdown(self) -> None:
    # ... existing logic ...
    if self._openviking_client:
        await stop_openviking_process(self._workspace_dir)
        self._openviking_client = None
```

#### ③ `agentserver/react_agent.py`

**目标**：在 `invoke()` / `stream()` 调用前，从 OpenViking 获取压缩后的上下文并注入 messages，实现 `assemble()` 语义。

```python
from jiuwenclaw.agentserver.memory.openviking.client import get_global_client
from jiuwenclaw.agentserver.memory.openviking.session_mapper import (
    open_claw_session_to_ov_storage_id,
    resolve_agent_id,
)

class JiuClawReActAgent(ReActAgent):
    # ... existing ...

    async def _assemble_openviking_context(
        self, session_id: str, messages: List[BaseMessage]
    ) -> List[BaseMessage]:
        """从 OpenViking 获取压缩上下文，替换原始 messages."""
        client = get_global_client()
        if not client:
            return messages

        ov_session_id = open_claw_session_to_ov_storage_id(session_id)
        agent_id = resolve_agent_id(session_id, None, client.default_agent_id)

        try:
            ctx = await client.get_session_context(ov_session_id, token_budget=128_000, agent_id=agent_id)
        except Exception as exc:
            logger.warning("OpenViking assemble failed: %s", exc)
            return messages

        new_messages: List[BaseMessage] = []

        overview = ctx.get("latest_archive_overview") or ""
        if overview:
            new_messages.append(UserMessage(content=f"[Session History Summary]\n{overview}"))

        pre_abstracts = ctx.get("pre_archive_abstracts") or []
        if pre_abstracts:
            lines = [f"archive_{i:03d}: {a}" for i, a in enumerate(pre_abstracts, 1)]
            new_messages.append(UserMessage(content="[Archive Index]\n" + "\n".join(lines)))

        ov_messages = ctx.get("messages") or []
        if ov_messages:
            new_messages.extend(self._convert_ov_messages(ov_messages))

        return self._sanitize_tool_pairing(new_messages) if new_messages else messages

    async def invoke(self, session_id: str, messages: List[BaseMessage], **kwargs) -> Any:
        # 在调用父类前注入 OpenViking 压缩上下文
        assembled = await self._assemble_openviking_context(session_id, messages)
        return await super().invoke(session_id, assembled, **kwargs)

    async def stream(self, session_id: str, messages: List[BaseMessage], **kwargs) -> AsyncIterator[Any]:
        assembled = await self._assemble_openviking_context(session_id, messages)
        async for chunk in super().stream(session_id, assembled, **kwargs):
            yield chunk
```

> **注意**：`invoke()` 和 `stream()` 的签名需与 openjiuwen 的 `ReActAgent` 实际签名对齐。若 `ReActAgent` 不直接暴露 `invoke(session_id, messages)`，则需在 `JiuClawReActAgent` 覆盖调用链的合适位置插入 assemble 逻辑。

#### ④ `agentserver/tools/memory_tools.py`（可选劫持）

若希望 agent 显式调用 `memory_search`/`write_memory` 时走 OpenViking：

```python
from jiuwenclaw.agentserver.memory.openviking.client import get_global_client
from jiuwenclaw.agentserver.memory.config import is_openviking_enabled

async def memory_search(query: str, ...) -> Dict[str, Any]:
    if is_openviking_enabled():
        client = get_global_client()
        if client:
            result = await client.find(query, target_uri="viking://user/memories")
            return {"results": result.get("memories", [])}
    # fallback 到原有 MemoryIndexManager
    # ...
```

> **建议**：第一阶段不劫持 tools，让 OpenViking 的 auto-recall 和 assemble 承担主要记忆功能；第二阶段再考虑统一 tool 行为。

---

## 四、数据流图

### 4.1 一次完整请求（OpenViking 启用时）

```
1. 用户输入 → AgentWebSocketServer
   ├→ append_history_record(role="user") → history.json（UI 后备）
   └→ JiuWenClaw.process_message_stream()

2. JiuWenClaw 层
   ├→ _build_inputs() → 构建 query / conversation_id / memory_block
   ├→ _inject_openviking_memory(session_id, query)
   │   └→ OpenVikingClient.find(viking://user/memories + agent/memories)
   │   └→ 格式化 <relevant-memories> 块
   ├→ 将 recall 结果注入 inputs["memory_block"]
   └→ 调用 JiuClawReActAgent.stream(session_id, messages)

3. JiuClawReActAgent 层
   ├→ _assemble_openviking_context(session_id, messages)
   │   ├→ client.get_session_context(ov_session_id)
   │   ├→ [Session History Summary] ← latest_archive_overview
   │   ├→ [Archive Index] ← pre_archive_abstracts
   │   └→ 活跃消息 ← ctx.messages
   ├→ 替换原始 messages 为压缩后的上下文
   └→ super().stream() → LLM 调用

4. LLM 生成 → 流式 chunk 返回

5. JiuWenClaw 层（流结束后）
   ├→ append_history_record(role="assistant") → history.json（UI 后备）
   ├→ OpenViking afterTurn capture
   │   ├→ add_session_message(user) + add_session_message(assistant)
   │   └→ get_session(pending_tokens) ≥ threshold ? commit_session()
   └→ 异步归档在 OpenViking 后台进行

6. 下次请求 → assemble 读取的已经是压缩后的摘要视图
```

---

## 五、与 develop 分支方案的对比

| 能力 | develop 方案（Rail + Processor） | officeclaw 方案（手动插桩） |
|------|--------------------------------|---------------------------|
| **启动子进程** | `process_manager.start()` 在 `create_instance()` 中 | 相同，在 `interface.py` 中调用 |
| **assemble** | `OpenVikingContextProcessor.on_get_context_window()` | `JiuClawReActAgent._assemble_openviking_context()` |
| **auto-recall** | `OpenVikingMemoryRail.before_invoke()` + `before_model_call()` | `JiuWenClaw._inject_openviking_memory()` |
| **afterTurn** | `OpenVikingMemoryRail.after_invoke()` | `JiuWenClaw` 流结束后的显式调用 |
| **显式 tools** | `OpenVikingMemoryRail._register_tools()` | 直接使用 `openviking/tools.py` 中的 decorator tools |
| **session reset** | `interface.py` 中 `before_reset()` | 相同 |

---

## 六、实施顺序

1. **基础设施**：确认 `memory/openviking/config.py`, `client.py`, `process_manager.py`, `session_mapper.py`, `tools.py` 已在 officeclaw 中且可用
2. **生命周期**：修改 `interface.py` → `__init__`, `create_instance()`, `before_reset()`, `shutdown()`
3. **Recall 注入**：修改 `interface.py` → `_inject_openviking_memory()`, `process_message()`, `process_message_stream()`
4. **AfterTurn 捕获**：修改 `interface.py` → 流结束后的 add_message + commit
5. **Assemble 语义**：修改 `react_agent.py` → `_assemble_openviking_context()`, 覆盖 `invoke()`/`stream()`
6. **测试验证**：
   - 启动 `jiuwenclaw-start`，确认 OpenViking 子进程启动
   - 多轮对话，观察 token 消耗是否下降
   - `/new_session` 后确认 commit 触发
