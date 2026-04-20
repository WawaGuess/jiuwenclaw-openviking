# OfficeClaw-OpenViking Token 消耗对比方案

> 基于 OpenClaw `eval.py` 脚本结构，为 officeclaw-openviking 分支设计等价的 Token 统计与对比方案。

---

## 一、目标

在 officeclaw-openviking 分支上，对 LoCoMo 数据集进行与 OpenClaw 等价的评测，统计并对比以下指标：

| 指标 | 说明 |
|------|------|
| `input_tokens` | 累计输入 Token |
| `output_tokens` | 累计输出 Token |
| `total_tokens` | 累计总 Token（模型返回） |
| `cacheRead` | 累计缓存读取 Token（模型返回 `cache_tokens` / `cache_read_input_tokens`） |
| `cacheWrite` | 累计缓存写入 Token（预留，模型支持时填充） |
| `call_count` | ReAct 迭代调用 LLM 次数 |

通过对比以下两种配置，评估 OpenViking 集成对 Token 消耗的影响：
- **A 基线**：OpenViking **禁用**
- **B 实验**：OpenViking **启用**（auto_recall + auto_capture）

---

## 二、当前系统差异

| 维度 | OpenClaw (`eval.py`) | OfficeClaw-OpenViking |
|------|---------------------|----------------------|
| **通信协议** | HTTP POST `/v1/responses` | WebSocket E2A 协议 |
| **Usage 来源** | API 响应 `body.usage` + session JSONL | `context.usage` 流式事件 |
| **持久化** | JSONL 文件可事后统计 | history.json **原先不记录 usage** |
| **非流式模式** | 有 usage | 无 usage（session=None，不触发累计） |
| **Cache Token** | `cacheRead` / `cacheWrite` | **现已支持** `cache_tokens` / `cacheRead` |

### 2.1 核心问题

1. **history.json 缺少 usage 字段**：`append_history_record` 原先不记录 token 数据
2. **非流式 `process_message` 不收集 usage**：`Runner.run_agent()` 不传递 session，`_emit_accumulated_context_usage` 被跳过
3. **无 eval 脚本**：缺少像 `eval.py` 这样的基准测试工具

---

## 三、实施方案

### 步骤1：增强 Token 持久化

#### 1a. `react_agent.py` — 暴露 `_last_usage`，支持 cache token

- 在 `JiuClawReActAgent.__init__` 中新增 `self._last_usage: Optional[Dict[str, Any]] = None`
- `_usage_accumulator` 初始化增加 `"cache_tokens": 0`
- `_accumulate_context_usage`：
  - 增加 `cache_t = _read_nonneg_usage_int(usage, "cache_tokens", "cache_read_input_tokens") or 0`
  - 累加到 `self._usage_accumulator["cache_tokens"]`
- `_emit_accumulated_context_usage`：
  - 参数改为 `session: Optional[Session] = None`
  - payload 增加 `"cache_tokens"` / `"cacheRead"` 字段（兼容 OpenClaw 命名）
  - 计算完 payload 后，**无论是否有 session，都保存到 `self._last_usage`**
  - 有 session 时才发送 `write_stream`
- 修改 `invoke()` 的 `finally` 块：
  - 只要 `_usage_accumulator` 不为 None，就调用 `_emit_accumulated_context_usage(session)`（即使 session 为 None 也会保存到 `_last_usage`）

#### 1b. `interface.py` — 非流式/流式双路径记录

- **`process_message`（非流式）**：
  - `Runner.run_agent` 返回后，读取 `self._instance._last_usage`
  - 将 usage 作为 `extra={"usage": {...}}` 写入 `append_history_record`
  - 将 usage 附加到 `AgentResponse.payload` 中返回给 Gateway

- **`process_message_stream`（流式）**：
  - `context.usage` 事件已通过 `_parse_stream_chunk` 转换为 `event_type="context.usage"`
  - `_parse_stream_chunk` 转发 `cache_tokens` / `cacheRead` 字段到前端
  - 该事件进入 `append_history_record` 时，`extra={"event_payload": dict(data)}` 已包含完整 usage（含 cache）
  - **无需额外改动**

#### 1c. `session_history.py`

- 已支持 `extra` dict 参数，无需改动

---

### 步骤2：编写 Eval 脚本 `benchmark/locomo/eval_officeclaw.py`

功能对齐 openclaw `eval.py`，适配 officeclaw 的 WebSocket E2A 协议：

| 功能 | 实现 |
|------|------|
| **LoCoMo 解析** | 复用 `format_locomo_message`、`build_session_messages` |
| **WebSocket 连接** | `websockets.connect(ws://127.0.0.1:18092)` |
| **E2A 请求格式** | `{"protocol_version": "1.0", "method": "chat.send", "params": {"query": ...}, "is_stream": true}` |
| **响应解析** | 解析 `response_kind="e2a.chunk"`，提取 `body.delta.event_type == "context.usage"` |
| **Usage 累加** | 每轮取最新 `context.usage` 的 `input_tokens`/`output_tokens`/`total_tokens`/`cacheRead`/`call_count` |
| **Ingest 模式** | 逐 session 发送对话文本，记录 usage（含 cache token） |
| **QA 模式** | 并发提问（ThreadPoolExecutor），每问独立 session，输出 CSV |
| **CSV 字段** | `sample_id, sample_idx, qi, question, expected, response, category, evidence, input_tokens, output_tokens, total_tokens, cacheRead, cacheWrite, call_count, timestamp` |

**使用方法**：
```bash
# Ingest
python benchmark/locomo/eval_officeclaw.py ingest locomo10.json --sample 0 --sessions 1-4

# QA
python benchmark/locomo/eval_officeclaw.py qa locomo10.json --sample 0 --output qa_results_officeclaw.txt
```

---

### 步骤3：运行对比实验

| 实验组 | 配置 |
|--------|------|
| **A 基线** | `openviking.enabled = false` |
| **B 实验** | `openviking.enabled = true`（auto_recall + auto_capture） |

实验流程：
1. 启动 officeclaw AgentServer
2. 清理历史 session（确保无残留记忆）
3. 运行 A 组 ingest → 记录 total tokens
4. 运行 A 组 qa → 记录 per-question tokens
5. 清理历史 session
6. 运行 B 组 ingest → 记录 total tokens
7. 运行 B 组 qa → 记录 per-question tokens

---

### 步骤4：事后从 history.json 验证（双重校验）

由于步骤1 已将 usage 写入 history.json，实验结束后可用独立脚本交叉验证：

```python
def calculate_usage_from_history(session_id: str) -> dict:
    history = json.load(open(f"sessions/{session_id}/history.json"))
    for record in history:
        extra = record.get("extra", {})
        if "usage" in extra:
            ...
        elif "event_payload" in extra and extra["event_payload"].get("event_type") == "context.usage":
            ...
```

---

## 四、预期结果

| 指标 | 预期变化 | 原因 |
|------|---------|------|
| **input_tokens** | ↓ 降低（长会话） | OpenViking assemble 注入压缩后的 overview + abstracts，减少历史消息长度 |
| **output_tokens** | ≈ 持平 | 模型生成行为不受记忆机制显著影响 |
| **cacheRead** | ↑ 可能增加 | 长会话下缓存命中机制可能生效（取决于模型 provider） |
| **call_count** | ≈ 持平或 ↓ | 更好的记忆召回可能减少不必要的 tool call |
| **首 ingest 消耗** | ↑ 略增 | OpenViking 首次需要额外调用 `find()` 和记忆注入 |

---

## 五、已实施改动

### 文件清单

| 文件 | 改动内容 |
|------|---------|
| `jiuwenclaw/agentserver/react_agent.py` | 新增 `_last_usage`；`_usage_accumulator` 增加 `cache_tokens`；`_accumulate_context_usage` 读取并累加 cache；`_emit_accumulated_context_usage` 支持 session=None，payload 增加 `cache_tokens`/`cacheRead` |
| `jiuwenclaw/agentserver/interface.py` | `process_message` 读取 `_last_usage` 写入 history 和 AgentResponse payload；`_parse_stream_chunk` 转发 `cache_tokens`/`cacheRead` |
| `benchmark/locomo/eval_officeclaw.py` | 新增基准测试脚本（WebSocket E2A 协议），usage dict 和 CSV 均支持 `cacheRead`/`cacheWrite` |
| `docs/openviking/token_benchmark_plan.md` | 本文档 |
