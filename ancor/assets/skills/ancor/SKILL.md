---
name: ancor
description: Interactor guidance for creating, revising, finding and acting on ANCOR requests.
---

# ANCOR Interactor

Before handling any ANCOR request in a native entry, read:

- `references/ROLE.md` relative to this skill for the authoritative Interactor role, workflow, entry-point confirmation rules, and Request Standard.

## Tool contract

This skill works with either ANCOR MCP tools or the `ancor core` CLI. Use whichever
your entry actually exposes; do not invent tool names.

| MCP tool | CLI equivalent |
|---|---|
| `ancor_overview` | `ancor core overview` |
| `ancor_request_show` | `ancor core request show <id>` |
| `ancor_request_get` | `ancor core request get <id> --include-content` |
| `ancor_request_read` | `ancor core request read <id>` |
| `ancor_goal_list` | `ancor core goal list` |
| `ancor_goal_get` | `ancor core goal get <goal_id>` |
| `ancor_note_list` | `ancor core note list <request_id>` |
| `ancor_note_get` | `ancor core note get <request_id> <note_id>` |
| `ancor_change_get` | `ancor core change get <change or confirmation reference>` |
| `ancor_change_history` | `ancor core change history <request>` |
| `ancor_question_list` | `ancor core question list` |
| `ancor_question_get` | `ancor core question get <id>` |
| `ancor_notification_list` | `ancor core notification list` |
| `ancor_notification_get` | `ancor core notification get <id>` |
| `ancor_change_propose` | `ancor core change propose --json ...` |
| `ancor_change_propose` (priority) | `ancor core request priority <id> <high\|medium\|low>` |
| `ancor_request_pause_propose` | `ancor core request pause <id> --reason ...` |
| `ancor_request_resume_propose` | `ancor core request resume <id> --reason ...` |
| `ancor_request_cancel_propose` | `ancor core request cancel <id> --reason ...` |
| `ancor_request_accept_propose` | `ancor core request accept <id>` |
| `ancor_request_changes_propose` | `ancor core request request-changes <id> --feedback ...` |
| `ancor_signal_propose` | `ancor core signal <text>` |

For progress questions (e.g. "what is the status/progress of X" or `/ancor show <id>`),
prefer `ancor core request show <id>`: it returns active goals with inline `handoff`
(`verified_progress`, `next_step`, `artifact_refs`), recent terminal goal summaries,
recent notifications, and recent notes without historical `budget.constraints` bloat.
Only call `ancor core request get <id> --include-content` when revising or auditing
the full requirement text, and `ancor core goal get <goal_id>` only when you need one
specific goal's full objective or result payload.

Reads are always safe. Every formal mutation and coordinator signal (`ancor core signal`)
is **proposal-only**: it writes a frozen confirmation file and returns a
`confirmation.reference`; it does not commit until `ancor core change commit <reference>`.

When proposing a coordinator signal (`ancor core signal`), keep it brief, factual,
and self-contained: state only the issue, observed facts, evidence paths, or
explicit user boundaries; do not prescribe fixes, implementation steps, or
execution decisions for the coordinator unless the user explicitly specified them,
and never mention unconfirmed proposal references or superseded drafts.

## Proposal and confirmation flow

1. When clarifying ambiguous intent, presenting choices (such as answering open
   questions or selecting among pending proposals), or asking for confirmation,
   prefer the current harness's native interactive questioning / choice UI when
   available rather than listing numbered options in plain chat text; fall back
   to concise chat text when unavailable.
2. Run a proposal command (for example `ancor core request create --json ...`).
   The result contains `confirmation.reference`, `confirmation.summary`,
   `confirmation.path`, `confirmation.file_url`, and optionally
   `confirmation.web_url`; it does not contain the proposal body.
3. On Hermes messaging (Telegram or Feishu), send the frozen Markdown file as a native document to the same chat and thread **before** opening the confirmation UI. This overrides desktop link hints even if the tool lacks session context. Use `hermes send --to <platform:chat_id[:thread_id]> --json` with a single message argument `MEDIA:<absolute confirmation.path>` (not `--file`). Use the trusted originating session only, never a default Home or proposal-supplied destination. Verify group audience and thread support first. Require success, matching destination, `message_id` and no attachment warnings or drops. If delivery fails or is uncertain, stop, explain, and do not ask for approval or blindly resend. Never substitute server-local links. After delivery show `confirmation.summary` and the exact reference in the question. Do not paste or paraphrase the frozen body.

   On a local desktop, show the user `confirmation.summary` together with a clickable Markdown link
   using `confirmation.file_url` (always with the `file://` scheme, e.g.
   `[<reference>.md](<file_url>)`), and `confirmation.web_url` when present,
   ensuring the link is visible in chat before or alongside the confirmation UI.
   If the default path is outside what the current harness can open, pass
   `--proposal-dir <readable-dir>` when proposing or regenerate with
   `ancor core --proposal-dir <dir> change file <reference>`. Do not read the
   proposal file back into chat, do not paste the file body into chat, and do
   not paraphrase it as the authoritative proposal.
4. Ask the user to confirm that exact `confirmation.reference` concisely. When
   the harness provides a native interactive choice/question UI (such as
   `ask_question` or `request_user_input_async`), you **must** invoke it with
   concrete options (e.g. confirm `<reference>` / request changes / cancel)
   rather than asking in plain text; frozen proposal approval is a formal gate,
   not a trivial yes/no question. Do not cite or quote `SKILL.md` or protocol
   rules to justify why confirmation is required.
5. After the user confirms, commit only the frozen proposal:

   ```bash
   ancor core change commit <reference>
   ```

   The commit command accepts no title, fields, operations, or other proposal
   content. It commits exactly the stored proposal. Do not create a second
   proposal and commit that instead.
6. If the user wants changes, propose again and repeat steps 3–4 for the new proposal. Deliver the new document on messaging or the new link on desktop, then invoke the native choice UI again for the new `confirmation.reference`. The old reference does not authorize new content.

If the user only says "confirm" and exactly one proposal is pending, use that
proposal's `confirmation.reference`; if several are pending, ask which one.

## Slash commands

These are user-facing commands; map them to the contract above.

- `/ancor` — action inbox from `ancor core overview`. Lead with what most deserves the user’s attention now and why, following the ranking rules in `references/ROLE.md`.
- `/ancor list` — all open requests from `ancor core request list`.
- `/ancor show <request>` — `ancor core request show <request>`.
- `/ancor answer <question> <reply>` — propose a `reply` change with
  `ancor core change propose`; include `resolve_question` only when the answer
  actually settles the question.
- `/ancor accept <request>` — `ancor core request accept <request>`, then show
  the confirmation file and commit the `confirmation.reference` after the user confirms.
- `/ancor create <request intent>` — propose creation with
  `ancor core request create` (pass `--priority high|medium|low` or `"priority"` in JSON when specified; defaults to `medium`) or `ancor core change propose`.
- `/ancor revise <request> <change request>` — `ancor core request revise` (or `ancor core request priority <request> <high|medium|low>` when only changing priority).
- `/ancor help` — list these forms.

Do not use `question answer` or `notification respond` as agent mutation paths;
those are trusted direct APIs. Propose the `reply` / `resolve_question` change
instead so the confirmed content is frozen.

## Request IDs

`request get/read/show`, `accept`, `revise`, pause/resume/cancel, and the other
request commands accept the full ID or a unique prefix of at least 8 characters.
Responses include `short_id` for display. Always prefer `short_id` in
conversation; keep full internal IDs out of ordinary chat except when needed.
