# officeclaw-openviking 分支 Token 统计问题分析与修复方案

## 一、结论：当前能否正确统计 input/output token？

**不能完整正确统计。**

核心功能（单轮无 tool call 时）能工作，但存在三个关键缺陷：

| 场景 | 是否正确 | 问题 |
|------|---------|------|
| 单轮对话（无 tool call） | ✅ 基本正确 | 能正确读取 model 返回的 usage_metadata |
| 多轮 ReAct（有 tool call） | ❌ **错误** | 只统计最后一轮 LLM 调用，前面轮次的 token 被覆盖 |
| 完整请求累计 | ❌ **缺失** | 没有任何累计机制，无法得到一次请求的 total input/output |
| ReAct 迭代诊断 | ❌ **缺失** | 无法区分每轮迭代的 token 消耗 |

---

## 二、根因分析

### 2.1 ReAct 循环结构

```python
# react_agent.py:491
for iteration in range(self._config.max_iterations):
    # ...
    ai_message = await self._call_llm(messages, ...)
    if session is not None:
        await self._emit_context_usage(session, ai_message)  # ← 每轮都发
    # ...
    if ai_message.tool_calls:
        # 执行 tool → 继续下一轮循环
        continue
    else:
        return {"output": ai_message.content, ...}
```

**问题**：每次循环都调用 `_emit_context_usage()`，发送 `context.usage` event。
如果 ReAct 循环跑了 3 轮（LLM → tool → LLM → tool → LLM），前端会收到 3 次 `context.usage`，
**但只有最后一次会保留在 UI 上**（因为没有累计，每次都覆盖）。

### 2.2 `_emit_context_usage` 代码

```python
async def _emit_context_usage(self, session, ai_message):
    usage = getattr(ai_message, "usage_metadata", None)
    input_tokens = _read_nonneg_usage_int(usage, "input_tokens", "prompt_tokens")
    output_tokens = _read_nonneg_usage_int(usage, "output_tokens", "completion_tokens")
    # ... 直接发送，没有累计
    await session.write_stream(OutputSchema(type="context.usage", ...))
```

**问题**：只读取当前 `ai_message` 的 usage，不做任何累计。

### 2.3 interface.py 的处理

```python
if chunk_type == "context.usage":
    return {
        "event_type": "context.usage",
        "input_tokens": payload.get("input_tokens"),
        "limit_tokens": payload.get("limit_tokens"),
        "usage_percent": payload.get("usage_percent"),
    }
```

**问题**：只是简单转发，没有聚合多轮数据。

---

## 三、修复方案

### 方案 A：累计统计（推荐）

在 `JiuClawReActAgent` 中增加 `_usage_accumulator`，在 ReAct 循环中累计每轮的 input/output，在循环结束时发送总计。

**改动点**：
1. `react_agent.py`：`invoke()` 中初始化累计器，`_emit_context_usage()` 改为累计而非直接发送，循环结束时发送总计
2. 新增 `_emit_react_iteration_usage()` 用于发送每轮明细（可选，用于诊断）

**优点**：
- 一次请求只发一个 `context.usage`，包含真实累计值
- 不影响现有 event 格式
- 实现简单，改动范围小

**缺点**：
- 丢失了每轮迭代的明细（可通过新增 event 类型补充）

### 方案 B：累计 + 明细（更完整）

在方案 A 基础上，新增 `context.usage.iteration` event 类型，每轮发送明细，最后再发总计。

**优点**：
- 既有总计又有明细，便于诊断
- 前端可展示 ReAct 迭代消耗的 token 分布

**缺点**：
- 改动稍大
- 需要前端配合展示

---

## 四、具体实现代码（方案 A）

### 4.1 react_agent.py 修改

```python
# 在 JiuClawReActAgent.__init__ 中增加
self._usage_accumulator: dict[str, int] | None = None

# 修改 invoke() 方法
async def invoke(self, inputs, session=None, *, _pause_event=None):
    # ... 原有代码 ...
    
    # 初始化 usage 累计器
    self._usage_accumulator = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "call_count": 0}
    
    # ReAct loop
    for iteration in range(self._config.max_iterations):
        # ...
        ai_message = await self._call_llm(messages, ...)
        if session is not None:
            await self._accumulate_context_usage(ai_message)  # 累计，不发送
        # ...
    
    # 循环结束，发送累计 usage
    if session is not None and self._usage_accumulator:
        await self._emit_accumulated_context_usage(session)
    self._usage_accumulator = None
    
    return {"output": ...}

# 新增累计方法
async def _accumulate_context_usage(self, ai_message: Any) -> None:
    if self._usage_accumulator is None:
        return
    usage = getattr(ai_message, "usage_metadata", None)
    input_t = _read_nonneg_usage_int(usage, "input_tokens", "prompt_tokens") or 0
    output_t = _read_nonneg_usage_int(usage, "output_tokens", "completion_tokens") or 0
    total_t = _read_nonneg_usage_int(usage, "total_tokens")
    
    self._usage_accumulator["input_tokens"] += input_t
    self._usage_accumulator["output_tokens"] += output_t
    if total_t is not None:
        self._usage_accumulator["total_tokens"] += total_t
    self._usage_accumulator["call_count"] += 1

# 新增发送累计方法
async def _emit_accumulated_context_usage(self, session: Session) -> None:
    try:
        raw_limit = get_config().get("react", {}).get(
            "context_window_limit_tokens", _DEFAULT_CONTEXT_WINDOW_LIMIT_TOKENS
        )
        limit_tokens = _coerce_context_window_limit_tokens(raw_limit)
        
        acc = self._usage_accumulator
        input_tokens = acc["input_tokens"] if acc["input_tokens"] > 0 else None
        output_tokens = acc["output_tokens"] if acc["output_tokens"] > 0 else None
        total_tokens = acc["total_tokens"] if acc["total_tokens"] > 0 else None
        call_count = acc["call_count"]
        
        used_tokens = (input_tokens or 0) + (output_tokens or 0)
        if total_tokens:
            used_tokens = max(used_tokens, total_tokens)
        
        has_usage = input_tokens is not None or output_tokens is not None or total_tokens is not None
        usage_percent = round(min(100.0, used_tokens / limit_tokens * 100), 1) if has_usage and limit_tokens > 0 else None
        
        await session.write_stream(
            OutputSchema(
                type="context.usage",
                index=0,
                payload={
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": total_tokens,
                    "used_tokens": used_tokens if has_usage else None,
                    "limit_tokens": limit_tokens,
                    "usage_percent": usage_percent,
                    "call_count": call_count,  # 新增：ReAct 调用次数
                },
            )
        )
    except Exception:
        logger.debug("accumulated context_usage emit failed", exc_info=True)
```

### 4.2 interface.py 修改（可选，增加 call_count 转发）

```python
if chunk_type == "context.usage":
    if isinstance(payload, dict):
        return {
            "event_type": "context.usage",
            "input_tokens": payload.get("input_tokens"),
            "output_tokens": payload.get("output_tokens"),
            "total_tokens": payload.get("total_tokens"),
            "limit_tokens": payload.get("limit_tokens"),
            "usage_percent": payload.get("usage_percent"),
            "call_count": payload.get("call_count"),  # 新增
        }
```

---

## 五、OpenViking 集成是否影响 token 统计？

**不影响。**

| 集成点 | 对 token 统计的影响 |
|------|-------------------|
| `_assemble_openviking_context()` | 只添加 `SystemMessage`，模型返回的 `usage_metadata` 已包含这些消息 |
| `_inject_openviking_memory()` | 追加到 query 字符串，属于 input，已被 model 统计 |
| `_capture_to_openviking()` | 模型响应完成后才调用，不影响 usage_metadata |
| `before_reset()` | session 重置前调用，不涉及 LLM 调用 |

OpenViking 的集成只影响**输入消息内容**，不影响模型返回的 usage 数据。token 统计问题纯粹是 ReAct 循环内部的**累计机制缺失**。

---

## 六、验证方法

修复后，可通过以下方式验证：

1. **单轮对话**：发送一条消息，确认 `context.usage` 的 `input_tokens` / `output_tokens` 与 model 返回一致
2. **多轮 ReAct**：发送需要 tool call 的消息（如"搜索今天的天气"），确认：
   - `call_count > 1`
   - `input_tokens` 和 `output_tokens` 是各轮之和
3. **日志验证**：在 `_emit_accumulated_context_usage` 中增加 debug 日志，确认累计值正确
