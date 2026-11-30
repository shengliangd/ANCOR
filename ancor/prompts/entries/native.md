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
| `ancor_signal_propose` | `ancor core signal <text>` (informational) |

Reads are always safe. Every formal mutation is proposal-only: it writes a frozen confirmation file and returns a `confirmation.reference`; it does not commit.

## Proposal protocol

1. Propose the change (for example `ancor core request create --json ...`). The result contains `confirmation.reference` and `confirmation.path`. It does not contain the proposal body.
2. Open `confirmation.path` with your harness's file viewer / show / read tool. If that path is outside the files your harness can display, pass `--proposal-dir <workspace-readable-dir>` when proposing, or regenerate the same proposal with `ancor core --proposal-dir <dir> change file <reference>`. Do not paste the body into chat yourself, and do not paraphrase it as the authoritative proposal.
3. Ask the user to confirm that exact `confirmation.reference`.
4. After the user confirms, commit only the frozen proposal with `ancor core change commit <reference>`. The commit command accepts no title, fields, operations, or other proposal content.
5. If the user wants changes, propose again and show the new file/`confirmation.reference`; the old reference does not authorize new content.

Do not use `question answer` or `notification respond` as agent mutation paths; propose the `reply` / `resolve_question` change instead so the confirmed content is frozen.

When using the generic Interactor MCP connection, mutations remain pending proposals. Follow the returned Web review path for explicit human confirmation. The returned confirmation file/reference is the native path. Backend choice does not establish a notification subscription or imply access to another entry's conversation history.
