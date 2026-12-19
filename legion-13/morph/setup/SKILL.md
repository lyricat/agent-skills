---
name: setup
description: >-
  Set up Legion 13 on Mister Morph, or bring an existing Gravitas Legion 13 workspace over. Use when the person asks to set up, install, initialise or migrate Legion 13 or PCAK, to register a project in the ledger, or when the ledger does not exist yet and they ask to work the Legion 13 way. Not for working a task: that is the legion-13 skill.
---

# Setting up Legion 13

Do the steps in order and tell the person what each one found. Change only what a step names. Nothing here pushes, merges or deletes.

`python3 "$PCAK"` is the kernel and `$PCAK_HOME` its folder (the plugin's "Ledger folder" setting, `~/.config/pcak` by default).

## 1. What the machine has

```bash
python3 --version && git --version
ls "${PCAK_HOME:-$HOME/.config/pcak}" 2>/dev/null
```

Python 3.9 or later and git are required. The kernel needs nothing else.

## 2. The ledger

- **`pcak.db` is there** (the person used Legion 13 before, usually with Gravitas): keep it. `python3 "$PCAK" doctor`, then `python3 "$PCAK" project list` and `python3 "$PCAK" inbox`. Report what `doctor` flags and do not repair anything it did not ask you to. Go on with `references/migrate-from-gravitas.md` in this plugin's folder.
- **It is not there**: `python3 "$PCAK" init`. It creates the folder, the database and the `ops` project for chores that are not code.

## 3. Projects

A project is a repository the team works on. Register only what the person names:

```bash
python3 "$PCAK" project add <id> <absolute path> --branch <default branch>
```

`<id>` is short and lower-case (`shop-api`). The path must be a folder you are allowed to work in; if it is not one of your workspaces, ask the person to add it as one first. Check the default branch with `git -C <path> symbolic-ref --short HEAD` instead of assuming `main`.

## 4. The roster

The six roles are the plugin's `agents/` files. Mister Morph offers them as the role set **legion-13** (id `plugin:legion-13`). Putting helpers on it is the person's choice, made once:

- Console, **Persona** page, **Names and roles** panel: pick **legion-13** for the sub-agents and coders, for the avatars (Solo work threads), or both.

Tell them what the set does: each helper then takes one of the six roles, and the read-only roles hold by rule for sub-agents (Octavian gets `read_file` only, Atia `read_file` and `bash`; neither can be handed to a coding CLI).

If the set is not listed there, this Mister Morph does not read plugin agents yet (`"$MISTERMORPH_BIN" plugins validate --help` fails). Then the person creates a role set by hand from `references/role-set.yaml`: one role per entry, with its name, its "use when" line and its prompt.

This step is optional: without a role set, the legion-13 skill puts each role's focus into the helper's task text.

## 5. Keeping the ledger moving

While conversations are active, the plugin sweeps the ledger by itself every two minutes. For the hours when nobody talks to the agent, offer the plugin's **sweep** job (every 30 minutes), and, only if the person wants open tasks worked without being asked, its **work** job. Add a job only when they say yes, and ask who it should tell:

```bash
"$MISTERMORPH_BIN" plugins jobs                                   # what is offered, what is added
"$MISTERMORPH_BIN" plugins jobs add legion-13 sweep --chat-id <contact>
"$MISTERMORPH_BIN" plugins jobs add legion-13 work                # added switched off
```

Leave `--chat-id` out to keep the reports in the Console. The work job is added switched off: put the project's id in its prompt (`PROJECT:`), one job per project, then switch it on. If `plugins jobs` is not a command of this Mister Morph, create the jobs with `job_manage` from `references/sweep-cron.md` and `references/work-cron.md`.

## 6. The gate

Tell the person what is on, in one or two sentences: in a registered project the agent's shell refuses `git merge` into the default branch outside the kernel. In **Settings › Plugins › legion-13** they can also have `git push` refused until they said yes ("Merge and push"), or turn the gate off.

## 7. Check

```bash
python3 "$PCAK" doctor
python3 "$LEGION13" state
```

End with what is registered and what waits, and the block that opens the board:

````
```canvas
plugin=legion-13
```
````
