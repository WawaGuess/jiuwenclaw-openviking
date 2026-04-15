# OpenViking 如何接管 OpenClaw 的 Session 生命周期

> 基于 `examples/openclaw-plugin` 源码（`index.ts`、`context-engine.ts`）的完整阅读，按生命周期阶段拆解接管机制。

---

## 一、总览：插件的四个角色

OpenViking 通过 `openclaw-plugin` 与 OpenClaw 集成，插件同时扮演四个角色：

1. **Context Engine**：实现 `assemble`、`afterTurn`、`compact`
2. **Hook Layer**：注册 `before_prompt_build`、`session_start`、`session_end`、`agent_end`、`before_reset`
3. **Tool Provider**：注册 `memory_recall`、`memory_store`、`ov_archive_expand` 等显式工具
4. **Runtime Manager**：`local` 模式下启动并监控 OpenViking 子进程

OpenClaw 保留 **Agent Runtime、Prompt Orchestration、Tool Execution**；
OpenViking 接管 **Long-term Memory Retrieval、Session Archiving、Archive Summarization、Memory Extraction**。

---

## 二、Session 身份映射：OpenClaw ↔ OpenViking

接管的第一步是建立 session 对应关系。OpenClaw 的 `sessionId` 可能是 UUID 或带冒号的 key，而 OpenViking 的 AGFS 路径对特殊字符敏感。

**映射函数** `openClawSessionToOvStorageId()`（`context-engine.ts`）：
- 如果 `sessionId` 是标准 UUID，直接复用
- 否则用 `sessionKey` 做 SHA-256，生成稳定的 `OVSessionId`
- 非法字符（如 `:`、`<`、`>` 等）会被安全化

这意味着：**OpenClaw 的每个 session 在 OpenViking 端都有一个唯一、稳定、路径安全的镜像 session**。

---

## 三、生命周期接管的具体阶段

### 3.1 Session 启动/结束：`session_start` / `session_end` / `agent_end`

**注册位置**：`index.ts:1405-1408`

```typescript
api.on("session_start", async (_event, ctx) => {
  rememberSessionAgentId(ctx ?? {});
});
api.on("session_end", async (_event, ctx) => {
  rememberSessionAgentId(ctx ?? {});
});
api.on("agent_end", async (_event, ctx) => {
  rememberSessionAgentId(ctx ?? {});
});
```

**行为**：
- 这些钩子不执行复杂的 IO，只做一件事：**记录 session-agent 映射**
- `rememberSessionAgentId` 维护一个内部查找表，确保后续 `resolveAgentId()` 能根据 `sessionId`/`sessionKey`/`ovSessionId` 三要素中的任意一个，解析出正确的 `X-OpenViking-Agent` 路由头
- 这是后续所有记忆操作（find/commit/read）能够正确隔离多租户 session 的前提

### 3.2 Prompt 构建前自动回忆：`before_prompt_build`

**注册位置**：`index.ts:1411`

这是**读取侧**的核心接管点。流程如下：

```
提取最新用户消息 ──→ 作为 recall query
        ↓
并行调用 OpenViking find()
  ├─ targetUri: viking://user/memories
  └─ targetUri: viking://agent/memories
        ↓
结果处理：去重 → 过滤 leaf-only (level=2) → rerank → token budget trim
        ↓
通过 buildMemoryLinesWithBudget() 读取内容
  ├─ recallPreferAbstract: 优先读 L1 overview，而非 L2 全文
  ├─ recallMaxContentChars: 单条记忆最大字符限制
  └─ recallTokenBudget: 总注入 token 预算
        ↓
生成 prependContext: "<relevant-memories>..."
        ↓
OpenClaw 将其注入 system prompt
```

**关键设计**：
- 不是简单地把向量检索到的 top-k 全文塞进 prompt
- 而是经过 **L1 摘要优先、字符截断、token 预算裁剪** 后才注入
- 这就是 OpenViking 比 LanceDB 省 token 的直接原因

### 3.3 历史上下文组装：`assemble()`（ContextEngine）

**实现位置**：`context-engine.ts:assemble()`

OpenClaw 在每次调用 LLM 前，会通过 ContextEngine 的 `assemble()` 获取当前 session 的消息列表。OpenViking 在这里**彻底接管了历史消息的呈现方式**。

**传统行为**：OpenClaw 直接把所有历史消息原样返回，prompt 随轮次线性增长。

**OpenViking 接管后**：

```typescript
const ctx = await client.getSessionContext(OVSessionId, tokenBudget, agentId);
```

`getSessionContext` 返回 OpenViking 为该 session 维护的压缩视图：

| 返回字段 | 含义 | 对应 Prompt 内容 |
|---------|------|-----------------|
| `latest_archive_overview` | 最新归档的 L1 摘要 | `[Session History Summary]` |
| `pre_archive_abstracts` | 更早归档的 L0 索引列表 | `[Archive Index]` |
| `messages` | 未被归档的活跃消息 | 保留的原始 user/assistant/tool 消息 |

**assemble() 的转换逻辑**：
1. 如果有 `latest_archive_overview`，先插入一条 `user` 消息：`[Session History Summary]\n{overview}`
2. 如果有 `pre_archive_abstracts`，再插入一条 `user` 消息：`[Archive Index]\narchive_001: {abstract}\narchive_002: ...`
3. 然后将 `ctx.messages`（活跃消息）通过 `convertToAgentMessages()` 转换为 OpenClaw 格式，保留 `toolUse`/`toolResult` 配对
4. 最后做 `sanitizeToolUseResultPairing()` 修复工具调用配对

**效果**：
- OpenClaw 看到的不是「100 条原始消息」，而是「1 个 session 摘要 + 1 个归档索引 + 10 条活跃消息」
- token 量从线性增长变为**有界增长**

### 3.4 增量写入与异步归档：`afterTurn()`（ContextEngine）

**实现位置**：`context-engine.ts:afterTurn()`

这是**写入侧**的核心接管点。每轮对话结束后，OpenClaw 调用 `afterTurn()`。

**步骤**：

1. **提取新增消息**：
   ```typescript
   const { messages: extractedMessages, newCount } = 
     extractNewTurnMessages(messages, prePromptMessageCount);
   ```
   只取 `prePromptMessageCount` 之后的消息，避免重复写入。

2. **清洗噪声**：
   - 过滤掉 role 不是 `user` 或 `assistant` 的消息
   - **用正则去掉被注入的 `<relevant-memories>...</relevant-memories>` 块**，防止把 recall 内容误当成对话历史写回

3. **结构化写入 OpenViking session**：
   - 文本消息 → `{type: "text", text: cleaned}`
   - 工具调用 → `{type: "tool", tool_name, tool_input, tool_output, tool_status}`
   - 通过 `client.addSessionMessage(OVSessionId, role, ovParts, agentId, createdAt)` 发送

4. **阈值触发异步 commit**：
   ```typescript
   const session = await client.getSession(OVSessionId, agentId);
   const pendingTokens = session.pending_tokens ?? 0;
   if (pendingTokens >= cfg.commitTokenThreshold) {
     const commitResult = await client.commitSession(OVSessionId, { wait: false, agentId });
   }
   ```

   `commitSession(wait=false)` 在 OpenViking 服务端异步执行：
   - **Phase 1**：归档旧消息，生成 archive
   - **Phase 2**：为 archive 生成 L0 abstract 和 L1 overview
   - **Phase 3**：从整个会话中提取 8 类结构化记忆（profile/preferences/entities/events/cases/patterns/tools/skills）

   由于 `wait=false`，当前 turn 不会被阻塞。

**效果**：
- 对话历史被**持续、增量地**同步到 OpenViking
- 一旦超过 token 阈值，就自动触发后台归档和记忆提取
- 下次 `assemble()` 时，读取到的就是已经压缩好的摘要视图

### 3.5 同步强制压实：`compact()`（ContextEngine）

**实现位置**：`context-engine.ts:compact()`

OpenClaw 的上下文压缩机制会调用 `compact()`。OpenViking 插件声明 `ownsCompaction: true`，表示**由 OpenViking 而不是 OpenClaw 原生逻辑来负责压实**。

**流程**：
1. 获取当前 session 的 token 预估（`getSessionContext`）
2. 调用 `commitSession(wait=true)` **阻塞等待**完成
3. 重新读取 `getSessionContext`
4. 返回压缩后的结果：
   ```typescript
   return {
     ok: true,
     compacted: true,
     result: {
       summary,           // latest_archive_overview
       firstKeptEntryId,  // 最新 archive ID
       tokensBefore,      // 压缩前 token 数
       tokensAfter,       // 压缩后 token 数
     }
   };
   ```

**与 `afterTurn()` 的区别**：
- `afterTurn()` 是**增量追加 + 阈值触发异步 commit**
- `compact()` 是**显式调用 + 阻塞同步 commit**，用于 OpenClaw 主动要求压缩的场景

### 3.6 重置前强制提交：`before_reset`

**注册位置**：`index.ts:1567`

当用户执行 `/new` 或 session 被重置时：

```typescript
api.on("before_reset", async (_event, ctx) => {
  if (sessionId && contextEngineRef) {
    const ok = await contextEngineRef.commitOVSession(sessionId, ctx?.sessionKey);
    // commitOVSession 内部调用 commitSession(wait=true)
  }
});
```

**行为**：
- 在 OpenClaw 清空 session 之前，强制把当前 OpenViking session 做同步 commit
- 确保未归档的活跃消息和记忆不会丢失

---

## 四、数据流全景图

```
┌─────────────────────────────────────────────────────────────────────────┐
│                         OpenClaw Agent Runtime                           │
│  (保留: prompt orchestration, tool execution, LLM calling)              │
└─────────────────────────────────────────────────────────────────────────┘
                                    ↑↓
              ┌─────────────────────┼─────────────────────┐
              │                     │                     │
        before_prompt_build    assemble()            afterTurn()
              │                     │                     │
              ↓                     ↓                     ↓
        自动回忆记忆          读取压缩后的历史         增量写入新消息
        (find L0/L1)          (Summary + Index        + 阈值触发异步 commit
                                + Active Messages)           
              │                     │                     │
              └─────────────────────┼─────────────────────┘
                                    │
                                    ↓
┌─────────────────────────────────────────────────────────────────────────┐
│                         OpenViking Context DB                            │
│  (接管: session storage, archive generation, L0/L1 extraction,           │
│         memory extraction, vector indexing, hierarchical retrieval)      │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 五、关键源码速查

| 功能 | 文件 | 关键代码 |
|------|------|---------|
| Session ID 映射 | `context-engine.ts` | `openClawSessionToOvStorageId()` |
| Context Engine 工厂 | `context-engine.ts` | `createMemoryOpenVikingContextEngine()` |
| assemble 实现 | `context-engine.ts` | `assemble()` ~line 440 |
| afterTurn 实现 | `context-engine.ts` | `afterTurn()` ~line 800 |
| compact 实现 | `context-engine.ts` | `compact()` ~line 880 |
| Hook 注册 | `index.ts` | `api.on("session_start")`, `api.on("before_prompt_build")`, `api.on("before_reset")` ~line 1405 |
| 自动回忆逻辑 | `index.ts` | `before_prompt_build` handler ~line 1411 |
| 显式 commit | `context-engine.ts` | `commitOVSession()` / `doCommitOVSession()` |
| 工具注册 | `index.ts` | `memory_recall`, `memory_store`, `ov_archive_expand` ~line 1000+ |

---

## 六、总结：接管的本质

OpenViking 对 OpenClaw session 生命周期的接管，**不是通过替换 OpenClaw 的运行时代码，而是通过 ContextEngine + Hooks 的插件化扩展，在关键数据流节点上插入自己的存储和检索逻辑**。

具体可以总结为「**读、写、压、回**」四个字的接管：

| 阶段 | OpenClaw 原行为 | OpenViking 接管后 |
|------|----------------|------------------|
| **读（assemble）** | 原样返回所有历史消息 | 返回压缩后的摘要+索引+活跃消息 |
| **写（afterTurn）** | 只存在本地内存/文件 | 增量同步到 OpenViking，自动归档提取记忆 |
| **压（compact）** | OpenClaw 原生压缩逻辑 | OpenViking 阻塞 commit，`ownsCompaction: true` |
| **回（before_prompt_build）** | 无长期记忆 | 自动检索 L0/L1 记忆并注入 prompt |

这套机制让 OpenClaw 的 prompt 不再随对话轮次线性膨胀，而是始终维持在一个「**活跃窗口 + 归档摘要 + 按需记忆**」的受控结构中，从而实现了 LOCOMO 评测中 token 成本降低 80%~90% 的效果。
