# OpenViking 对接方案（officeclaw-openviking 分支）

> 本文档汇总了 JiuwenClaw 与 [OpenViking](https://github.com/volcengine/OpenViking) 上下文数据库的完整对接方案，覆盖架构设计、核心能力、配置说明与快速启动。

---

## 目录

- [一、什么是 OpenViking 对接](#一什么是-openviking-对接)
- [二、架构总览](#二架构总览)
- [三、核心能力](#三核心能力)
- [四、文件清单](#四文件清单)
- [五、配置说明](#五配置说明)
- [六、快速启动](#六快速启动)
- [七、日志与调试](#七日志与调试)
- [八、相关文档索引](#八相关文档索引)

---

## 一、什么是 OpenViking 对接

OpenViking 是字节跳动火山引擎开源的 **Context Database for AI Agents**，专为 Agent 长期记忆与上下文管理设计。JiuwenClaw 通过本分支实现与 OpenViking 的深度集成，让 Agent 具备：

- **跨会话长期记忆**：自动归档历史对话，并在新会话中召回相关知识
- **上下文压缩**：利用 OpenViking 的 L0/L1/L2 三层信息模型，显著降低 LLM Token 消耗
- **自动记忆提取**：对话结束后自动提取 8 类结构化记忆（偏好、任务、知识等）
- **显式记忆工具**：Agent 可通过工具主动查询、存储、展开记忆档案

> **设计原则**：OpenViking 作为 LLM 上下文的"真相源"，同时保留 `history.json` 作为 UI 后备，确保兼容现有 Web 前端的历史记录读取逻辑。

---

## 二、架构总览

集成采用 **Rail + Processor + Client** 三层架构，挂载在 JiuwenClaw DeepAgent 生命周期中：

```
用户发送消息
    → DeepAgent.invoke()
        → OpenVikingMemoryRail.before_invoke()      [异步预取记忆]
        → 模型推理 / 工具调用
        → OpenVikingMemoryRail.before_model_call()  [注入记忆到 prompt]
        → OpenVikingContextProcessor.on_get_context_window()
              [assemble: 用压缩视图替换原始上下文]
        → OpenVikingMemoryRail.after_invoke()       [写入消息 + commit 检查]
```

### 2.1 组件职责

| 组件 | 文件 | 职责 |
|------|------|------|
| **OpenVikingMemoryRail** | `rail.py` | DeepAgentRail 实现：auto-recall、afterTurn capture、commit 触发、显式工具注册 |
| **OpenVikingContextProcessor** | `processor.py` | ContextEngine Processor 实现：`assemble()` 语义，将完整消息历史替换为 OpenViking 压缩视图 |
| **OpenVikingClient** | `client.py` | 异步 HTTP 客户端，封装 OpenViking REST API（find/read/write/commit 等） |
| **ProcessManager** | `process_manager.py` | Local Embedded 模式下启动并监控 OpenViking 子进程 |
| **SessionMapper** | `session_mapper.py` | Session ID ↔ OpenViking Storage ID 的稳定映射（SHA-256 + 字符安全化） |
| **Tools** | `tools.py` | 显式工具：`memory_recall`、`memory_store`、`ov_archive_expand` |

### 2.2 进程关系

```
┌─────────────────────────────────────────┐
│           JiuwenClaw AgentServer        │
│  ┌─────────────────────────────────┐    │
│  │  OpenVikingMemoryRail (Rail)    │    │
│  │  OpenVikingContextProcessor     │    │
│  │  (Processor)                    │    │
│  └─────────────────────────────────┘    │
│              ↓ HTTP (localhost:9045)     │
│  ┌─────────────────────────────────┐    │
│  │  OpenViking Local Server        │    │
│  │  (由 ProcessManager 自动拉起)    │    │
│  └─────────────────────────────────┘    │
└─────────────────────────────────────────┘
```

---

## 三、核心能力

### 3.1 assemble —— 上下文压缩替换

每轮对话前，Processor 调用 `get_session_context()` 获取 OpenViking 的压缩视图：

- `latest_archive_overview`：当前会话的历史摘要（~2k tokens）
- `pre_archive_abstracts`：更早会话的归档索引
- `messages`：最近未归档的原始消息

将这些内容组装为 `SystemMessage` 注入到 LLM 上下文窗口中，**替换掉原始的完整历史消息**，从而大幅降低 token 消耗。

### 3.2 afterTurn —— 自动写入 + Commit

每轮对话结束后，Rail 的 `after_invoke()` 执行：

1. **增量写入**：将本轮新增的 user/assistant 消息通过 `add_session_message()` 写入 OpenViking
2. **阈值检查**：查询 `pending_tokens`，当超过 `commit_token_threshold` 时触发异步 `commit_session()`
3. **后台压缩**：OpenViking 后台对会话进行摘要、提取 8 类记忆、归档

### 3.3 auto-recall —— 自动记忆召回

在 `before_invoke()` 中异步预取，在 `before_model_call()` 中注入：

- 搜索目标 URI：`viking://user/memories`、`viking://agent/memories`
- 按相关性评分过滤，去重，截断，最后格式化为 `<relevant-memories>` prompt block
- 支持 token 预算控制，防止注入过多内容

### 3.4 显式记忆工具

Agent 可在推理过程中主动调用：

| 工具 | 用途 |
|------|------|
| `memory_recall` | 根据 query 从指定 URI 召回相关记忆 |
| `memory_store` | 将结构化信息写入 OpenViking 指定路径 |
| `ov_archive_expand` | 展开指定 archive 的完整内容（L2 读取） |

---

## 四、文件清单

### 新增文件

```
jiuwenclaw/agentserver/memory/openviking/
├── __init__.py           # 公共导出
├── config.py             # OpenVikingConfig 配置模型
├── client.py             # OpenVikingClient HTTP 客户端
├── process_manager.py    # Local Embedded 进程生命周期管理
├── session_mapper.py     # Session ↔ OV ID 映射
├── rail.py               # OpenVikingMemoryRail（Rail 实现）
├── processor.py          # OpenVikingContextProcessor（Processor 实现）
└── tools.py              # 显式记忆工具
```

### 修改文件

```
jiuwenclaw/agentserver/memory/config.py          # 新增 is_openviking_enabled / get_openviking_config
jiuwenclaw/agentserver/eval_adapter.py           # /reset 接口增加 OpenViking sync commit
```

### 测试文件

```
tests/unit_tests/agentserver/memory/test_openviking_config.py       # 配置解析单元测试
tests/unit_tests/agentserver/test_openviking_integration.py         # 集成逻辑单元测试（38 例）
```

---

## 五、配置说明

在 `~/.jiuwenclaw/config/config.yaml` 中添加 `memory.openviking` 段落：

```yaml
memory:
  mode: local                    # 必须保持 local；cloud 模式不启用 OpenViking
  enabled: true
  openviking:
    enabled: true
    base_url: "http://127.0.0.1:9045"
    api_key: ""                  # 本地模式可不填
    agent_id: "default"

    # Local embedded 设置
    port: 9045
    config_path: "~/.openviking/ov.conf"
    startup_timeout_ms: 30000

    # Commit 阈值（默认 200 tokens，建议生产环境 400~4000）
    commit_token_threshold: 200
    max_active_messages: 20

    # Recall 行为
    recall_target_uris:
      - "viking://user/memories"
      - "viking://agent/memories"
    recall_token_budget: 2048
    recall_max_content_chars: 2000
    recall_prefer_abstract: true
    recall_score_threshold: 0.0
    recall_limit: 10

    # Capture
    auto_capture: true
    capture_max_length: 10000
    capture_mode: "semantic"
```

### 关键配置项说明

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `enabled` | `false` | 总开关，必须设为 `true` 才启用 |
| `commit_token_threshold` | `200` | pending_tokens 超过此值触发异步 commit |
| `auto_capture` | `true` | 是否自动将每轮对话写入 OpenViking |
| `recall_token_budget` | `2048` | 注入记忆的最大 token 预算 |
| `recall_prefer_abstract` | `true` | 优先使用 L1 overview，否则 fallback 到 L2 read |

---

## 六、快速启动

### 6.1 环境要求

- Python 3.11 ~ 3.13
- 已安装 `jiuwenclaw` 及其依赖
- OpenViking 本地包已安装（`pip install openviking` 或对应仓库）

### 6.2 首次初始化

```bash
# 1. 初始化 JiuwenClaw 工作区（会生成默认 config.yaml）
jiuwenclaw-init

# 2. 编辑配置，启用 OpenViking
# 修改 ~/.jiuwenclaw/config/config.yaml，按【五、配置说明】添加 memory.openviking

# 3. 启动服务（OpenViking 子进程会自动拉起）
jiuwenclaw-start
```

### 6.3 验证启动

服务启动后，观察日志中应出现：

```
[INFO] OpenViking local server started on port 9045
[INFO] OpenViking client initialized: http://127.0.0.1:9045
[INFO] [OpenVikingMemoryRail] Registered tool: memory_recall
[INFO] [OpenVikingMemoryRail] Registered tool: memory_store
[INFO] [OpenVikingMemoryRail] Registered tool: ov_archive_expand
```

发送一条测试消息，日志中应出现：

```
[INFO] [OpenVikingMemoryRail] before_invoke called
[INFO] [OpenVikingMemoryRail] before_model_call injected N memories
[INFO] OpenViking async commit triggered for <session_id> (pending_tokens=xxx)
```

### 6.4 独立启动 AgentServer（可选）

```bash
# 单独启动 AgentServer，指定端口
jiuwenclaw-agentserver --port 18092
```

> 环境变量 `AGENT_SERVER_PORT` 或 `AGENT_PORT` 也可覆盖默认端口 18092。

---

## 七、日志与调试

### 7.1 常见问题

| 现象 | 原因 | 解决 |
|------|------|------|
| `OpenViking startup failed` | 端口被占用或 OpenViking 包未安装 | 检查端口占用，确认 `openviking` 已安装 |
| `commit_session` 未触发 | `pending_tokens` 未达到阈值 | 调低 `commit_token_threshold` 或发送更多消息 |
| 记忆未召回 | `recall_score_threshold` 过高或目标 URI 为空 | 检查阈值，确认 URI 下有数据 |
| `history.json` 与 OpenViking 内容不一致 | 正常设计，UI 读 `history.json`，LLM 读 OpenViking | 无需处理 |

### 7.2 调试日志级别

在 `config.yaml` 中调高日志级别：

```yaml
logging:
  level: DEBUG
```

OpenViking 组件的 DEBUG 日志会输出每次 find/read/write/commit 的请求与响应详情。

---

## 八、相关文档索引

| 文档 | 内容 |
|------|------|
| [jiuwenclaw_openviking_memory_analysis.md](jiuwenclaw_openviking_memory_analysis.md) | OpenViking 对 JiuwenClaw 记忆模块的收益分析 |
| [jiuwenclaw_openviking_session_lifecycle_takeover.md](jiuwenclaw_openviking_session_lifecycle_takeover.md) | OpenViking 如何接管 Session 生命周期 |
| [jiuwenclaw_openviking_commit_trigger.md](jiuwenclaw_openviking_commit_trigger.md) | Commit 触发机制研究 |
| [jiuwenclaw_memory_lifecycle.md](jiuwenclaw_memory_lifecycle.md) | JiuwenClaw Agent 运行时记忆生命周期详解 |
| [jiuwenclaw_locomo_token_analysis.md](jiuwenclaw_locomo_token_analysis.md) | Locomo Token 消耗分析 |
| [openviking_jiuwenclaw_vs_openclaw_summary.md](openviking_jiuwenclaw_vs_openclaw_summary.md) | JiuwenClaw vs OpenClaw 对接方案对比 |
| [synchronous-tumbling-kite.md](synchronous-tumbling-kite.md) | 同步翻滚风筝（架构时序图） |

---

<p align="center">
  <sub>📖 详细源码实现请参考 <code>jiuwenclaw/agentserver/memory/openviking/</code> 目录</sub>
</p>
