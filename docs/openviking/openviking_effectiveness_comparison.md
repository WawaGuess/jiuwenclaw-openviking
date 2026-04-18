# officeclaw 对接 OpenViking 能否达到 develop 效果？

> 基于源码分析的功能对齐评估。

---

## 一、结论

**不能。** 核心功能（recall、capture、commit）都能工作，但在 **assemble 语义**、**消息捕获完整性**、**注入清洗** 三个关键点上存在差距，导致 officeclaw 的 OpenViking 集成效果弱于 develop。

---

## 二、无法对齐的差距

| 能力 | develop（能做到） | officeclaw（当前做不到） | 影响 |
|------|-----------------|------------------------|------|
| **assemble 替换原始历史** | `ContextProcessor` 完全替换 `context_window.context_messages`，LLM 只看见 OpenViking 压缩后的上下文 | 仅追加 `SystemMessage`（overview + abstracts），ReActAgent 仍拼接完整的 `history.json` 历史 | **Token 消耗更高**，长会话时上下文膨胀 |
| **捕获完整 ReAct 循环消息** | `after_invoke` 差分提取 `ctx.context.get_messages()`，包含 ToolCall / ToolMessage | 仅捕获最终 user_query + assistant_content 两个字符串 | **Tool 调用记忆丢失**，OpenViking 无法归档工具交互过程 |
| **注入块清洗** | `_clean_injected_blocks()` 正则清洗被模型 echo 的 `<relevant-memories>` | 未实现 | 模型可能把记忆块内容又写回 OpenViking，造成循环污染 |
| **Tool 配对清洗** | `_sanitize_tool_use_result_pairing()` 保证 ToolCall / ToolMessage 严格配对 | 未涉及 | assemble 时若 OpenViking 返回的消息含 tool use，可能破坏 ReAct 的 tool 配对约束 |

---

## 三、为什么做不到

### 3.1 assemble 无法完全替换

develop 的 `OpenVikingContextProcessor` 挂载在 `ContextEngine` 的 `on_get_context_window()` 钩子上，**在上下文窗口构建的最后一步拦截并替换整个消息列表**。

officeclaw 没有 `ContextEngine` / `ContextProcessor` 机制。`_assemble_openviking_context()` 只能在 `invoke()` 前把内容追加到 `system_messages` 前面，**无法阻止 ReActAgent 继续读取 `history.json` 拼接完整历史**。

> 要完全对齐，需要修改 `openjiuwen.ReActAgent` 的核心上下文构建逻辑，这不是简单的集成层改动。

### 3.2 消息捕获不完整

develop 的 `after_invoke` 通过 `self._pre_message_count` 记录本轮前后的消息数量差，**精确提取本轮新增的完整消息流**（包括多轮 tool call）。

officeclaw 的 `_capture_to_openviking()` 只收到两个字符串参数。虽然可以改成从 `history.json` 读取差分，但：
- 需要额外维护消息偏移计数
- 流式响应时的消息边界更难精确对齐
- Tool 消息的格式转换（`ToolCall` / `ToolMessage` → OpenViking parts）需要额外实现

### 3.3 框架钩子缺失

develop 的 `DeepAgentRail` 提供 `before_invoke` / `before_model_call` / `after_invoke` 三个生命周期钩子，recall 和 capture 的时序由框架保证。

officeclaw 没有 Rail 机制，所有调用都是**手动嵌入**在 `process_message()` / `process_message_stream()` 的流程中：
- recall 和模型调用之间没有明确的"before_model_call"分界
- 流式响应的 capture 时机与最终 content 的组装逻辑耦合

---

## 四、officeclaw 独有的优势

虽然 assemble 不如 develop 彻底，但 officeclaw 有 develop **没有**的能力：

| 能力 | officeclaw | develop |
|------|-----------|---------|
| **上下文压缩** | `ContextCompactionManager` 在 token > 8000 时自动压缩历史 | ❌ 无 |
| **LLM 摘要生成记忆** | `SessionSummarizer` 主动生成 `MEMORY.md` / `USER.md` | ❌ 无 |
| **记忆编辑工具** | `edit_memory`、`read_memory` | 仅 `write_memory` |

这意味着 **在长会话场景下**，officeclaw 通过 `ContextCompactionManager` 的本地压缩 + OpenViking 的长期归档，实际效果可能**不比 develop 差**，甚至更好（因为 develop 没有本地压缩兜底）。

---

## 五、场景结论

| 场景 | 能否达到 develop 效果 | 说明 |
|------|---------------------|------|
| **短会话（< 20 轮）** | ⚠️ 基本能，但 token 消耗略高 | assemble 不彻底的影响有限 |
| **长会话（> 50 轮）** | ✅ 可能更好 | officeclaw 有 `ContextCompactionManager` 本地压缩 |
| **含复杂 Tool 调用的会话** | ❌ 不能 | Tool 消息捕获不完整，OpenViking 无法归档工具交互 |
| **极致 token 优化** | ❌ 不能 | develop 的 assemble 替换更彻底 |
| **记忆防污染** | ❌ 不能 | 缺少注入块清洗，模型可能 echo 记忆块 |

---

## 六、一句话总结

> 如果核心诉求是"让 OpenViking 接管记忆、降低 token、归档工具调用"，officeclaw 当前方案**不能**完全达到 develop 效果；但如果诉求是"长会话不崩 + 有长期记忆"，officeclaw 通过本地压缩 + OpenViking 补充，体验可能反而更好。
