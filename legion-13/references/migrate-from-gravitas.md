# Coming from Gravitas

What a Legion 13 user on Gravitas has, and where each part goes under Mister Morph.

| On Gravitas | On Mister Morph | What to do |
|---|---|---|
| `~/.config/pcak/` (`pcak.db`, `projects.json`, `decisions.md`) | The same folder, read by the same kernel | Nothing. Tasks, receipts, projects, decisions and workflows are all there. |
| The `pcak` plugin's `pcak.py` | This plugin's `scripts/pcak.py`, unchanged | Use `python3 "$PCAK"`. Stop calling the copy under `~/.gemini/config/plugins/pcak/`. |
| `~/Gravitas/AGENTS.md`, `CORE.md` | The agent's own persona and instructions | Read them with the person and move the rules they still want. Do not copy the team structure or the PCAK rules: the legion-13 skill has them. |
| `~/Gravitas/roster/*.md` | A role set (`references/role-set.yaml`) | If the person edited a member's file, use their text as that role's prompt. |
| `~/Gravitas/projects.json` | Workspaces | Each project the team works in must be a workspace the agent may use. |
| The daemon's 120-second sweep | The plugin's own sweep while conversations are active, and the sweep job | Offer `references/sweep-cron.md`. |
| The orchestrator's wakeup when a worker finishes | A Solo work thread's summary, or the next scheduled run reading the ledger | Nothing. The ledger is the state: a run that starts reads `inbox` and goes on from there. |
| The board sidecar on port 1415 | The plugin's page beside the chat | Open it with the board skill. |
| `pcak.py run <id> --cpu <cli>` | `python3 "$LEGION13" start <id>`, then a helper | `run` still works, but it holds the shell until the CLI ends. Prefer `start` and a helper. |
| Engines started with permissions bypassed | Mister Morph's own approvals, and this plugin's gate | Tell the person what the gate refuses (setup, step 6). |

## Steps

1. Stop the Gravitas daemon while you check, so two sweeps do not run over one ledger: ask the person to do it.
2. `python3 "$PCAK" doctor`. Report orphaned worktrees and stalled tasks; fix none of them without being asked.
3. `python3 "$PCAK" inbox --all`. For each `CLAIMED` task, the worker that held it is gone. Ask the person, per task, whether to go on with it (its worktree and commits are still there: `start` will refuse a claimed task, so work it in its recorded worktree and `verify` as usual) or to cancel it.
4. Make sure each registered project's folder is one of the agent's workspaces.
5. Go on with the setup skill from step 4 (the roster).

## What is different

- A worker is a Mister Morph helper (a coding CLI, a Solo work thread, a sub-agent), not a process the kernel launched. A work thread cannot start another work thread.
- "Read-only" for the architect and the auditor is an instruction, as it was on Gravitas. Give them only reading tools when you start them.
- A message to the owner goes to a contact (`tg:@name`, `slack:#channel`), so it reaches them outside the app too.
