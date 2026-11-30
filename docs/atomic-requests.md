# Versioned requests

A request retains its identity while its title and points change. Content has four groups: outcome, constraint, advice and context. At least one active outcome is required. Each point has a stable identity and immutable content versions. Replacing a point invalidates the exact old version and appends its successor in one transaction. Withdrawing a request does not undo external actions.

## Proposals and confirmation

`ancor_change_propose` accepts the user's original `input`, an optional request ID, current `base` versions and `operations`. Proposing does not commit. Commit validates the affected versions again; a repeated successful commit returns the original result. A conflict requires a new proposal for human review.

Supported operations are:

- `create {title, fields}`;
- `append {field, body}`, `replace {version_id, body, field?}`, `invalidate {version_id}`;
- `title {title}`;
- `reply {question_id, revision, body}`, `resolve_question {question_id, revision, reason}`;
- `pause/resume/cancel {reason}`, `request_changes {feedback}`, `accept {verification_id}`;
- `grant {action, target, scope}`, `revoke {grant_id}`.

A batch may combine an answer, point changes and question resolution. At most one lifecycle action is allowed. Acceptance cannot accompany content edits. An answer does not itself change requirements, resolve the question or grant authority.

Confirmation belongs to the entry point. ANCOR Web displays a proposal card and commits through its explicit confirmation action. The native Codex MCP entry leaves proposals pending for review in Web. Model-generated approval claims are never confirmation.

The machine-facing `ancor core` CLI is proposal-first. A request mutation writes a frozen confirmation file and returns a `confirmation.reference`; `ancor core change commit <reference>` commits only that stored proposal and accepts no title, fields, operations or other content. A changed intent requires a new proposal and a new reference. Trusted integration code may still use the Python API directly.

## Progressive reads and audit

`ancor_overview` returns compact current state. `ancor_request_get` expands one request, including active Goals, questions and Judge verdicts; `include_content=true` reads authoritative requirement points and grants. `include_history=true` expands request audit and transitions. `ancor_request_read` supplies authoritative content within execution-role access rules.

`ancor_change_history` pages committed changes and `ancor_change_get` expands an exact record. Root notes have their own revision sequence and change-ledger records. Updates and deletion require `expected_revision`; notes remain private to Root and do not create human intent or authority.

## Questions and notifications

Root creates a request-scoped question with `ancor_question_create`. The request database records the question and a durable delivery intent in one transaction. The notification owner forwards that intent idempotently to the outbox. Missing transport configuration leaves it pending.

Answers, requirement edits and question resolution can commit in one change. Notification closure follows asynchronously. An unanswered question blocks only actions depending on the answer; independent Goals may continue.

Notifications distinguish pending, sending, uncertain, sent, answered and closed states. Delivery is not human acceptance. A shared store must have one notification owner.

## Goal coordination and lifecycle

Root creates bounded recursive Goals through `ancor_goal_spawn`, supplying the current request generation, objective, done criteria, scope and budget. Child scope and budgets cannot expand parent authority. Goal signals carry steering and generation updates. Root reconciles affected work after request changes; observed generation is coordination state, not proof of completed delivery.

The deterministic daemon watches processes and external job handles. Goals use `ancor_goal_wait` to park and `ancor_goal_handoff` to preserve continuation context across sessions. Pause and cancellation converge through the Goal tree before the final request status is recorded. Stop confirmation and external resource accounting remain explicit.

## Delivery and acceptance

Root submits delivery through `ancor_delivery_submit`. An independent Judge reads the current requirement, checks artifacts and evidence, then calls `ancor_judge_verdict` with accept, reject or escalate.

Verification evidence binds the current generation and covers every active outcome and constraint version. Unmet requirements prevent verification. An accepted Judge verdict opens `awaiting_acceptance`; only the user's explicit acceptance closes the request. Acceptance binds the exact verification attempt, so an older proposal or completion notice cannot accept a newer delivery. Title and note changes do not invalidate content verification.

## Interfaces and storage

The standalone Web workbench uses `/api/web/`. The text/HTML visualizer remains available for read-only snapshots. The standalone Web API owns the browser interface.

The repository creates the current schema and rejects unsupported historical layouts. It contains no database migration commands, legacy task-link translation or automatic historical record conversion. Deployment and data migration are outside this repository's responsibilities.
