# JiuwenClaw 记忆机制对比：develop vs officeclaw

> 基于源码分析的两个分支记忆子系统完整对比，供技术选型与维护参考。

---

## 一、架构定位

| 维度 | develop 分支 | officeclaw 分支 |
|------|-------------|-----------------|
| **运行时** | `DeepAgent`（openjiuwen 框架托管） | `JiuClawReActAgent`（直接 ReActAgent 封装） |
| **记忆管理方式** | **框架托管**（Rail 生命周期自动触发） | **应用层托管**（`interface.py` 显式调用） |
| **核心组件** | `MemoryRail` / `CodingMemoryRail` + `MemoryIndexManager` | `MemoryIndexManager` + `ContextCompactionManager` + `SessionSummarizer` |

---

## 二、具体机制对比

### 2.1 长期记忆检索（Recall）

| 能力 | develop | officeclaw |
|------|---------|------------|
| **实现方式** | `MemoryRail`（框架内置）自动在 `before_model_call` 阶段注入相关记忆 | `memory_search` 工具 + `_inject_openviking_memory()` 手动调用 |
| **检索技术** | Embedding 向量相似度（SQLite + 向量索引） | 同左（`MemoryIndexManager`）+ OpenViking `find()` |
| **触发时机** | 框架自动，每轮模型调用前 | 应用层显式，在 `process_message()` 中同步调用 |
| **注入方式** | 通过 `system_prompt_builder.add_section()` 添加 PromptSection | 字符串拼接追加到 query 或直接注入 `system_messages` |
| **Token 控制** | Rail 内部控制 | `recall_token_budget` + `recall_max_content_chars` 显式截断 |

### 2.2 上下文压缩（Context Compaction）

| 能力 | develop | officeclaw |
|------|---------|------------|
| **有无压缩模块** | ❌ **无**（没有 `compaction.py`） | ✅ **有**（`ContextCompactionManager`） |
| **压缩策略** | 依赖框架默认行为或 OpenViking Processor 的 assemble 替换 | 当 token 超过 `threshold=8000` 时，保留最近 10 条消息，其余通过 LLM 摘要压缩 |
| **触发时机** | — | `process_message()` 中每轮调用 `check_and_compact()` |
| **持久化** | — | 压缩结果写入 `compressed_summary.json` |

### 2.3 会话摘要（Session Summarization）

| 能力 | develop | officeclaw |
|------|---------|------------|
| **有无摘要模块** | ❌ **无**（没有 `summarizer.py`） | ✅ **有**（`SessionSummarizer` + `ConversationCompactor`） |
| **摘要方式** | 依赖外部（如 OpenViking 的 `commit()` 后台提取） | 基于 LLM 的主动摘要，可调用 `summarize_session()` |
| **用途** | — | 生成 `MEMORY.md`、`USER.md` 等结构化记忆文件 |

### 2.4 记忆写入（Capture / Store）

| 能力 | develop | officeclaw |
|------|---------|------------|
| **自动写入** | `MemoryRail.after_invoke()` 自动捕获本轮消息差分 | `_capture_to_openviking()` 手动传入 user/assistant 内容 |
| **工具写入** | 通过 `write_memory` 工具（Agent 主动调用） | 同左，额外有 `edit_memory`、`read_memory` |
| **结构化记忆** | OpenViking 后台自动提取 8 类记忆 | LLM-based `summarize_session()` 生成 Markdown 记忆文件 |
| **双写策略** | `history.json` + OpenViking | `history.json` + OpenViking（若启用）+ 本地 `memory/*.md` |

### 2.5 代码记忆（Coding Memory）

| 能力 | develop | officeclaw |
|------|---------|------------|
| **专用 Rail** | ✅ `CodingMemoryRail`（文件系统级代码知识索引） | ❌ **无** |
| **索引范围** | `workspace/coding_memory/` 目录下的代码片段 | — |

---

## 三、OpenViking 在两个分支中的角色

| 角色 | develop | officeclaw |
|------|---------|------------|
| **架构定位** | 通过 `ContextProcessor` 完全**替换**上下文窗口（`assemble()` 语义） | 通过手动方法**补充**记忆召回和会话写入 |
| **上下文替换** | ✅ 完整替换 `context_messages`（overview + abstracts + ov_messages） | ⚠️ 仅追加 `SystemMessage`（overview + abstracts），原始历史仍保留 |
| **消息捕获** | ✅ 差分提取完整 ReAct 循环消息（含 ToolCall / ToolMessage） | ⚠️ 仅捕获最终 user / assistant 文本 |
| **Tool 配对清洗** | ✅ `_sanitize_tool_use_result_pairing()` | ❌ 未涉及 |

---

## 四、哪个更好？

**没有绝对的好坏，取决于使用场景。**

### develop 分支更适合：

- **追求框架一致性**：Rail + Processor 的声明式架构与 openjiuwen 框架深度集成，生命周期由框架自动管理，接入新功能（如新的记忆后端）只需实现新的 Rail / Processor。
- **需要 CodingMemory**：有专门的代码知识索引 Rail，适合编程辅助场景。
- **DeepAgent 生态**：如果你已经在使用 `DeepAgent`、`ContextEngine` 等高级抽象，develop 的记忆机制是原生配套的。
- **OpenViking assemble 语义**：需要完整替换上下文窗口以最大限度降低 token 消耗时，Processor 的 `on_get_context_window()` 是更彻底的做法。

### officeclaw 分支更适合：

- **需要上下文压缩**：`ContextCompactionManager` 在 token 超限时的自动压缩是 develop 没有的，对于长会话场景（如 50+ 轮对话）能显著避免上下文溢出。
- **需要 LLM 摘要生成记忆**：`SessionSummarizer` 能主动调用 LLM 生成结构化的 `MEMORY.md` / `USER.md`，比纯向量检索更适合需要"人类可读记忆"的场景。
- **简单直接**：没有框架抽象的 overhead，所有逻辑在 `interface.py` 中一目了然，调试和定制更直接。
- **与 OpenViking 互补**：officeclaw 保留了本地 `memory/*.md` + SQLite 索引作为后备，OpenViking 作为增强层；develop 更倾向让 OpenViking 完全接管。

---

## 五、核心差异一句话总结

> **develop 是"框架帮你管记忆"** — 生命周期透明、架构优雅，但缺少主动的上下文压缩和 LLM 摘要能力。
>
> **officeclaw 是"自己管记忆"** — 有显式的压缩 / 摘要 / 索引管理，长会话鲁棒性更强，但需要更多手工集成工作。
