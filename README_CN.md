<div align="center">

# JiuwenClaw

> 随叫随到的智能管家，让AI触手可及

[![Python Version](https://img.shields.io/badge/python-3.11%2C3.12%2C3.13-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)
[![华为云MaaS](https://img.shields.io/badge/华为云-MaaS-red)](https://www.huaweicloud.com/)

</div>

## 🌟 项目简介

**JiuwenClaw** 是一款基于Python开发的智能AI Agent，正如其名——"Claw"象征着精准的抓取与连接。它能够将大语言模型的强大能力，通过你日常使用的各类通讯应用，直接延伸至你的指尖。

### ✨ 核心特色

- **生态兼容**：完美支持**华为云MaaS**等主流模型平台
- **无缝对接**：与**小艺开放平台**无缝接入，华为手机用户可通过小艺直接唤醒
- **灵活部署**：支持自托管部署，数据完全自主可控
- **多端接入**：支持Web端、聊天软件等多种交互方式

## 🎯 核心理念

> **懂你所想，自主演进**

### 🤝 贴身任务管家
面对复杂的输入场景——任务追加、指令打断、需求修改，JiuwenClaw都能精准理解，为你智能排期，有条不紊地完成任务。

### 🔄 自主演进
当你表达不满或运行出错时，它会根据你的反馈自动调整相应技能，持续演进，全心全意为你服务。

<p align="center">
  <strong>⚡ 一个始终在线、数据自主的专属AI助理 ⚡</strong>
</p>

## ⚠️ 版本升级提醒

**如果您从旧版本升级到 v0.1.7：**

由于本版本包含重大变更，升级后**必须**重新初始化 JiuwenClaw，否则服务将无法启动。

### 升级前备份数据

| 数据类型 | 原路径 | 说明 |
|---------|--------|------|
| 记忆数据 | `.jiuwenclaw/workspace/agent/memory` | 所有对话记忆 |
| 自定义技能 | `.jiuwenclaw/workspace/agent/skills` | 您的自定义技能 |
| 配置文件 | `.jiuwenclaw/config` | 应用设置 |

### 数据迁移步骤

升级并运行 `jiuwenclaw-init` 后，请手动迁移数据：

1. **迁移记忆数据**：将原目录下的 `.jiuwenclaw/workspace/agent/memory` 复制到 `.jiuwenclaw/agent/memory`

2. **迁移技能数据**：将原目录下的 `.jiuwenclaw/workspace/agent/skills` 复制到 `.jiuwenclaw/agent/skills`

## 🚀 快速上手

### 📦 安装

```bash
# 安装 JiuwenClaw
pip install jiuwenclaw

# 初始化 JiuwenClaw (首次启动)
jiuwenclaw-init

# 启动 JiuwenClaw
jiuwenclaw-start
```

### 💬 使用方式

#### 1️⃣ 对话模式

| 方式 | 说明                                        |
|------|-------------------------------------------|
| **Web前端** | 启动服务后访问 `http://localhost:5173`，通过浏览器直接对话 |
| **小艺频道** | 华为手机用户可直接唤醒小艺，与JiuwenClaw对话               |
| **飞书频道** | 完成渠道配置后，在飞书中与JiuwenClaw畅聊                 |

#### 2️⃣ 定时任务

设置心跳任务，填写待办事项，JiuwenClaw即可定时被唤醒，自动执行预设任务。让你的日程管理更加智能高效！

## 📚 文档导航

| 文档                                  | 核心内容                     |
|:------------------------------------|:-------------------------|
| [📖 快速开始](docs/zh/Quickstart.md)             | 5分钟上手JiuwenClaw          |
| [⚙️ 配置与工作空间](docs/zh/配置信息.md)          | 环境配置与工作区管理               |
| [📁 工作区结构](docs/zh/智能体.md)             | workspace 目录说明，预置与动态生成内容 |
| [🛠️ 技能系统](docs/zh/技能.md)              | 自定义技能开发指南                |
| [📱 频道配置](docs/zh/频道.md)               | 飞书、小艺等频道接入               |
| [⌨️ 命令行指令](docs/zh/命令行指令.md)           | 命令行工具使用指南                |
| [⏰ 定时任务](docs/zh/定时任务.md)             | 定时任务管理                    |
| [🧠 记忆功能](docs/zh/记忆.md)               | 智能记忆与学习                  |
| [🌐 浏览器相关](docs/zh/浏览器.md)             | 自动化浏览功能                  |
| [📋 任务规划](docs/zh/任务规划.md)        | 任务规划与待办事项                |
| [🔄 Skill自演进](docs/zh/Skill自演进.md) | Skill自演进机制                 |
| [📦 上下文压缩](docs/zh/上下文压缩卸载.md)  | 上下文压缩与卸载                 |
| [🚀 开发实践](docs/zh/开发实践/) | 开发实践与经验分享                |

## 🧠 OpenViking 记忆后端（可选）

JiuwenClaw 支持将 [OpenViking](https://github.com/volcengine/OpenViking) 作为高级记忆后端接入，提供结构化长期记忆、自动会话归档以及支持 L0/L1/L2 渐进式加载的语义检索能力。

### 安装依赖

`openviking` 包**未**随 `jiuwenclaw` 默认安装，需要单独安装：

```bash
# 通过 PyPI 安装（如有发布）
pip install openviking

# 或通过源码安装
pip install git+https://github.com/volcengine/OpenViking.git
```

### 启动方式

#### 1. 本地嵌入模式（推荐）
将配置项 `memory.openviking.enabled` 设为 `true` 后，JiuwenClaw 会在启动时自动拉起一个本地的 OpenViking HTTP 子进程：

- **默认端口**：`9045`（若端口被占用会自动顺延）
- **启动命令**：`python -m openviking.server.bootstrap`
- **健康检查**：JiuwenClaw 会轮询 `/health` 接口，直到服务就绪（默认超时 30 秒）
- **生命周期**：AgentServer 关闭时会优雅终止该子进程

#### 2. 连接外部服务
如果你已独立部署 OpenViking 服务端，可直接配置连接地址：

```yaml
memory:
  mode: local
  openviking:
    enabled: true
    base_url: "http://127.0.0.1:9045"
```

### 配置示例

在 JiuwenClaw 配置文件中（例如 `~/.jiuwenclaw/config/memory.yaml`）添加：

```yaml
memory:
  mode: local
  openviking:
    enabled: true
    base_url: "http://127.0.0.1:9045"
    api_key: ""
    agent_id: "default"

    # 本地嵌入模式参数
    port: 9045
    config_path: "~/.openviking/ov.conf"
    startup_timeout_ms: 30000

    # 会话行为
    commit_token_threshold: 4000

    # 记忆召回行为
    recall_token_budget: 2048
    recall_max_content_chars: 2000
    recall_prefer_abstract: true
    recall_score_threshold: 0.0
    recall_limit: 10

    # 自动捕获
    auto_capture: true
    capture_max_length: 10000
```

更多细节请参阅 [记忆功能文档](docs/zh/记忆.md) 及设计文档 [OpenViking 集成方案](docs/openviking/synchronous-tumbling-kite.md)。

## 🤝 参与贡献

我们热烈欢迎社区贡献！无论是提交Bug、提出新功能建议，还是完善文档，都是对项目的宝贵支持。

1. Fork 本仓库
2. 创建您的特性分支 (`git checkout -b feature/AmazingFeature`)
3. 提交您的改动 (`git commit -m 'Add some AmazingFeature'`)
4. 推送到分支 (`git push origin feature/AmazingFeature`)
5. 打开一个 Pull Request

## 📄 开源协议

本项目采用 **Apache License 2.0** 开源协议，详情请参阅 [LICENSE](LICENSE) 文件。

---

<p align="center">
  <strong>让智能触手可及，让生活更加简单</strong><br>
  <sub>✨ JiuwenClaw —— 您的专属AI助理 ✨</sub>
</p>