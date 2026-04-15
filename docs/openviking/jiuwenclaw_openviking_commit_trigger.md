# JiuwenClaw 触发 OpenViking Session Commit 机制研究

## 1. 触发时机

`commit` 的触发点位于 `OpenVikingMemoryRail.after_invoke` 方法中，这意味着：

- **每轮对话结束后**触发检查。
- 无论本轮模型调用成功或失败（只要 `after_invoke` 被调用），都会执行一次 commit 条件判断。
- 对于流式请求，同样是在整轮响应流结束后触发。

> 代码位置：`jiuwenclaw/agentserver/memory/openviking/rail.py` → `after_invoke()`

---

## 2. 触发条件

Commit 不是无条件执行的，而是基于 **pending_tokens 阈值** 的延迟触发策略：

```python
session_info = await self._client.get_session(ov_session_id, agent_id=agent_id)
pending_tokens = session_info.get("pending_tokens", 0)
if pending_tokens >= self._config.commit_token_threshold:
    asyncio.create_task(
        self._client.commit_session(ov_session_id, agent_id=agent_id),
        name="ov_commit",
    )
```

### 条件拆解

| 步骤 | 说明 |
|------|------|
| 1. 查询 Session | 调用 `OpenVikingClient.get_session(ov_session_id)` 获取当前会话元数据。 |
| 2. 读取 pending_tokens | 从返回的 `session_info` 中提取 `pending_tokens`，代表尚未被 OpenViking 后台压缩/摘要的累积 token 数。 |
| 3. 阈值比对 | 如果 `pending_tokens >= commit_token_threshold`，则触发 commit。 |
| 4. 异步执行 | 通过 `asyncio.create_task(..., name="ov_commit")` 在后台提交，避免阻塞主响应路径。 |

---

## 3. 配置项

阈值通过 `OpenVikingConfig` 控制：

> 代码位置：`jiuwenclaw/agentserver/memory/openviking/config.py`

```python
class OpenVikingConfig(BaseModel):
    commit_token_threshold: int = Field(
        default=4000,
        description="Trigger async commit when pending tokens exceed this",
    )
```

- **默认值**：`4000` tokens。
- 用户可通过 `config.yaml` 中 `memory.openviking.commit_token_threshold` 进行覆盖。

---

## 4. 执行特点

### 4.1 异步非阻塞
Commit 是一个纯后台任务（`asyncio.create_task`），不会等待 OpenViking 的 commit 完成后再把响应返回给前端用户。

### 4.2 Session 维度隔离
每个 `session_id` 独立维护自己的 `pending_tokens`，因此 commit 是按会话各自触发的，不会出现 A 会话的积累导致 B 会话被 commit 的情况。

### 4.3 兜底机制
即使某轮对话的 `pending_tokens` 未达到阈值，OpenViking 服务端本身通常还会具备：
- **会话关闭/过期时的强制 commit**
- **定时后台 commit 任务**

因此阈值策略只是“主动加速 commit”，而不是唯一 commit 路径。

---

## 5. 日志特征

当 commit 被触发时，AgentServer 日志会出现如下 INFO 级别记录：

```
OpenViking async commit triggered for <ov_session_id> (pending_tokens=xxxx)
```

如果在 `after_invoke` 中 commit 检查环节抛异常，则会被捕获并记录为 WARNING：

```
OpenViking afterTurn commit check failed: <exception>
```

---

## 6. 完整调用链

```
用户发送消息
    → DeepAgent.invoke()
        → ctx.lifecycle(BEFORE_INVOKE, AFTER_INVOKE)
            → OpenVikingMemoryRail.before_invoke()   [预取记忆]
            → 模型推理 / 工具调用
            → OpenVikingMemoryRail.before_model_call() [注入记忆到 prompt]
            → OpenVikingMemoryRail.after_invoke()    [写入消息 + commit 检查]
                → _client.add_session_message(...)    [逐条写入新消息]
                → _client.get_session(...)            [查询 pending_tokens]
                → if pending_tokens >= threshold:
                    → asyncio.create_task(_client.commit_session(...))
```

---

## 7. 关键源码索引

| 文件 | 作用 |
|------|------|
| `jiuwenclaw/agentserver/memory/openviking/rail.py:183-198` | `after_invoke` 中的 commit 检查逻辑 |
| `jiuwenclaw/agentserver/memory/openviking/config.py:28-31` | `commit_token_threshold` 配置定义 |
| `jiuwenclaw/agentserver/memory/openviking/client.py` | `get_session` 和 `commit_session` 的 HTTP 封装 |
