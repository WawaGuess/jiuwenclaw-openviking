# OfficeClaw-OpenViking 代码 Review 修复方案

> 针对 `docs/openviking/officeclaw_openviking_code_review.md` 中识别的 6 个代码级问题，给出具体修复方案。

---

## 问题 1：processor.py / rail.py 是死代码（从未执行）

### 现状
- `processor.py`（262 行）依赖 `ContextEngine.register_processor`，officeclaw 分支不使用 ContextEngine 管道
- `rail.py`（394 行）依赖 `DeepAgentRail`，officeclaw 分支使用 `openjiuwen.ReActAgent` 而非 `DeepAgent`
- 两者合计 **656 行死代码**，增加维护负担，对新开发者造成误导

### 修复方案

**步骤 1：在死代码文件顶部添加显式 LEGACY 注释**

`memory/openviking/processor.py` 第 1 行后插入：

```python
# LEGACY NOTICE:
# 本文件仅在 develop 分支（使用 DeepAgent + ContextEngine 运行时）中生效。
# officeclaw 分支通过 interface.py / react_agent.py 手动注入 OpenViking，
# 不经过 ContextProcessor 管道。保留本文件仅作分支合并兼容，无需维护。
```

`memory/openviking/rail.py` 第 1 行后插入：

```python
# LEGACY NOTICE:
# 本文件仅在 develop 分支（使用 DeepAgentRail 运行时）中生效。
# officeclaw 分支的 JiuClawReActAgent 直接继承 openjiuwen.ReActAgent，
# 没有 Rail 生命周期钩子（before_invoke / after_invoke）。保留本文件仅作分支合并兼容。
# 其中 _RELEVANT_MEMORIES_BLOCK 正则（L37）已被迁移到 interface.py（见问题 4 修复）。
```

**步骤 2：清理 `__init__.py` 导出**

从 `memory/openviking/__init__.py` 中移除对 `OpenVikingContextProcessor`、`OpenVikingMemoryRail` 的导出（如果存在）。

**步骤 3：可选——移动到 legacy 目录**

若后续确定不再需要，可将两文件移至 `memory/openviking/legacy/` 目录，并从代码覆盖率统计中排除。

### 验证
- 全局搜索 `OpenVikingContextProcessor` 和 `OpenVikingMemoryRail` 的引用，确认 officeclaw 分支无实际调用点
- 运行单元测试，确认移除导出后无 import 错误

---

## 问题 2：assemble 只追加不替换原始历史

### 现状
`react_agent.py:481`：

```python
ov_assembled = await self._assemble_openviking_context(session_id)
if ov_assembled:
    system_messages = [*ov_assembled, *system_messages]
```

OpenViking 返回的 overview + abstracts 仅作为额外的 `SystemMessage` 拼接到系统提示词前面。但 `context.get_context_window()` 仍然会从持久化存储（`history.json`）中读取**完整的对话历史**。长会话时，旧历史 + 摘要并存，input token 仍持续膨胀，OpenViking 的压缩收益被抵消。

### 修复方案

**目标**：当 OpenViking assemble 生效时，用 OpenViking 提供的压缩上下文**替代**旧历史，只保留当前轮次的用户消息和 ReAct 循环内产生的工具交互消息。

**实现步骤**：

**步骤 1：在 `JiuClawReActAgent` 中增加上下文截断方法**

`react_agent.py` 中 `_assemble_openviking_context 方法后新增：

```python
async def _compact_context_for_openviking(
    self,
    context: Any,  # ModelContext from openjiuwen
    ov_assembled: List[BaseMessage],
    user_input: str,
) -> None:
    """当 OpenViking assemble 生效时，截断旧历史，由摘要替代。

    保留当前轮次的 user message；同一轮内的后续 tool_call / tool_result
    由 ReAct 循环正常追加，不受影响。
    """
    if not ov_assembled:
        return

    # openjiuwen ModelContext 通常有 .messages 列表属性
    msgs = getattr(context, "messages", None)
    if msgs is None:
        # fallback：若无法直接操作 messages，则在 get_context_window 后过滤
        return

    # 只保留 SystemMessage 和包含当前 user_input 的 UserMessage
    preserved = []
    for m in msgs:
        if isinstance(m, SystemMessage):
            preserved.append(m)
        elif isinstance(m, UserMessage) and user_input in (m.content or ""):
            preserved.append(m)

    # 替换 context.messages（后续 ReAct 循环的 tool_call / tool_result 会继续追加）
    msgs[:] = preserved
    logger.info(
        "OpenViking assemble: context compacted from %d to %d messages",
        len(msgs) + len(preserved) - len(msgs),  # 原长度
        len(preserved),
    )
```

**步骤 2：在 `invoke()` 中调用截断**

`react_agent.py:483` 后插入：

```python
ov_assembled = await self._assemble_openviking_context(session_id)
if ov_assembled:
    system_messages = [*ov_assembled, *system_messages]
    await self._compact_context_for_openviking(context, ov_assembled, user_input)
```

**步骤 3：增加配置开关（可选但推荐）**

`config.py` 的 `OpenVikingConfig` 中新增：

```python
class OpenVikingConfig(BaseModel):
    # ... existing fields ...
    assemble_replace_history: bool = Field(
        default=True,
        description="是否用 OpenViking 摘要替换本地旧历史（仅 officeclaw 生效）",
    )
```

在 `invoke()` 中仅在 `assemble_replace_history=True` 时执行截断。

### 边界处理
- **context 无 `.messages` 属性**：fallback 不截断，保持现有行为（追加不替换），记录 warning
- **ReAct 多轮 tool 调用**：同一轮内 `context.add_messages(AssistantMessage/tool_msg)` 正常追加，不受截断影响
- **SessionSummarizer 同时启用**：`ContextCompactionManager` 和 OpenViking assemble 可能冲突。建议在 `assemble_replace_history=True` 时，临时禁用 `ContextCompactionManager` 的本地压缩，避免双重截断

### 验证
- 构造 50 轮以上的长会话，对比修复前后的 `context.usage` input_tokens，预期下降 30%~60%
- 检查 ReAct 多轮 tool 调用场景是否正常工作（tool_call → tool_result 配对不破坏）

---

## 问题 3：capture 丢失 tool call / tool result

### 现状
`interface.py:1283`：

```python
async def _capture_to_openviking(
    self, session_id: str, user_query: str, assistant_content: str
) -> None:
```

仅捕获 `user_query + assistant_content` 两个字符串。对于多轮 ReAct（LLM → tool → LLM → tool → LLM），中间所有 tool call / tool result 消息全部丢失，OpenViking 无法归档完整的工具交互过程。

### 修复方案

**目标**：将 ReAct 循环中产生的完整消息流（user、assistant、tool_call、tool_result）序列化后写入 OpenViking。

**实现步骤**：

**步骤 1：扩展 `JiuClawReActAgent.invoke()` 返回值**

`react_agent.py` 在 `invoke()` 返回前，将完整消息历史附加到返回值：

```python
# react_agent.py，在 finally 块之前或 return 语句处
# 收集本轮 invoke 产生的完整消息历史（从 context 中读取）
final_messages = []
try:
    ctx_msgs = getattr(context, "messages", None) or []
    # 过滤出本轮新增的消息（可通过消息时间戳或简单切片区分）
    final_messages = self._serialize_messages_for_capture(ctx_msgs)
except Exception as exc:
    logger.warning("Failed to serialize messages for OpenViking capture: %s", exc)

# 保存到实例属性，供 interface 层读取
self._last_capture_messages = final_messages
```

**步骤 2：新增消息序列化方法**

`react_agent.py` 中新增：

```python
@staticmethod
def _serialize_messages_for_capture(messages: List[Any]) -> List[Dict[str, str]]:
    """将 ReAct 消息列表序列化为 OpenViking 可存储的文本块."""
    serialized: List[Dict[str, str]] = []
    for m in messages:
        if isinstance(m, UserMessage):
            serialized.append({"role": "user", "content": m.content or ""})
        elif isinstance(m, AssistantMessage):
            content = m.content or ""
            if m.tool_calls:
                tool_desc = "\n".join(
                    f"[tool_call] {tc.name}({json.dumps(tc.args or {})})"
                    for tc in m.tool_calls
                )
                content = f"{content}\n{tool_desc}" if content else tool_desc
            serialized.append({"role": "assistant", "content": content})
        elif isinstance(m, ToolMessage):
            serialized.append({"role": "tool", "content": m.content or "", "tool_call_id": getattr(m, "tool_call_id", "")})
        elif isinstance(m, SystemMessage):
            # 避免将 OpenViking 注入的 system message 回写
            continue
    return serialized
```

**步骤 3：修改 `_capture_to_openviking` 签名和实现**

`interface.py`：

```python
async def _capture_to_openviking(
    self,
    session_id: str,
    user_query: str,
    assistant_content: str,
    full_messages: Optional[List[Dict[str, str]]] = None,
) -> None:
    """将本轮对话增量写入 OpenViking，并视情况触发异步 commit."""
    if not self._openviking_client or not self._openviking_config:
        return
    if not self._openviking_config.auto_capture:
        return

    try:
        ov_session_id = open_claw_session_to_ov_storage_id(session_id)
        agent_id = resolve_agent_id(session_id, None, self._openviking_client.default_agent_id)

        # 优先使用完整消息流；fallback 到 user_query + assistant_content
        if full_messages:
            for msg in full_messages:
                role = msg.get("role", "user")
                content = msg.get("content", "")
                if not content:
                    continue
                await self._openviking_client.add_session_message(
                    ov_session_id,
                    role,
                    [{"type": "text", "text": content[:self._openviking_config.capture_max_length]}],
                    agent_id=agent_id,
                )
        else:
            # fallback：仅捕获 user + assistant（兼容旧行为）
            await self._openviking_client.add_session_message(
                ov_session_id, "user",
                [{"type": "text", "text": user_query[:self._openviking_config.capture_max_length]}],
                agent_id=agent_id,
            )
            await self._openviking_client.add_session_message(
                ov_session_id, "assistant",
                [{"type": "text", "text": assistant_content[:self._openviking_config.capture_max_length]}],
                agent_id=agent_id,
            )

        # 检查 pending_tokens 并触发异步 commit（逻辑不变）
        session_info = await self._openviking_client.get_session(ov_session_id, agent_id=agent_id)
        pending_tokens = session_info.get("pending_tokens", 0)
        if pending_tokens >= self._openviking_config.commit_token_threshold:
            asyncio.create_task(
                self._openviking_client.commit_session(ov_session_id, agent_id=agent_id),
                name="ov_commit",
            )
            logger.info(
                "OpenViking async commit triggered for %s (pending_tokens=%s)",
                ov_session_id, pending_tokens,
            )
    except Exception as exc:
        logger.warning("OpenViking afterTurn capture failed: %s", exc)
```

**步骤 4：修改 `process_message` 和 `process_message_stream` 的调用点**

`interface.py:1723`（process_message）：

```python
# OpenViking afterTurn capture
full_msgs = getattr(self._instance, "_last_capture_messages", None)
await self._capture_to_openviking(session_id, query, assistant_content, full_msgs)
# 清理，避免污染下一轮
if self._instance is not None:
    self._instance._last_capture_messages = None
```

`interface.py:1946`（process_message_stream）：

```python
assistant_message = final_answer_content or "".join(final_answer_chunks)
full_msgs = getattr(self._instance, "_last_capture_messages", None)
await self._capture_to_openviking(session_id, query, assistant_message, full_msgs)
if self._instance is not None:
    self._instance._last_capture_messages = None
```

### 边界处理
- **SystemMessage 过滤**：避免将 OpenViking 注入的 `<relevant-memories>` 或 `[Session History Summary]` 回写（已在序列化中 skip SystemMessage）
- **空 tool_calls**：`AssistantMessage` 无 tool_calls 时只写入 content
- **异常回退**：若 `full_messages` 获取失败，自动 fallback 到旧的 user+assistant 捕获，保证不中断

### 验证
- 构造一个需要多轮 tool call 的会话（如需要查询多个文件的问答）
- 检查 OpenViking session 中的消息列表，确认包含 `[tool_call]` 和 `[tool_result]` 文本块
- 对比修复前后的 `get_session_context` 摘要质量，预期 tool 交互上下文更完整

---

## 问题 4：缺少 `<relevant-memories>` 注入块清洗

### 现状
develop 分支 `rail.py:37` 使用正则清洗模型响应中意外 echo 的 `<relevant-memories>` 块：

```python
_RELEVANT_MEMORIES_BLOCK = re.compile(
    r"<relevant-memories>.*?</relevant-memories>", re.DOTALL | re.IGNORECASE
)
```

officeclaw 未实现此清洗。模型可能在生成内容时把注入的记忆块原样输出，这些内容又被 `_capture_to_openviking` 回写进 OpenViking，形成**循环污染**。

### 修复方案

**步骤 1：在 `interface.py` 中新增清洗方法**

```python
import re

_RELEVANT_MEMORIES_BLOCK = re.compile(
    r"<relevant-memories>.*?</relevant-memories>", re.DOTALL | re.IGNORECASE
)

def _sanitize_echoed_memory_blocks(text: str) -> str:
    """清洗模型响应中意外 echo 的 <relevant-memories> 块."""
    if not text:
        return text
    cleaned = _RELEVANT_MEMORIES_BLOCK.sub("", text)
    # 同时清理可能残留的多余空行
    return cleaned.strip()
```

**步骤 2：在 capture 前清洗 assistant content**

`_capture_to_openviking` 中，写入 assistant message 前：

```python
assistant_content = _sanitize_echoed_memory_blocks(assistant_content)
```

若使用完整消息流（问题 3 修复），则对每条 assistant role 的消息做清洗。

**步骤 3：在返回前端前清洗（process_message / process_message_stream）**

`process_message` 的 `content` 和 `process_message_stream` 的 `final_answer_content` 在写入 history / 返回前端前也做清洗：

```python
assistant_content = _sanitize_echoed_memory_blocks(assistant_content)
```

### 验证
- 构造测试用例：assistant content 中包含 `<relevant-memories>...fake...</relevant-memories>`，确认清洗后为空
- 观察 OpenViking session 归档内容，确认无 `<relevant-memories>` 标签残留

---

## 问题 5：`_assemble_openviking_context` 重复调用

### 现状
`react_agent.py:481`：每次 `invoke()` 都调用 `_assemble_openviking_context()`，进而调用 `client.get_session_context()`。虽然当前代码已将该调用放在 for 循环之外，但：
- 同一 session 的并发请求可能触发多次 RPC
- 如果 `invoke()` 被频繁调用（如前端重试、心跳消息），会无意义地重复查询

### 修复方案

**简单缓存：按 session_id 缓存 5 秒**

`react_agent.py` 中修改 `_assemble_openviking_context`：

```python
import time
from typing import Tuple

# 在 __init__ 中初始化
self._ov_assemble_cache: Dict[str, Tuple[List[BaseMessage], float]] = {}
self._ov_assemble_cache_ttl: float = 5.0  # 5 秒缓存

async def _assemble_openviking_context(self, session_id: str) -> List[BaseMessage]:
    client = get_global_client()
    if not client:
        return []

    # 缓存命中检查
    cached = self._ov_assemble_cache.get(session_id)
    if cached:
        msgs, ts = cached
        if time.time() - ts < self._ov_assemble_cache_ttl:
            logger.debug("OpenViking assemble cache hit for %s", session_id)
            return msgs

    ov_session_id = open_claw_session_to_ov_storage_id(session_id)
    agent_id = resolve_agent_id(session_id, None, client.default_agent_id)

    try:
        ctx = await client.get_session_context(
            ov_session_id, token_budget=128_000, agent_id=agent_id,
        )
    except Exception as exc:
        logger.warning("OpenViking get_session_context failed for %s: %s", ov_session_id, exc)
        return []

    assembled: List[BaseMessage] = []
    overview = ctx.get("latest_archive_overview") or ""
    if overview:
        assembled.append(SystemMessage(content=f"[Session History Summary]\n{overview}"))

    pre_abstracts = ctx.get("pre_archive_abstracts") or []
    if pre_abstracts:
        lines = [f"archive_{i:03d}: {abstract}" for i, abstract in enumerate(pre_abstracts, start=1)]
        assembled.append(SystemMessage(content="[Archive Index]\n" + "\n".join(lines)))

    # 写入缓存
    self._ov_assemble_cache[session_id] = (assembled, time.time())
    return assembled
```

**清理缓存**：在 `before_reset()` 或 session 结束时清理对应 session 的缓存：

```python
self._ov_assemble_cache.pop(session_id, None)
```

### 验证
- 同一 session 1 秒内连续发送两条消息，观察日志中 `get_session_context` 调用次数，预期第二次为 cache hit
- 并发测试：10 个线程同时向同一 session 发消息，确认缓存竞争安全（Python asyncio 单线程事件循环天然安全）

---

## 问题 6：Session ID 哈希后不可读

### 现状
`session_mapper.py:38`：

```python
hashed = hashlib.sha256(sid.encode("utf-8")).hexdigest()  # 64 位十六进制
```

非 UUID 的 session_id 被哈希为 64 位十六进制字符串，在 OpenViking 侧调试时完全不可读，无法反向定位到原始 session。

### 修复方案

**目标**：保持 ID 唯一性（避免碰撞）的同时提升可读性；支持从 OpenViking 侧反向查回原始 session。

**实现步骤**：

**步骤 1：缩短哈希 + 嵌入原始前缀**

```python
def open_claw_session_to_ov_storage_id(
    session_id: str | None,
    session_key: str | None = None,
) -> str:
    sid = (session_id or "").strip()
    key = (session_key or "").strip()

    if sid and _OPENVIKING_OV_SESSION_UUID.match(sid):
        return sid.lower()

    raw = key or sid or "default"
    # 使用 SHA-256 的前 12 位（碰撞概率极低：48bit ≈ 2.8e14）
    short_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    # 提取原始 ID 的前 20 个安全字符作为可读前缀
    safe_prefix = _sanitize_path(raw)[:20]

    return f"{safe_prefix}--{short_hash}"
```

示例：
- 原始 session_id：`session_abc_123_very_long_name`
- 映射后：`session_abc_123_very_lo--a3f7b2e9d1c8`

**步骤 2：建立持久化映射表（可选但推荐）**

在 `process_manager.py` 或 `session_mapper.py` 中增加：

```python
import json
import os

_SESSION_MAP_FILE = "session_map.json"

def _get_session_map_path(workspace_dir: str) -> str:
    path = os.path.join(workspace_dir, ".openviking")
    os.makedirs(path, exist_ok=True)
    return os.path.join(path, _SESSION_MAP_FILE)

def persist_session_mapping(workspace_dir: str, original: str, ov_id: str) -> None:
    path = _get_session_map_path(workspace_dir)
    mapping = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            mapping = json.load(f)
    mapping[ov_id] = original
    with open(path, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False, indent=2)

def resolve_original_session_id(workspace_dir: str, ov_id: str) -> str | None:
    path = _get_session_map_path(workspace_dir)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        mapping = json.load(f)
    return mapping.get(ov_id)
```

在 `interface.py` 的 `create_instance()` 或首次调用 `_inject_openviking_memory` 时记录映射：

```python
from jiuwenclaw.agentserver.memory.openviking.session_mapper import (
    open_claw_session_to_ov_storage_id,
    persist_session_mapping,
)

ov_session_id = open_claw_session_to_ov_storage_id(session_id)
persist_session_mapping(self._workspace_dir, session_id, ov_session_id)
```

### 边界处理
- **原始 ID 超长**：前缀截取 20 字符，保证总长度可控（~35 字符）
- **原始 ID 含非法字符**：通过 `_sanitize_path` 过滤
- **UUID session**：保持不变，不受本修改影响
- **向后兼容**：已有 session 的 64 位哈希 ID 不会因代码更新而改变（只在新生成时生效）

### 验证
- 单元测试：非 UUID session_id 映射后包含 `--` 和前缀；UUID session_id 映射后不变
- 文件验证：检查 `.openviking/session_map.json` 是否正确记录映射关系
- 反向查询：给定 ov_id，调用 `resolve_original_session_id` 返回原始 session_id

---

## 修复优先级建议

| 优先级 | 问题 | 原因 |
|--------|------|------|
| P0 | 问题 4（注入块清洗） | 防止循环污染，数据安全风险 |
| P0 | 问题 3（capture 完整消息流） | 影响记忆质量，长程 reasoning 场景必需 |
| P1 | 问题 2（assemble 替换历史） | 影响长会话 token 优化效果 |
| P1 | 问题 1（死代码标注） | 降低维护成本，防止误用 |
| P2 | 问题 6（Session ID 可读性） | 提升调试效率 |
| P2 | 问题 5（assemble 缓存） | 性能优化，当前影响较小 |

---

## 实施顺序建议

1. **先实施 P0（问题 3 + 4）**：两者都在 `interface.py` 中修改，可同时完成，互不依赖
2. **再实施 P1（问题 2）**：需要理解 `openjiuwen.ModelContext` 的消息存储机制，建议先确认 `context.messages` 属性存在性
3. **随后 P1（问题 1）**：纯文档/注释改动，风险最低
4. **最后 P2（问题 5 + 6）**：优化项，可独立实施

---

*文档生成时间：2026-04-20*
