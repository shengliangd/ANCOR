# Interaction entries, backends and the ANCOR runtime

An **entry** owns a human conversation and its confirmation UI. A **backend** runs an Agent. The **runtime** owns requests, proposals, questions, events, Goal execution and Judge verification. Interactor is a role, not the name of an application.

## Managed conversations

ANCOR Web selects a backend and launches an Interactor with `entry_point=web`. It supplies the packaged Interactor SOUL, request-writing standard, Web rules and frozen `web_interactor` MCP tools. The backend cannot change the confirmation mechanism or notification destination. These sessions do not require a globally installed ANCOR skill.

Codex receives the runtime-owned `ancor_managed` MCP connection; the generic installed `ancor` connection is disabled for that launch. Codex is currently the sole registered adapter, while backend configurations, routing and model selectors remain extensible. This MCP separation alone does not isolate the user's Codex home, sessions or memory. Reusing credentials while isolating that state remains separate adaptation work.

Only explicitly compatible backends are selectable. `supports_managed_interactor` is separate from native installation support. Backend presence in PATH alone does not establish managed support.

## Native conversations

The independently used Codex entry installs the skill plus a tool connection. The skill explains intent and request quality; it cannot install consent or replace missing tools.

`ancor install` writes an entry connection description containing the workspace's MCP command and confirmation destination. `--connect` registers the generic connection using the platform's MCP command where supported.

Generic Interactor MCP has read and proposal tools, never an agent-accessible commit tool. Creation, revisions, lifecycle changes, question answers, acceptance and signals remain pending until human confirmation. Current generic native integrations use ANCOR Web for that confirmation. Configure `web.public_url` to an address accessible to the human.

CLI-only native entries use the same frozen-proposal model. `ancor core` request mutations are proposal-only: they write a read-only confirmation file and return a `confirmation.reference`. The confirmation file is rendered from the frozen change presentation, not from model prose. After the human confirms that exact reference, `ancor core change commit <reference>` commits only the stored proposal; it accepts no title, fields, operations or other proposal content. A changed intent requires a new proposal and a new reference. The reference is an audit binding, not a separate authentication factor, so the eventual hardened boundary still belongs to the entry's confirmation UI.

## Business convergence

Every entry calls the same versioned change logic. A notification answer is a business question reply, not just a transport receipt. Notification replies are proposed as business changes and committed by explicit human confirmation. The committed change writes the authoritative reply and a durable event before returning; outbox projection can then be retried without requiring another model-facing query to wake Root. Replying does not automatically resolve a question.

Backend subprocesses receive the configured environment directly, without placing credential environment values in command arguments. The runtime owns temporary launch files and cleans them after exit/cancellation. ANCOR persists backend session identifiers for resume; Codex manages the underlying session storage.

Execution effects belong to the daemon. Entry APIs persist confirmed request lifecycle targets; each daemon scan converges the Goal tree and finalizes the request after execution stops are confirmed. `request_advance` only reads convergence status. Goal pause and stop APIs immediately fence new execution and persist stop intents, while the daemon terminates processes and, for preemptive stops, cancels external jobs. A paused or cancelled Goal record alone does not confirm process exit: inspect `execution_control.stop_confirmed` and `pending_stops`. Failed stops retain their execution handles and are retried after daemon restart; in-flight launches must also finish before a stop is confirmed.

Notification queries are read-only. Explicit reply writes may emit their response event immediately; daemon scans recover missing `notification.response` events from persisted answers using an idempotent source key. Reading an overview or request is never required to recover or dispatch a reply.

## Notifications and conversation state

A notification sink targets a configured entry and destination, independently of the execution backend. `notifiers[].entry_point` is routing metadata, not a backend selector or a guarantee that an arbitrary webhook supports replies.

Keep one scheduler and one notification owner for each workspace. Shared requests, replies and execution records are authoritative across entries; backend session IDs and dialogue history belong to their individual conversation. Switching entry does not resume another entry's AI session. Switching backend inside Web transfers bounded conversation context through Web's relay.

A global signal uses a Web review page; request-bound changes use the workbench's pending proposal cards. Neither a generated review URL nor a successful proposal tool call records human approval.
