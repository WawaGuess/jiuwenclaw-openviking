# OpenViking 对接方案（officeclaw-openviking 分支）

> 本文档汇总了 `officeclaw` 分支与 [OpenViking](https://github.com/volcengine/OpenViking) 上下文数据库的完整对接方案，覆盖架构设计、核心能力、配置说明与快速启动。
>
> **适用范围**：`officeclaw` 分支（基于直接 `openjiuwen.ReActAgent`，**无 DeepAgentRail / ContextProcessor 架构**）。

---

## 目录

- [一、什么是 OpenViking 对接](#一什么是-openviking-对接)
- [二、架构总览](#二架构总览)
- [三、核心能力](#三核心能力)
- [四、文件清单](#四文件清单)
- [五、配置说明](#五配置说明)
- [六、快速启动](#六快速启动)
- [七、日志与调试](#七日志与调试)
- [八、与 develop 分支的差异](#八与-develop-分支的差异)
- [九、相关文档索引](#九相关文档索引)

---

## 一、什么是 OpenViking 对接

OpenViking 是字节跳动火山引擎开源的 **Context Database for AI Agents**，专为 Agent 长期记忆与上下文管理设计。JiuwenClaw 通过本分支实现与 OpenViking 的深度集成，让 Agent 具备：

- **跨会话长期记忆**：自动归档历史对话，并在新会话中召回相关知识
- **上下文压缩**：利用 OpenViking 的 L0/L1/L2 三层信息模型，降低 LLM Token 消耗
- **自动记忆提取**：对话结束后自动提取结构化记忆（偏好、任务、知识等）
- **显式记忆工具**：Agent 可通过工具主动查询、存储记忆

> **设计原则**：OpenViking 作为 LLM 上下文的补充记忆层，同时保留 `history.json` 作为 UI 后备，确保兼容现有 Web 前端的历史记录读取逻辑。

---

## 二、架构总览

`officeclaw` 分支没有 `DeepAgentRail` / `ContextProcessor` 架构，集成采用**手动 Instrument** 方式，直接在 `interface.py` 的 `JiuWenClaw` 类中嵌入 OpenViking 生命周期调用：

```
用户发送消息
    → JiuWenClaw.process_message() / process_message_stream()
        │
        ├─▶ _inject_openviking_memory()          [recall：注入相关记忆]
        │         → 模型推理 / 工具调用
        ├─▶ _capture_to_openviking()             [afterTurn：写入消息 + commit 检查]
        │
        └─▶ before_reset() → commit_session()    [reset 前：同步归档]
```

### 2.1 组件职责

| 组件 | 文件 | 职责 |
|------|------|------|
| **OpenVikingClient** | `client.py` | 异步 HTTP 客户端，封装 OpenViking REST API（find/read/write/commit 等） |
| **ProcessManager** | `process_manager.py` | Local Embedded 模式下启动并监控 OpenViking 子进程 |
| **SessionMapper** | `session_mapper.py` | Session ID ↔ OpenViking Storage ID 的稳定映射（SHA-256 + 字符安全化） |
| **Tools** | `tools.py` | 显式工具：`memory_recall`、`memory_store`、`ov_archive_expand` |
| **JiuWenClaw** | `interface.py` | 核心集成入口：recall / capture / reset / shutdown |

### 2.2 进程关系

```
┌─────────────────────────────────────────┐
│           JiuwenClaw AgentServer        │
│  ┌─────────────────────────────────┐    │
│  │  JiuWenClaw (interface.py)      │    │
│  │  ├─ _inject_openviking_memory   │    │
│  │  ├─ _capture_to_openviking      │    │
│  │  └─ before_reset / _shutdown    │    │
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

### 3.1 recall —— 自动记忆召回

在 `process_message()` / `process_message_stream()` 中，模型调用前执行 `_inject_openviking_memory()`：

- 搜索目标 URI：`viking://user/memories`、`viking://agent/memories`
- 按相关性评分过滤，去重，按 L1 overview → L2 read 顺序获取内容
- 截断到 `recall_max_content_chars`，并按 `recall_token_budget` 控制总 token
- 格式化为 `<relevant-memories>` prompt block，追加到用户 query 前

### 3.2 afterTurn —— 自动写入 + Commit

模型输出后执行 `_capture_to_openviking()`：

1. **增量写入**：将 user/assistant 消息通过 `add_session_message()` 写入 OpenViking
2. **阈值检查**：查询 `pending_tokens`，当超过 `commit_token_threshold` 时触发异步 `commit_session()`
3. **后台压缩**：OpenViking 后台对会话进行摘要、提取记忆、归档

### 3.3 pre-reset —— 会话重置前同步归档

`before_reset()` 在 session 重置前调用：

- 同步执行 `commit_session()`，确保未归档消息不丢失
- 避免 reset 后 pending 消息被丢弃

### 3.4 显式记忆工具

Agent 可在推理过程中主动调用：

| 工具 | 用途 |
|------|------|
| `memory_recall` | 根据 query 从指定 URI 召回相关记忆 |
| `memory_store` | 将结构化信息写入 OpenViking 指定路径 |
| `ov_archive_expand` | 展开指定 archive 的完整内容（L2 读取） |

### 3.5 生命周期管理

- **启动**：`create_instance()` 中检测 `memory.openviking.enabled`，自动拉起本地 OpenViking 子进程
- **关闭**：`app_agentserver.py` 的 finally 块中调用 `_shutdown_openviking()`，优雅关闭子进程

---

## 四、文件清单

### 新增 / 核心文件

```
jiuwenclaw/agentserver/memory/openviking/
├── __init__.py           # 公共导出
├── config.py             # OpenVikingConfig 配置模型
├── client.py             # OpenVikingClient HTTP 客户端
├── process_manager.py    # Local Embedded 进程生命周期管理
├── session_mapper.py     # Session ↔ OV ID 映射
└── tools.py              # 显式记忆工具

# ⚠️ 以下两个文件为 develop 分支遗留代码，在 officeclaw 分支上未被使用：
# ├── rail.py               (DeepAgentRail 实现)
# └── processor.py          (ContextProcessor 实现)
```

### 修改文件

```
jiuwenclaw/agentserver/memory/config.py          # 新增 is_openviking_enabled / get_openviking_config
jiuwenclaw/agentserver/interface.py              # 嵌入 _inject / _capture / before_reset / _shutdown
jiuwenclaw/app_agentserver.py                    # shutdown hook
jiuwenclaw/agentserver/eval_adapter.py           # /reset 接口增加 sync commit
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
[INFO] [JiuWenClaw] OpenViking local server ready
[INFO] OpenViking client initialized: http://127.0.0.1:9045
```

发送一条测试消息，日志中应出现：

```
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

## 八、与 develop 分支的差异

| 差异点 | develop 分支 | officeclaw 分支（本分支） |
|--------|-------------|-------------------------|
| **架构** | `DeepAgentRail` + `ContextProcessor` | 手动 instrument（直接方法调用） |
| **接入文件** | `interface_deep.py` + `deep_agent/` | `interface.py` |
| **recall** | `OpenVikingMemoryRail.before_invoke() / before_model_call()` | `_inject_openviking_memory()` |
| **capture** | `OpenVikingMemoryRail.after_invoke()` | `_capture_to_openviking()` |
| **assemble** | `OpenVikingContextProcessor.on_get_context_window()` | **未实现**（officeclaw 无 Processor 机制） |
| **工具注册** | Rail 内自动注册 | `tools.py` 显式装饰器注册 |

> `rail.py` 与 `processor.py` 虽然存在于本分支的代码目录中，但因 `officeclaw` 分支没有对应的 `DeepAgent` 和 `ContextEngine` 基础设施，**这两个文件未被实际加载和使用**。

---

## 九、相关文档索引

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
  <sub>📖 详细源码实现请参考 <code>jiuwenclaw/agentserver/interface.py</code> 中的 OpenViking 相关方法</sub>
</p>
