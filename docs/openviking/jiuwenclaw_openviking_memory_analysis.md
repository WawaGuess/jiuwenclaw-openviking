# OpenViking 对 JiuwenClaw 记忆模块扩展的收益分析

> 基于对 [volcengine/OpenViking](https://github.com/volcengine/OpenViking) 源码与文档的完整阅读，结合 JiuwenClaw 现有记忆架构，分析可借鉴的设计与集成收益。

---

## 一、OpenViking 是什么

OpenViking 是字节跳动火山引擎开源的 **Context Database for AI Agents**。它的核心定位不是传统向量数据库，而是一个专门为 Agent 设计的**上下文数据库**，用**文件系统范式**统一组织 Agent 运行所需的三种上下文：

- **Resource**（知识/规则，用户主动添加，静态）
- **Memory**（记忆，Agent 自动提取，动态更新）
- **Skill**（技能，可调用能力，静态定义+动态使用记忆）

核心口号：*"Say goodbye to vector storage fragmentation — manage Agent context like local files."*

---

## 二、OpenViking 的核心设计亮点

### 2.1 文件系统范式 + Viking URI

OpenViking 放弃了传统 RAG 的扁平向量存储，采用**层级目录结构**管理一切上下文：

```
viking://resources/docs/auth/
viking://user/memories/profile.md
viking://user/memories/preferences/
viking://agent/memories/cases/
viking://agent/skills/search-web/
```

所有操作都基于 POSIX 风格的 API：`ls`、`mkdir`、`read`、`write`、`mv`、`rm`、`grep`、`glob`。Agent 可以像操作本地文件一样浏览、定位、读取上下文。

### 2.2 L0/L1/L2 三层信息模型

| 层级 | 文件 | Token 限制 | 用途 |
|------|------|-----------|------|
| **L0** | `.abstract.md` | ~100 tokens | 向量检索、快速过滤 |
| **L1** | `.overview.md` | ~2k tokens | Rerank、内容导航 |
| **L2** | 原始文件/子目录 | 无限制 | 按需加载完整内容 |

**渐进式加载**：检索时先召回 L0，rerank 用 L1，只有 Agent 确认需要时才读 L2。这种方式能**显著降低 token 消耗**。

### 2.3 8 类记忆自动提取

对话经过 `session.commit()` 后，OpenViking 的 `Compressor` + `MemoryExtractor` 会自动从会话中提取 8 类结构化记忆：

| 类别 | 位置 | 说明 | 更新策略 |
|------|------|------|---------|
| profile | `user/memories/profile.md` | 用户基本信息 | 合并 |
| preferences | `user/memories/preferences/` | 用户偏好 | 追加 |
| entities | `user/memories/entities/` | 实体记忆（人、项目） | 追加 |
| events | `user/memories/events/` | 事件记录 | 只写不更新 |
| cases | `agent/memories/cases/` | Agent 学到的案例 | 只写不更新 |
| patterns | `agent/memories/patterns/` | 学到的模式 | 合并 |
| tools | `agent/memories/tools/` | 工具使用经验 | 合并 |
| skills | `agent/memories/skills/` | 技能执行策略 | 合并 |

### 2.4 双层存储架构

- **AGFS**（Agent Global File System）：内容由 Rust 实现的 RAGFS 管理，支持 localfs/s3fs/memory 后端
- **Vector Index**：只存 URI、向量、metadata，不存原始内容

内容与索引分离，支持独立扩缩容，也避免了向量数据库内存爆炸。

### 2.5 检索机制：目录递归 + 语义搜索

检索流程：
```
Query → Intent Analysis → Hierarchical Retrieval（目录级递归） → Rerank → Results
```

支持：
- `find()`：简单语义搜索
- `search()`：带会话上下文的意图分析搜索
- `grep()`：正则内容搜索
- `glob()`：模式匹配

### 2.6 会话自动归档压缩

OpenViking 的 VikingBot 在 `memory_window`（默认 50 条消息）超限时，会：
1. 克隆当前会话
2. 保留最近 N 条消息在活跃会话中
3. 将旧消息归档压缩，生成 L0/L1
4. 提取 8 类长期记忆写入 AGFS
5. 异步更新向量索引

用户也可以手动触发 `/compact` 或 `/remember`。

### 2.7 已验证的 benchmark 收益

在 LOCOMO（Long-Term Conversation Memory）评测中，OpenViking 作为 OpenClaw 的插件表现：

| 配置 | 准确率 | Input Token 成本 |
|------|--------|-----------------|
| OpenClaw 原生记忆 | 35.65% | 基准 |
| OpenClaw + LanceDB | 44.55% | +111% |
| **OpenClaw + OpenViking** | **52.08%** | **-91%** |

- **准确率提升**：相比原生记忆提升 **~49%**（禁用原生记忆时）或 **~43%**（启用原生记忆时）
- **Token 成本降低**：输入 token 成本降低 **83% ~ 96%**

---

## 三、JiuwenClaw 现有记忆架构的不足

基于此前对 JiuwenClaw 的源码分析，当前记忆系统存在以下可改进点：

1. **没有自动归档闭环**：`sessions/{sid}/history.json` 只是原始消息堆积，代码里没有自动把历史总结成 `memory/*.md` 的链路。
2. **Agent 模式下记忆自动注入关闭**：`agent/fast` 模式下 `MemoryRail` 被显式卸载，Agent 必须显式调用 `memory_search`，体验割裂。
3. **缺乏渐进式加载**：`plan` 模式下 `MemoryRail` 直接把搜索到的记忆片段全文注入 system prompt，没有 L0/L1/L2 的分层概念，容易造成 token 浪费。
4. **记忆文件结构扁平**：`memory/YYYY-MM-DD.md`、`memory/USER.md` 的命名空间有限，难以支持复杂分类（如偏好、实体、事件、工具经验）。
5. **历史与会话索引不同步**：`MemoryIndexManager._sync_session_files()` 查找 `sessions/*.jsonl`，但 `session_history.py` 实际写的是 `history.json`，导致本地索引不会自动包含原始会话历史。
6. **Context 压缩产物不落盘**：`ContextEngineeringRail` 只在内存中做临时 offload，不会沉淀为长期记忆。
7. **Cloud 模式需自行开发后端**：虽然提供了 `MEMORY_BEFORE_CHAT` / `MEMORY_AFTER_CHAT` Hook，但没有现成的高效后端实现。

---

## 四、OpenViking 可为 JiuwenClaw 带来的收益

### 4.1 填补自动记忆归档闭环（高优先级）

**现状问题**：JiuwenClaw 的 `history.json` 越积越多，但不会自动总结为长期记忆。

**OpenViking 方案**：
- 引入 OpenViking 的 `SessionService` + `Compressor` 机制
- 在 JiuwenClaw 的 `process_message_stream()` 结束后（或当 `history.json` 超过阈值时），异步调用 OpenViking 的 `session.commit()`
- 自动提取 8 类记忆并写入 AGFS，同时生成 L0/L1 摘要

**收益**：
- 实现「对话结束 → 自动提取 → 结构化归档」的完整闭环
- 不再需要依赖 Agent 主动调用 `write_memory`（虽然仍可保留该工具作为显式写入入口）

### 4.2 引入 L0/L1/L2 渐进式加载，降低 Token 成本（高优先级）

**现状问题**：`MemoryRail` 直接把搜到的记忆全文塞进 system prompt。

**OpenViking 方案**：
- 用 OpenViking 的 `abstract()`（L0）和 `overview()`（L1）替代直接 `read()`（L2）
- 在 JiuwenClaw 的 `MemoryRail` 或 Cloud Hook 中，先注入 L1 摘要
- 只有当 Agent 显式需要时（如调用 `memory_get`），再读取 L2 完整内容

**收益**：
- 参考 benchmark 数据，输入 token 成本可降低 **80%+**
- 尤其利好 `plan` 模式，可以加载更多记忆而不触达上下文长度上限

### 4.3 用文件系统范式重构记忆目录结构（中优先级）

**现状问题**：`memory/YYYY-MM-DD.md` 的命名空间过于扁平。

**OpenViking 方案**：
- 将 JiuwenClaw 的 `memory/` 目录映射为 Viking URI 空间：
  ```
  viking://user/memories/profile.md
  viking://user/memories/preferences/ui.md
  viking://user/memories/entities/project-foo.md
  viking://agent/memories/tools/bash-best-practices.md
  viking://agent/memories/skills/web-search-tips.md
  ```
- 替换 `write_memory` 的路径校验逻辑，允许更丰富的子目录

**收益**：
- 记忆分类更清晰，检索更精准
- Agent 可以通过 `glob` 或 `ls` 主动探索记忆空间
- 群聊场景下可以按 `user_id` 隔离个人记忆（`viking://user/{user_id}/memories/...`）

### 4.4 增强检索可观测性（中优先级）

**现状问题**：传统 RAG 的检索链是黑盒，出了问题很难 debug。

**OpenViking 方案**：
- OpenViking 支持 `ObserverService`，可以可视化检索轨迹（目录导航路径、意图分析结果、rerank 分数）
- 在 JiuwenClaw 中，可以将这些检索日志通过 `chat.processing_status` 或调试事件暴露给前端

**收益**：
- 开发者能清晰看到「为什么检索到了这条记忆」
- 便于优化 memory 的组织结构和 embedding 质量

### 4.5 作为 Cloud 记忆后端的现成实现（高优先级）

**现状问题**：JiuwenClaw 的 `cloud` 记忆模式依赖外部 Extension 自行实现存储和检索。

**OpenViking 方案**：
- 直接将 OpenViking 作为 Cloud 模式的后端实现
- 写一个新的 `BaseExtension`（如 `OpenVikingExtension`），注册 `MEMORY_BEFORE_CHAT` 和 `MEMORY_AFTER_CHAT`
- `BEFORE_CHAT` 时调用 `client.search()` 或 `client.find()` 查询记忆，填充 `mem_ctx.memory_blocks`
- `AFTER_CHAT` 时调用 `client.session().add_message().commit()` 将对话归档到 OpenViking

**收益**：
- 立即可获得生产级的向量检索、混合搜索、目录递归、自动归档能力
- 不需要从零开发 cloud memory backend

### 4.6 支持跨项目/跨会话的统一记忆中心（中优先级）

**现状问题**：JiuwenClaw 的记忆是 per-workspace（`workspace_dir/memory/`）隔离的。

**OpenViking 方案**：
- OpenViking 支持 HTTP Server 模式，多个 JiuwenClaw AgentServer 实例可以共享同一个 OpenViking 服务端
- 通过 `agent_id` 和 `user_id` 实现多租户隔离

**收益**：
- 企业部署场景下，用户可以在不同项目/不同 Agent 之间共享统一记忆
- 支持记忆的横向扩展（不再受限于单机的 SQLite 文件）

### 4.7 借鉴已有插件快速落地（高优先级）

OpenViking 社区已经提供了：
- **OpenClaw Plugin**（官方）：`examples/openclaw-plugin/`
- **Claude Code Memory Plugin**（社区）：`examples/claude-code-memory-plugin/`

这两个插件的架构都是：
- `auto-recall`：在 prompt 构建前自动检索记忆并注入 system message
- `auto-capture`：在对话结束后自动提取并保存记忆
- MCP / Hook 桥接层

**收益**：
- JiuwenClaw 可以直接参考 OpenClaw Plugin 的实现，改造成基于 `ExtensionRegistry` 的插件
- 大幅降低集成开发成本

---

## 五、建议的集成方案

### 方案 A：作为 Cloud Memory 后端（推荐，改动最小）

**架构**：
```
JiuwenClaw AgentServer
  ├─ local mode: 保持现有 MemoryRail + sqlite-vec（向后兼容）
  └─ cloud mode: OpenVikingExtension
       ├─ MEMORY_BEFORE_CHAT → OpenViking HTTP find/search → memory_block
       └─ MEMORY_AFTER_CHAT  → OpenViking session.commit() → 自动归档
```

**优点**：
- 不破坏现有 local 模式
- cloud 模式立即获得生产级能力
- 参考 OpenClaw Plugin 已有代码，开发周期短

### 方案 B：深度替换本地记忆索引（长期演进）

**架构**：
```
JiuwenClaw AgentServer
  ├─ 移除 sqlite-vec 的 MemoryIndexManager（或降级为 fallback）
  ├─ 引入 OpenViking Embedded Client
  ├─ MemoryRail 调用 OpenViking abstract/overview/read 三层 API
  ├─ write_memory 映射为 VikingFS write()
  └─ history.json 超限时自动触发 OpenViking session.commit()
```

**优点**：
- 统一的 URI 空间、L0/L1/L2 加载、8 类记忆提取
- 解决 history.json 不会自动归档的根本问题

**缺点**：
- 改动面大，需要替换 `agentserver/memory/` 目录下的核心实现
- 需要引入 OpenViking 的 Python SDK 和 Rust AGFS 二进制依赖

### 方案 C：混合方案（折中推荐）

**架构**：
```
JiuwenClaw AgentServer
  ├─ 保留 MemoryIndexManager 作为轻量本地索引
  ├─ 新增 OpenVikingConnector 工具/服务
  ├─ plan 模式：MemoryRail 优先读 OpenViking L1，fallback 到本地索引
  ├─ agent/team 模式：通过 OpenViking 工具显式检索
  └─ 定时任务/事件驱动：history.json → OpenViking session.commit()
```

**优点**：
- 渐进式演进，风险可控
- 既能利用 OpenViking 的高级能力，又保留离线运行能力

---

## 六、关键源码与文档速查

| OpenViking 模块 | 路径 | 作用 |
|----------------|------|------|
| VikingBot 记忆系统 | `bot/vikingbot/agent/memory.py` | `MemoryStore`、OpenViking 客户端调用、用户画像读取 |
| 会话压缩/归档 | `bot/vikingbot/agent/loop.py:698-822` | `_consolidate_memory`、`_consolidate_viking_memory`、超窗自动压缩 |
| 上下文构建 | `bot/vikingbot/agent/context.py` | `ContextBuilder`、system prompt 组装、记忆注入 |
| OpenClaw 插件 | `examples/openclaw-plugin/` | 可直接参考的 Hook + MCP 集成方案 |
| LOCOMO 评测 | `benchmark/locomo/` | 包含导入、评测、裁判、统计完整流程 |
| 架构文档 | `docs/en/concepts/01-architecture.md` | 系统架构、数据流、部署模式 |
| 上下文分层 | `docs/en/concepts/03-context-layers.md` | L0/L1/L2 详解 |
| 存储架构 | `docs/en/concepts/05-storage.md` | AGFS + Vector Index 双层存储 |
| 检索机制 | `docs/en/api/06-retrieval.md` | find/search/grep/glob API |

---

## 七、总结

| 收益维度 | 影响程度 | 说明 |
|---------|---------|------|
| **自动记忆归档** | 🔴 高 | 填补 `history.json → memory` 的自动总结闭环 |
| **Token 成本降低** | 🔴 高 | L0/L1/L2 渐进式加载，benchmark 验证可降低 80%+ |
| **Cloud 后端落地** | 🔴 高 | 现成的生产级 memory backend，无需从零开发 |
| **记忆结构化分类** | 🟡 中 | 8 类记忆 + URI 层级，比扁平 md 文件更易管理 |
| **检索可观测性** | 🟡 中 | 可视化检索轨迹，解决 RAG 黑盒 debug 难题 |
| **跨项目记忆共享** | 🟡 中 | HTTP Server 模式支持多 AgentServer 共享 |
| **插件生态复用** | 🔴 高 | OpenClaw Plugin 可直接参考移植 |

**推荐行动**：
1. **短期**：参考 `examples/openclaw-plugin` 开发一个 `OpenVikingExtension`，作为 JiuwenClaw `cloud` 记忆模式的第一个官方后端实现。
2. **中期**：在 `plan` 模式下试验将 `MemoryRail` 的检索结果从「全文注入」改为「L1 摘要 + L2 按需读取」。
3. **长期**：评估是否用 OpenViking 的 `SessionService` + `Compressor` 替代现有的 `session_history.py` 异步归档逻辑，实现真正的端到端自动记忆生命周期管理。
