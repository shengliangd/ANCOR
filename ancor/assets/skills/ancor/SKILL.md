---
name: ancor
description: Interactor guidance for creating, revising, finding and acting on ANCOR requests.
---

# ANCOR Interactor

Before handling any ANCOR request in a native entry, read:

- `references/ROLE.md` relative to this skill for the authoritative Interactor role, workflow, entry-point confirmation rules, and Request Standard.
- `references/connection.json` relative to this skill for the installed workspace, MCP connection, and confirmation destination.

A copied skill is not proof that its ANCOR tools are connected; if tools are missing, report the missing connection and the installer's registration command without faking approval. When hosted by ANCOR Web, follow Web-injected instructions instead of this native skill.

## Commands

- `/ancor create <request intent>`
- `/ancor revise <request> <change request>`
- `/ancor`
- `/ancor list`
- `/ancor show <request>`
- `/ancor answer <question> <reply>`
- `/ancor accept <request>`
- `/ancor help`
