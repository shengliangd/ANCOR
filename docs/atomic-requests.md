# Versioned requests

A request keeps its identity while its points change. Requests contain a title and four unordered groups: outcome, constraint, advice and context. At least one active outcome is required. The title is presentation metadata. Each point has a stable identity and immutable content versions. Replacement invalidates an exact old version and appends its successor in one transaction. Withdrawal does not undo external actions.

Coordinator notes have a separate version sequence. Each append, replace and invalidate preserves a historical version and a change-ledger entry. Human-facing change history and the dashboard exclude coordinator notes.

## Changes and confirmation

`ancor_change_propose` accepts original `input`, a request ID (omitted for creation), `base` versions, and `operations`. The returned immutable proposal must pass through native clarify hooks. Proposals store a frozen, human-readable Chinese confirmation in the same transaction: request title, exact before/after text, question and answer, lifecycle effects, or delivery evidence. Native choices are “暂不提交” and “确认提交”; a short confirmation reference binds the presentation to the proposal without exposing operation JSON or internal object IDs. Neither a model-provided confirmation flag nor proposal creation commits anything. Commit validates the relevant versions again. Repeated commits return the original result. Conflicts require a new proposal and confirmation.

Read base versions from `ancor_request_get(request_id=..., include_content=true)` and pass only the keys needed by the change. Content uses `generation` and `control_version`; title uses `title_version` and `control_version`. Notes do not change these versions. The adapter supplies the actor profile, and the confirmation hook records its session/tool-call identity. Human identity is unknown unless a trusted integration supplies it; profile identity must not be represented as a named human.

Operations:

- `create {title, fields}`.
- `append {field, body}`, `replace {version_id, body, field?}`, `invalidate {version_id}`.
- `title {title}`.
- `reply {question_id, revision, body}` and `resolve_question {question_id, revision, reason}`.
- `pause/resume/cancel {reason}`, `request_changes {feedback}`, `accept {verification_id}`.
- `grant {action, target, scope}`, `revoke {grant_id}`.

A change may combine a reply, point updates, question resolution and a rework request. At most one lifecycle action is allowed. Acceptance cannot be combined with changes to the requests being accepted. A reply by itself neither resolves its question nor changes the content. Grants record scoped permission, not an obligation, and do not provision credentials or enforce a universal tool sandbox.

`ancor_change_history` is a compact, cursor-paged index; `ancor_change_get` expands a specific record. `ancor_note_add`, `ancor_note_update`, `ancor_note_delete` and `ancor_note_history` manage coordinator notes; updates and deletes require `expected_revision`.

## Questions and delivery

`ancor_question_create` records a coordinator question and a durable delivery intent in the request database. A task is optional; if supplied it must belong to the request and be blocked. Host polling forwards the intent idempotently to the existing notification outbox. Missing transport configuration leaves the intent pending. Sent, answered, resolved and withdrawn have distinct meanings.

Reply/content/resolution commit together in the request database. Notification closure follows asynchronously; a crash does not lose the authoritative decision.

Request-level questions can put otherwise idle work into waiting-on-human after delivery. Independent ready/running tasks remain executable. Superseded questions are withdrawn, not answered on the user's behalf.

## Incremental coordination

`ancor_request_get(request_id=...)` returns current state and mutation versions, without requirement text, task history, closed notifications or note previews. Add `include_content=true` to read the complete authoritative text and active grants regardless of event acknowledgement: structured requests return points with `point_id`, `version_id` and `body`, without a duplicate brief or storage/audit columns; legacy requests return one complete brief. Completed/archived tasks and closed notifications require their explicit include flags. Notes are discovered through a count and `ancor_note_list`/`ancor_note_get` (the bounded request query also exposes note previews). `ancor_impact_get` returns the current generation, last reviewed generation, change references, task bases and unfinished adjustments; ordinary context only reports whether review or adjustments remain. The host reconstructs an outstanding reconciliation wake from this durable state after acknowledgement or restart, subject to its existing retry budget.

Request identity, content mode and mutation versions appear once in `request`; scoped task rows do not repeat their request identity. `content.exact_via` is the shared expansion query for requirement text and grants. Statistics live under `counts`; `omitted` only provides queries for excluded history. Overview request references carry short health summaries and `attention` identifies priorities. Full health decisions appear only in a request query's `progression`, including any host-owned condition and its next eligible retry time; task evidence and scheduled wakes remain in their own collections. Empty acceptance state is omitted until verification or acceptance becomes relevant.

Request transition history defaults to a count and expansion query when records exist. Pass `request_id` with `include_history=true` for bounded transition summaries and request audit versions. Follow `transitions.next` (the same tool with `before_id`) for older pages. This flag does not expand requirement text, completed tasks, closed notifications, notes or full coordination records.

`ancor_impact_review` must cover every linked task, including completed work. Decisions are unaffected, reverify, revise or retire. `coverage_reason` records how additions and global constraints were considered; old point references alone are insufficient to find all impacts. `ancor_impact_finish` records that an individual adjustment has been applied. An observed generation means assessed, not finished. Impact classification and evidence quality remain coordinator judgments.

Cards supply `generation` and `point_versions`. They are initially held until reviewed and explicitly unblocked. Existing unrelated cards are not automatically stopped when the request changes. Contract edits require an affected card to be stopped and its retained runs to be quiescent; editing the card body cannot update an already-running worker. Current basis or an explicit unaffected decision is required before release. SQLite and native Kanban are not one transaction: held creation and idempotent task keys support recovery. A reused key with a different contract is rejected.

This is asynchronous reconciliation, not an instantaneous cross-process revocation fence. A new prohibition requires the coordinator to stop affected work; actions already performed may require separate remediation. The three role SOUL/SKILL files follow this workflow, including autonomous coordinator exploration and task-scoped worker delegation. Deploy those files together with the matching plugin version.

## Verification and acceptance

Structured evidence binds `generation` and a `coverage` entry for every current outcome/constraint version, plus verification descriptions, artifact references and linked task IDs. Evidence for process constraints must address the process, not just inspect the final artifact. Pending impact adjustments block verification. Content changes invalidate the applicability of the old verification; unchanged evidence may be explicitly reused in the new verification.

Acceptance binds the exact verification attempt. Completion notices use `accept:<request_id>:<verification_id>` for structured requests, obtained from request detail. A later verification, including rework without a content change, gets a new notice identity. Old acceptance proposals and old completion notices cannot apply to a newer delivery. Title and note changes do not invalidate content verification.

## Dashboard and validation

The read-only dashboard displays request content, questions, current task adjustments and recent change history. Confirmation references and transport secrets remain redacted.

Local validation covers transactional rollback, optimistic conflicts, retries, native confirmation, role boundaries, question/outbox recovery, scoped native card adjustment, current-generation verification and dashboard reads. The isolated native probe uses `ANCOR_HERMES_SOURCE` (or the default installed source path) and a disposable database; it does not launch models or modify a live board. [SETUP.md](../SETUP.md) is a historical guide for the retired three-role Kanban deployment, not current installation instructions.

## Task ownership

Each native task belongs to exactly one request. `task_links.task_id` is unique and
must agree with the card’s `ANCOR-LINK`. Re-associating the same owner is idempotent;
associating a different request fails. Reconciliation reports conflicts rather
than replacing ownership. Existing duplicate associations require explicit repair
before opening the store. Shared execution cards and ownership transfer are not supported.
