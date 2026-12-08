---
name: campaign-overview
description: Keep the local Web Console task overview current.
roles: lead
---

# Campaign overview

Update `shared/plan.json` when task assignments or campaign status change. Use this format.

```json
{
  "goal": {"title": "Short goal", "line": "What the campaign checks"},
  "tasks": {"worker-name": "Current assignment"},
  "threads": [{"id": "demo", "title": "Demo", "goal": "Check the example", "tasks": ["worker-name"]}]
}
```

Use one to six threads. List the actual worker names and record verification separately from planned work.
