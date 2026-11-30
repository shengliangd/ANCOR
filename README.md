**English** | [简体中文](README.zh-CN.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="ancor/assets/brand/ancor-logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="ancor/assets/brand/ancor-logo-light.svg">
    <img alt="ANCOR — Human-AI Collaboration System" src="ancor/assets/brand/ancor-logo-light.svg" width="420">
  </picture>
</p>

# ANCOR

**ANCOR (AI-Native Coordination Runtime) turns long-running, multi-step work from a one-off chat into a formal request that is explicitly confirmed, traceable, reviewable, and automatically scheduled.**

## What is ANCOR?

Chat is a good fit for quick questions. It becomes fragile when work spans hours, multiple tools, and external systems:

- **Intent becomes ambiguous**: user requirements, execution methods, and temporary decisions blur together; scope drifts, and general agreement can be mistaken for specific authorization.
- **Coordination depends on the user**: isolated sessions do not know which machines, directories, GPUs, or external quotas the others are using, so the user has to discover conflicts, while agents may interrupt the user for trivial questions.
- **Delivery lacks a trusted state**: an agent says it is done, but no independent verification exists; progress, questions, and final acceptance never form one stable, inspectable state.

ANCOR solves these problems with a **formal request**. A request is a stable commitment boundary containing:

- **Outcome**: what the user ultimately needs;
- **Constraint**: boundaries that must not be violated;
- **Advice**: optional method suggestions;
- **Context**: exact paths, inventories, formats, environment facts, and other details needed to remove ambiguity.

Creating, revising, and accepting a request all require explicit human confirmation. Execution plans, task breakdowns, process logs, and verification evidence stay out of the request body and live in Goal execution records and Judge verdicts.

> [!WARNING]
> **ANCOR coordinates AI agents that can execute commands, read and modify files, access external services, and change shared task state.**
> Role separation and human confirmation are workflow safeguards, not an OS sandbox. They cannot guarantee protection against prompt injection, model errors, credential exposure, or irreversible actions.
>
> Run ANCOR only in environments and with credentials you are prepared to entrust to an AI agent. For untrusted repositories, documents, messages, or users, use a separate OS user, container, or virtual machine with least-privilege credentials. Keep backups and require independent review for production changes, financial actions, access-control changes, and destructive operations.

## Architecture

ANCOR runs as an independent coordination runtime with a standalone Web workbench and connected CLI entries.

- **Interactor** is the human-facing entry point in ANCOR Web or a connected CLI. It reads progress and proposes changes for human confirmation.
- **Root** coordinates confirmed requests, manages recursive Goals, handles blockers and submits delivery.
- **Goal** executes a bounded objective within its scope and budget. It can record an external job and wait without keeping a model session running.
- **Judge** independently checks delivery against the current requirement. A passing verdict opens human acceptance; it does not accept on the human's behalf.

The deterministic daemon handles event wakes, process recovery, external-job watches, budgets and notification delivery. Codex is currently the only registered backend adapter. Named backend configurations, category routing, fallbacks and Web model presets remain configurable; additional adapters can be registered later. Role instructions are packaged in [`ancor/prompts/`](ancor/prompts/); environment knowledge lives in ANCOR memory.

```text
Human confirms request → Root coordinates → Goals execute
                                            ↓
Human accepts delivery ← Judge verifies ← Root submits
```

Request changes retain identity and immutable point history. Root reconciles affected Goals with the current generation. Resource accounting is shared across the Goal tree; it does not replace operating-system resource isolation.

## Standalone installation

Requires Python 3.11+ and a configured Codex CLI backend.

```sh
bash scripts/install.sh
ancor doctor
ancor init
```

Review `~/.ancor/config.yaml` and configure the desired backends, categories and notification sinks before starting services:

```sh
ancor daemon start
ancor web
```

`ancor web` serves the workbench on `127.0.0.1:8765` by default. It provides requests, progress, confirmation cards, delivery artifacts, conversation drafts, memory and runtime status. Drafts save automatically in the current browser. The current REST API is under `/api/web/`.

Use `ancor --help`, `ancor daemon --help`, and `ancor core --help` for commands. The machine-facing `ancor core` CLI is proposal-first: request mutations write a read-only confirmation file and return a `confirmation.reference`. Show that file to the user and commit only the confirmed reference with `ancor core change commit <reference>`; commit accepts no proposal content.

This repository initializes the current database schema. It does not provide migration tools or automatically upgrade unsupported historical database layouts.

## Interaction entries and agent backends

An entry owns user conversation, confirmation and notification routing. A backend runs the agent. These remain independent choices: selecting a backend or model preset inside Web keeps the conversation and confirmation in Web.

| Mode | Instructions and tools | Confirmation |
| --- | --- | --- |
| Web-managed Codex | Injected by ANCOR for the hosted session | Web cards / review pages |
| Native Codex with MCP | Installed skill plus registered tool connection | Pending proposals reviewed in Web |

Codex is currently the only supported CLI entry and backend implementation. The adapter registry, installation target registry and configuration-driven selectors remain extensible. Multiple named configurations can use the Codex adapter with different models or settings.

Managed Codex uses a separate MCP namespace and disables the installed native ANCOR connection for that launch. This tool separation does not by itself isolate Codex home, sessions or long-term memory from the user's CLI; credential reuse and state isolation require separate configuration work.

Use `ancor install codex` or `ancor install hermes` to install the Interactor skill (`SKILL.md` and `references/ROLE.md`), which interacts with ANCOR via `ancor core` CLI commands. `--uninstall` removes the installed skill.

Configure `web.public_url` for native review links. Notification sinks may declare `entry_point` to identify the receiving entry; command/webhook destinations remain explicit and never derive from the chosen backend. Shared business state does not imply shared agent conversation history.

See [interaction architecture](docs/interaction-architecture.md) for the contracts and current capability limits.

## Interactor skill

`ancor install codex` explicitly installs the [`ancor` skill](ancor/assets/skills/ancor/SKILL.md) into the selected CLI. It supports ordinary-language requests and the following conversational shortcuts:

| Command | Purpose |
| --- | --- |
| `/ancor` | Show items needing human action |
| `/ancor create <intent>` | Propose a request |
| `/ancor revise <request> <change>` | Propose a revision |
| `/ancor list` | List open requests |
| `/ancor show <request>` | Read current progress |
| `/ancor answer <question> <reply>` | Propose an answer |
| `/ancor accept <request>` | Propose final acceptance |
| `/ancor help` | Show available shortcuts |

These are skill-level conversational shortcuts, not shell subcommands. ANCOR Web uses confirmation cards. The native Codex MCP entry leaves proposals pending for human review in ANCOR Web.

## Development

```sh
python -m pytest -q
cd web
npm ci
npm run build
```

The Web build is published into `ancor/web/dist/`. Optional browser tests require Playwright and Chromium.

- [Versioned requests and confirmation](docs/atomic-requests.md)
- [Request-writing standard](ancor/assets/skills/ancor/references/REQUEST_STANDARD.md)
