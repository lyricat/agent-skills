# Sample prompt: the work job

A scheduled job in which the agent takes one open task of a project and carries it through: claim in a worktree, build, audit, verify, merge, report. Use it only if you want logged tasks worked without asking each time. The owner's gates still hold: a run never pushes, deploys or spends.

Before using it:

- The project is registered (`python3 "$PCAK" project list`) and its tasks have a check command. A task without one stops at `AWAITING_APPROVAL` and waits for you.
- Give the job a way to reach you, or read its topic.
- One job per project. A run works one task; the kernel's claim keeps two runs off the same task.

## The prompt

```
Run one Legion 13 work run with $legion-13:legion-13.
RUN: work
PROJECT: <project id>
CONTACT: <who to tell, and how: tg:@name, slack:#channel, or leave the line out>
```
