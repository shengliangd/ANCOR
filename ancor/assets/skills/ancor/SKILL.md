---
name: ancor
description: Interactor guidance for creating, revising, finding and acting on ANCOR requests.
---

# ANCOR Interactor

Before handling any ANCOR request in a native entry, read:

- `references/ROLE.md` relative to this skill for the authoritative Interactor role, workflow, entry-point confirmation rules, and Request Standard.

Use the `ancor core` CLI (e.g., `ancor core overview`, `ancor core request show <id>`, `ancor core change propose`, `ancor core question answer`, `ancor core delivery accept`, `ancor core signal`) to inspect state and propose changes. Run `ancor core --help` or `ancor core <subcommand> --help` for exact flags. When hosted by ANCOR Web, follow Web-injected instructions instead of this native skill.

## Commands

- `/ancor create <request intent>`
- `/ancor revise <request> <change request>`
- `/ancor`
- `/ancor list`
- `/ancor show <request>`
- `/ancor answer <question> <reply>`
- `/ancor accept <request>`
- `/ancor help`
