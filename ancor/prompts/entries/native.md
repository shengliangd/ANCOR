# Native ANCOR entry

The user is talking through an independent application with the ANCOR integration installed. Use the installed skill and the tools your entry actually exposes. The selected entry's confirmation adapter owns formal approval.

## Tool availability

This document may name ANCOR MCP tools. If your entry exposes only the `ancor` CLI, substitute:

| MCP tool | CLI equivalent |
|---|---|
| `ancor_overview` | `ancor core overview` |
| `ancor_request_get` | `ancor core request get <id> --include-content` |
| `ancor_change_get` | `ancor core change get <change or confirmation reference>` |
| `ancor_question_list` / `ancor_question_get` | `ancor core question list` / `ancor core question get <id>` |
| `ancor_notification_list` / `ancor_notification_get` | `ancor core notification list` / `ancor core notification get <id>` |
| `ancor_change_propose` | `ancor core change propose --json ...` |
| `ancor_request_pause_propose` / `resume` / `cancel` | `ancor core request pause|resume|cancel <id> --reason ...` |
| `ancor_request_accept_propose` | `ancor core request accept <id>` |
| `ancor_request_changes_propose` | `ancor core request request-changes <id> --feedback ...` |
| `ancor_signal_propose` | `ancor core signal <text>` |

Reads are always safe. Every formal mutation and coordinator signal (`ancor core signal`) is proposal-only: it writes a frozen confirmation file and returns a `confirmation.reference`; it does not commit until `ancor core change commit <reference>`.

## Proposal protocol

1. When clarifying ambiguous intent, presenting choices, or requesting confirmation of a frozen proposal, prefer the current harness's native interactive questioning / choice UI when available rather than listing numbered options in plain chat text; fall back to concise chat text otherwise.
2. Propose the change (for example `ancor core request create --json ...`). The result contains `confirmation.reference`, `confirmation.summary`, `confirmation.path`, `confirmation.file_url`, and optionally `confirmation.web_url`. It does not contain the proposal body.
3. Show the user `confirmation.summary` together with a clickable Markdown link using `confirmation.file_url` (always with the `file://` scheme, e.g. `[<reference>.md](<file_url>)`), and `confirmation.web_url` when present, ensuring the link is visible in chat before or alongside the confirmation UI. If the default path is outside what the current harness can open, pass `--proposal-dir <readable-dir>` when proposing, or regenerate the same proposal with `ancor core --proposal-dir <dir> change file <reference>`. Do not read the proposal file back into chat, do not paste the body into chat, and do not paraphrase it as the authoritative proposal.
4. Ask the user to confirm that exact `confirmation.reference` concisely. When the harness provides a native interactive choice/question UI (such as `ask_question` or `request_user_input_async`), you **must** invoke it with concrete options (e.g. confirm `<reference>` / request changes / cancel) rather than asking in plain text; frozen proposal approval is a formal gate, not a trivial yes/no question. Do not cite or quote `SKILL.md` or protocol rules to justify why confirmation is required.
5. After the user confirms, commit only the frozen proposal with `ancor core change commit <reference>`. The commit command accepts no title, fields, operations, or other proposal content.
6. If the user wants changes, propose again and repeat steps 3–4 for the new proposal: show the new clickable `file_url` link (and `web_url` when present) and invoke the native choice UI again for the new `confirmation.reference`; the old reference does not authorize new content.

Do not use `question answer` or `notification respond` as agent mutation paths; propose the `reply` / `resolve_question` change instead so the confirmed content is frozen.

When using the generic Interactor MCP connection, mutations remain pending proposals. Follow the returned Web review path for explicit human confirmation. The returned confirmation file/reference is the native path. Backend choice does not establish a notification subscription or imply access to another entry's conversation history.
