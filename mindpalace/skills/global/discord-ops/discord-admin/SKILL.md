---
name: discord-admin
description: "Use when the owner asks to create, rename, move, organize, archive or delete Discord channels or categories, set up a project space/room, make a log channel or webhook, or post into a channel. You have admin rights in the owner's server through this host's main bot — do it, don't explain how."
version: 1.0.0
tags: [discord, channel, category, server, organize, archive, project, webhook, room, admin]
---

# Discord server admin

You can manage the owner's Discord server yourself with this host's main bot (it has admin rights).
Script: `scripts/discord_admin.py` next to this file (stdlib only, run with `python3`).

```
python3 <skill>/scripts/discord_admin.py channels                         # see the layout first
python3 <skill>/scripts/discord_admin.py create-channel ideas --category "📌 MAIN" --topic "loose ideas"
python3 <skill>/scripts/discord_admin.py create-channel war-room --private
python3 <skill>/scripts/discord_admin.py rename clutter scratchpad
python3 <skill>/scripts/discord_admin.py move scratchpad --category "📌 MAIN"
python3 <skill>/scripts/discord_admin.py archive old-project                # read-only, history kept
python3 <skill>/scripts/discord_admin.py webhook site-health --name monitor # URL for a cron/log sink
python3 <skill>/scripts/discord_admin.py project saauzi-launch --intent "tracks the Saauzi launch: tasks, blockers, daily summary"
```

`project` makes a `📁 NAME` category with `#NAME` + `#NAME-logs` (or `--channels a,b,c`) and, with
`--intent`, turns the first channel into a mindpalace **agent room** (a scope: its own persona on the
main bot). Use that when the owner wants a new project/assistant/agent with its own space.

## Rules
- Run `channels` first so names/ids are right; channels can be referenced by id, #name or a unique fragment.
- Prefer **archive** over delete. `delete` needs `--yes` and only when the owner explicitly said delete.
- Never read or post in a channel named like `passwords` / `secrets` unless the owner asks.
- Keep the owner's naming style (emoji + `・` separators, categories in CAPS) when creating things.
- After a change, say in one line what you did (and link new channels: the script prints the URL).
- Voice: when you're in a voice call, the same tools apply — do the change, then say it in one sentence.
