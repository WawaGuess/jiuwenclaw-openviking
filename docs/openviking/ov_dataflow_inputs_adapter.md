# OpenViking 集成数据流与 Inputs & Adapter 构建说明

本文档说明在 JiuwenClaw 启用 OpenViking 记忆后端后，一次完整用户请求的端到端数据流，并重点解释第 2 步 **"构建 inputs & adapter"** 的具体工作内容。

---

## 完整数据流

```
1. 用户输入 → AgentWebSocketServer
   ├→ append_history_record(role="user") → history.json（UI 后备）
   └→ JiuWenClaw.process_message_stream()

2. 构建 inputs & adapter
   ├→ local 模式，但 is_openviking_enabled() == true
   ├→ JiuWenClawDeepAdapter.create_instance() 启动 OpenViking 子进程（若尚未启动）
   └→ ReActAgentConfig.context_processors 包含 OpenVikingContextProcessor

3. ReActAgent 运行前
   ├→ OpenVikingMemoryRail.before_invoke()
   │   └→ 启动异步 recall prefetch（find viking://user/memories + agent/memories）
   ├→ OpenVikingMemoryRail.before_model_call()
   │   └→ 等待 recall，将 <relevant-memories> 注入 system_prompt_builder
   └→ ReActAgent._init_context() → ContextEngine.create_context(processors=...)

4. LLM 调用前 assemble
   ├→ SessionModelContext.get_context_window() 执行 processor 链
   ├→ OpenVikingContextProcessor.on_get_context_window()
   │   ├→ client.get_session_context(ov_session_id)
   │   ├→ 将 latest_archive_overview → [Session History Summary]（UserMessage）
   │   ├→ 将 pre_archive_abstracts → [Archive Index]（UserMessage）
   │   └→ 将 ctx.messages（活跃消息）追加到末尾，替换原始 context_messages
   └→ 返回压缩后的 ContextWindow 给 ReActAgent

5. LLM 生成 → 流式 chunk 返回

6. Turn 结束 afterTurn
   ├→ append_history_record(role="assistant") → history.json（UI 后备）
   ├→ OpenVikingMemoryRail.after_invoke()
   │   ├→ 提取本轮新增消息 → client.add_session_message(ov_id, role, parts)
   │   └→ 若 pending_tokens >= threshold：client.commit_session(ov_id, wait=false)
   └→ 异步归档在 OpenViking 后台进行

7. 下次请求 → assemble 读取的已经是压缩后的摘要视图
```

---

## 第 2 步：构建 inputs & adapter 详解

这一步发生在 `JiuWenClaw.process_message_stream()` 内部，是调用 LLM 前的初始化与格式转换阶段。核心代码位于：

- `jiuwenclaw/agentserver/interface.py`
- `jiuwenclaw/agentserver/deep_agent/interface_deep.py`

### 2.1 构建 inputs（输入格式化）

将用户发来的原始 WebSocket payload 转换为 DeepAgent（ReActAgent）能理解的结构化输入：

| 原始内容 | 转换目标 | 说明 |
|---------|---------|------|
| 用户文本 | `UserMessage` | 普通对话消息 |
| 文件/图片附件 | `FilePart` / `ImagePart` | 多媒体输入 |
| 工具执行结果 | `ToolResultMessage` | 如上一轮 bash 命令的输出 |
| 系统提示词 | `system prompt` | 根据当前模式（plan/agent/fast）和挂载的 skills 动态组装 |

### 2.2 构建 adapter（适配器实例化）

`JiuWenClawDeepAdapter` 是连接 JiuwenClaw 网关与 `openjiuwen` DeepAgent 的桥梁。`create_instance()` 完成以下初始化：

#### ① 创建 ReActAgent 实例
根据 `mode`（`plan` / `agent` / `team` / `code`）选择对应的 agent 配置并实例化。

#### ② 注册 Rails
调用 `_build_memory_rail()` 挂载记忆轨：
- 若 `is_openviking_enabled() == false` → 使用原生 `MemoryRail`
- 若 `is_openviking_enabled() == true` → 替换为 `OpenVikingMemoryRail`

#### ③ 注册 Tools
将当前 session 可用的技能（skill）注册为 agent 可调用的 tools。

#### ④ 注入 Context Processors
若启用了 OpenViking，将 `OpenVikingContextProcessor` 注入 `ReActAgentConfig.context_processors`。这样后续 `SessionModelContext.get_context_window()` 执行时，就会调用 OpenViking 的 `assemble()` 逻辑。

#### ⑤ 启动 OpenViking 子进程（Local Embedded 模式）
调用 `process_manager.start_openviking_process()`：
1. 探测可用端口（默认从 `9045` 开始，冲突则顺延）
2. 启动 `python -m openviking.server.bootstrap`
3. 轮询 `/health` 接口，直到服务就绪（默认超时 30 秒）
4. 返回 `OpenVikingClient` 供后续调用

---

## 类比理解

把这一步想象为"进教室上课前的准备工作"：

| 概念 | 类比 |
|------|------|
| **inputs** | 把学生的作业、问题整理成老师能看懂的格式 |
| **adapter** | 选好授课老师（ReActAgent），给它准备好黑板（rails）、教具（tools） |
| **OpenViking 启动** | 如果配置了投影仪，要先打开它（启动子进程）并调好画面（注入 processor） |
