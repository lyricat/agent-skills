# Messages

What the orchestrator sends to the contact, as templates. Fill in the placeholders and send the result as it is. A line whose placeholder has no value is dropped. Keep the owner's language. No secrets, tokens, machine paths or long logs; quote at most one failing line.

| Placeholder | Value |
|---|---|
| `{id}` | the task's number |
| `{project}` | the project's id |
| `{ask}` | the ask as logged, cut to a line |
| `{summary}` | what changed, one or two sentences |
| `{check}` | the check command |
| `{sha}` | a short commit hash |
| `{reason}` | why, in a sentence |
| `{gate}` | a workflow gate's name |
| `{remote}` | the remote and branch a push would go to |

### Awaiting approval

**#{id} {project}** waits for you: {ask}
{reason}
Approve it on the board, or tell me.

### Workflow at a gate

Workflow **{summary}** in {project} stopped at **{gate}** and waits for your yes.

### Shipped

**#{id} {project}** merged at `{sha}`: {summary}
Check passed: `{check}`

### Blocked

**#{id} {project}** is blocked: {reason}
It stays claimed until you say how to go on.

### Push waiting

{project} has merged work that is not pushed. Push `{remote}`?

### Stalled

**#{id} {project}** has not moved: {reason}
