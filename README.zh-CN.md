[English](README.md) | **简体中文**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="ancor/assets/brand/ancor-logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="ancor/assets/brand/ancor-logo-light.svg">
    <img alt="ANCOR — 人–AI 协作系统" src="ancor/assets/brand/ancor-logo-light.svg" width="420">
  </picture>
</p>

# ANCOR

ANCOR（AI-Native Coordination Runtime）把长时间、跨步骤的工作，从一次性对话变成可确认、可追踪、可验收、自动调度执行的正式请求。

## ANCOR 是什么

普通聊天适合快速问答，但面对持续数小时、涉及多个工具和外部系统的多项工作，常见问题是：

- **意图越来越模糊**：用户要求、执行方法和临时决定混在聊天记录里，范围容易漂移；一般性同意也可能被误认为具体授权。
- **协作依赖用户居中协调**：各会话不知道彼此正在占用哪些机器、目录、GPU 或外部配额，冲突需要用户发现；同时 agent 又可能为琐碎问题反复打断用户。
- **交付缺少可信状态**：agent 说“完成了”，但没有独立验证；进度、问题和最终验收也没有形成稳定、可检查的统一状态。

ANCOR 用“正式 request”解决这些问题。Request 是一个稳定的承诺边界，包含：

- **目标（outcome）**：用户最终需要得到什么；
- **约束（constraint）**：哪些边界不可违反；
- **建议（advice）**：可选的方法性建议；
- **背景（context）**：准确路径、对象清单、格式、环境事实和消除歧义所需的细节。

请求的创建、修改和验收都需要明确的人类确认。执行计划、任务拆分、过程日志和验证证据不会混入 request 正文，而是进入 Goal 执行记录和 Judge 验证记录。

> [!WARNING]
> **ANCOR 会协调能够执行命令、读写文件、访问外部服务并修改共享任务状态的 AI agent。**
> 角色隔离和人工确认是工作流保护措施，不是操作系统沙箱，不能保证阻止提示注入、模型错误、凭据泄露或不可逆操作。
>
> 只应在你愿意交由 AI agent 操作的环境和凭据范围内运行 ANCOR。处理不可信的代码、文档、消息或用户输入时，请使用独立 OS 用户、容器或虚拟机，并采用最小权限凭据。生产环境变更、财务操作、权限管理和删除操作等重要动作应保留备份，并要求独立审核。

## 架构

ANCOR 是独立的协调运行时，提供独立 Web 工作台及 CLI 对话入口。

- **Interactor**：Web 或已连接 CLI 中的用户入口，查询进度并提出待用户确认的变更。
- **Root**：协调已确认需求，管理递归 Goal，解决阻塞并提交交付。
- **Goal**：在目标、范围和预算内执行任务；外部作业可登记后等待，无需一直占用模型会话。
- **Judge**：独立对照当前需求验证交付。验证通过后等待用户验收，不代替用户接受结果。

确定性的 daemon 负责事件唤醒、进程恢复、外部作业监控、预算和通知投递。目前仅注册 Codex 后端适配器。具名后端配置、类别路由、fallback 和 Web 模型预设仍可配置，之后可继续注册其他适配器。角色提示词位于 [`ancor/prompts/`](ancor/prompts/)，环境知识放在 ANCOR memory 中。

```text
用户确认需求 → Root 协调 → Goals 执行
                              ↓
用户验收交付 ← Judge 验证 ← Root 提交
```

需求修改保留身份和不可变的条目历史，Root 根据当前 generation 调整受影响的 Goal。资源记账覆盖整个 Goal 树，但不替代操作系统的资源隔离。

## 独立安装

需要 Python 3.11+，以及至少一个已配置的 CLI 后端。

```sh
bash scripts/install.sh
ancor doctor
ancor init
```

检查 `~/.ancor/config.yaml`，配置后端、category 和通知出口后启动服务：

```sh
ancor daemon start
ancor web
```

`ancor web` 默认监听 `127.0.0.1:8765`，提供需求、进度、确认卡、交付产物、对话草稿、记忆和运行状态。草稿随编辑自动保存在当前浏览器，当前 REST API 位于 `/api/web/`。

命令详见 `ancor --help`、`ancor daemon --help` 和 `ancor core --help`。面向机器的 `ancor core` 采用「先提案、后确认」：请求变更会生成只读确认文件并返回 `confirmation.reference`。向用户展示该文件，用户确认后用 `ancor core change commit <reference>` 提交；提交命令不接受提案内容。

本仓库只初始化当前数据库结构，不提供迁移工具，也不自动升级不支持的历史数据库结构。

## 交互入口与 Agent 后端

入口负责用户对话、确认和通知路由，后端负责运行 Agent。两者保持独立：在 Web 内切换后端配置或模型预设，对话和确认仍属于 Web。

| 模式 | 指令与工具 | 确认方式 |
| --- | --- | --- |
| Web 托管 Codex | ANCOR 按托管会话注入 | Web 确认卡／确认页 |
| 原生 Codex MCP 入口 | 安装技能并注册工具连接 | 保留提案，交由 Web 审阅 |

目前 CLI 入口和执行后端都只支持 Codex，适配器注册表、安装目标注册表和配置驱动的选择器仍保留扩展能力。可以用不同名称配置多个 Codex 后端，分别选择模型或参数。

托管 Codex 使用独立 MCP 命名空间，并在该次启动中禁用已安装的原生 ANCOR 连接。这只隔离工具连接，尚不等于隔离用户 Codex home、sessions 或长期记忆；凭据复用与状态隔离还需单独完善。

使用 `ancor install codex` 或 `ancor install hermes` 安装 Interactor 技能（`SKILL.md` 与 `references/ROLE.md`），通过 `ancor core` CLI 命令与 ANCOR 交互。`--uninstall` 用于移除已安装的技能。

通过 `web.public_url` 设置原生入口提案的审阅地址。通知出口可用 `entry_point` 标明接收入口；实际 command／webhook 目的地仍须显式配置，不从后端选择推导。多个入口共享业务状态，不自动共享 Agent 对话历史。

约定与当前能力边界见[交互架构](docs/interaction-architecture.md)。

## Interactor 技能

通过 `ancor install codex` 将 [`ancor` 技能](ancor/assets/skills/ancor/SKILL.md) 显式安装到所选 CLI。支持自然语言需求及以下对话快捷指令：

| 指令 | 用途 |
| --- | --- |
| `/ancor` | 查看需要用户处理的事项 |
| `/ancor create <意图>` | 提出需求 |
| `/ancor revise <需求> <变更>` | 提出修改 |
| `/ancor list` | 列出未关闭需求 |
| `/ancor show <需求>` | 查询当前进度 |
| `/ancor answer <问题> <回复>` | 提出回答 |
| `/ancor accept <需求>` | 提出最终验收 |
| `/ancor help` | 查看快捷指令 |

这些是技能层的对话快捷指令，不是 shell 子命令。ANCOR Web 使用确认卡，原生 Codex MCP 入口保留提案，交由用户在 ANCOR Web 审阅。

## 开发

```sh
python -m pytest -q
cd web
npm ci
npm run build
```

Web 构建产物位于 `ancor/web/dist/`。可选浏览器测试需要 Playwright 和 Chromium。

- [版本化需求与确认](docs/atomic-requests.md)
- [需求编写标准](ancor/assets/skills/ancor/references/REQUEST_STANDARD.md)
