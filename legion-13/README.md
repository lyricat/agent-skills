# legion-13

The Legion 13 way of working, as a skill and a Mister Morph plugin.

Legion 13 is a method for running a small team of coding agents for one owner. It was built for [Gravitas](https://github.com/xiaolai/gravitas). Its process lives in **PCAK**, a stdlib-only Python script over a SQLite ledger:

- every ask is logged as a task before work starts;
- each task is built in its own git worktree (`<repo>/.wt/task-<id>`);
- a task is verified by running its check command, which records a receipt bound to the exact commit;
- one command merges, and it refuses a missing receipt, a commit that moved, a dirty tree, or a leaked secret.

This folder brings that to Mister Morph without changing the kernel, so someone who used Legion 13 on Gravitas keeps their ledger, their projects, their decisions and their commands.

## Install

```bash
mistermorph plugins install ./legion-13
```

Then ask the agent to "set up Legion 13". It checks or creates the ledger, registers the projects you name, and offers the scheduled jobs. Coming from Gravitas: the ledger in `~/.config/pcak` is used as it is; see [`references/migrate-from-gravitas.md`](references/migrate-from-gravitas.md).

Requires Python 3.9 or later and git.

## What is in it

| Part | What it is |
|---|---|
| [`SKILL.md`](SKILL.md) | The method: roles, the owner's gates, one task from log to merge, helpers, audit, scheduled runs. |
| [`scripts/pcak.py`](scripts/pcak.py), [`pcak_wf.py`](scripts/pcak_wf.py) | The PCAK kernel and its workflow engine, unmodified. |
| [`scripts/legion.py`](scripts/legion.py) | Mister Morph's side: a claim bound to a conversation, the hooks, the board's state and buttons. |
| [`.morph-plugin/`](.morph-plugin/plugin.json) | The plugin manifest and hooks. |
| [`canvas/index.html`](canvas/index.html) | The board: what is in flight, what shipped, receipts, projects, decisions. |
| [`morph/setup`](morph/setup/SKILL.md), [`morph/board`](morph/board/SKILL.md) | Skills that set the plugin up and open the board. |
| [`agents/`](agents/) | The six roles as agent files, in the form Claude Code plugins use. |
| [`references/`](references/) | The role set for Mister Morph, sample job prompts, message templates, the migration guide. |

## What the plugin does by itself

| Hook | What it does |
|---|---|
| Start of a conversation | Adds a few lines: the registered projects and what waits in the ledger. |
| Before a shell command | Refuses a plain `git merge` into a registered project's default branch, and, if you turn it on, a `git push` until you said yes. |
| After a shell command, and at the end of a run | Runs the kernel's fast sweep (at most every two minutes) and refreshes the board. No model is involved. |
| End of a run | Once, sends the run back if it claimed a task that has no passing receipt for its current commit. |

Settings (**Settings › Plugins › legion-13**): the ledger folder, the gate (merge, merge and push, off), the end-of-run reminder, and the lines added to each conversation.

## Limits

- **The roster and the jobs need a Mister Morph that reads plugin agents and jobs.** There the six roles are the role set `plugin:legion-13`, picked on the Persona page, and the sweep and work jobs are added with `mistermorph plugins jobs add legion-13 <job>`. On an older one, the role set is created by hand from [`references/role-set.yaml`](references/role-set.yaml) and the jobs from the sample prompts; the setup skill covers both.
- **The hooks read shell commands as text.** A merge hidden in a script or a `bash -c` gets past them, and they do not see what a coding CLI runs. They do cover `spawn` sub-agents on a Mister Morph that passes tool hooks to them. The kernel's merge gate is the guarantee; the hooks stop only the plain way around it.
- **Read-only roles hold by rule only for sub-agents.** With the role set picked, a `spawn` sub-agent with Octavian's role gets `read_file` and nothing else (Mister Morph has no separate search tools, so he reads the files he is pointed at), and Atia's gets `read_file` and `bash`. Neither role can be given to a coding CLI. A Solo work thread with such a role is still held only by its instructions.
- **`pcak.py merge` checks out the default branch in the project's own folder** to merge. That is the kernel's behaviour, unchanged.
- **Not carried over from Gravitas:** the status-card MCP server and the Node board sidecar (the page replaces them), and engine hot-switching.

## Credits

`scripts/pcak.py`, `scripts/pcak_wf.py` and `scripts/secret_patterns.json` are from Gravitas's `plugins/pcak` (commit `dfc225c3`), by Xiaolai Li, under the ISC licence in [`scripts/LICENSE.pcak`](scripts/LICENSE.pcak). The role names and their one-line focus texts come from Gravitas's Legion 13 team preset, under the same licence.
