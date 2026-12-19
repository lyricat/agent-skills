# Sample prompt: the sweep job

A scheduled job that keeps the ledger honest while nobody is talking to the agent. It reaps claims whose worker died, advances running workflows, and tells you once about what waits for you: a task awaiting approval, a workflow stopped at a gate, a task that stalled. It works no task.

Gravitas ran this sweep inside its daemon every two minutes. Under Mister Morph the plugin does the same whenever a conversation is active, with no model involved. This job covers the idle hours, and each run of it is a model run, so schedule it every 30 minutes or so, not every two.

## The prompt

The prompt holds only the run's inputs. What the run does is in the skill.

```
Run one Legion 13 sweep with $legion-13:legion-13.
RUN: sweep
CONTACT: <who to tell, and how: tg:@name, slack:#channel, or leave the line out>
```

Without `CONTACT`, the report stays in the job's own topic.
