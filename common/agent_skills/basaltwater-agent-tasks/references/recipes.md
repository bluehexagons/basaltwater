# Scheduling examples

Choose one example. Supply the authorized prompt and source directory.
Use a unique request key per creation. Reuse the original settings and
key on retry.

## A deferred check

Replace `start_at` with the intended future time (ISO with timezone or Unix
seconds). A scheduled one-off needs it. Save the exact JSON privately as
`task.json` before scheduling.

```json
{
  "title": "Check local build",
  "prompt": "Report saved build results and unresolved errors. Leave files unchanged.",
  "directory": "~/repos/project",
  "mode": "inspect",
  "interval": "once",
  "start_at": "2030-04-18T09:00:00-05:00",
  "max_runs": 1,
  "timeout_minutes": 10,
  "web_search": "disabled"
}
```

```bash
basaltw agent tasks create task.json --schedule --request-key project-check-1 --json
```

For external signals use `interval: "event"`, activate and notify with a
delivery key. Timed repeats use elapsed intervals.

## A bounded goal handed off from T3

Pass only settings in the CLI input. Activation and request key belong
outside the settings object.

```json
{
  "title": "Repair project checks",
  "prompt": "Fix the import failure and test the repair. Preserve unrelated edits. Leave changes for review.",
  "initial_checkpoint": "Reproduced with an empty archive. No edits yet. Trace the import path.",
  "directory": "~/repos/project",
  "mode": "workspace",
  "workspace": "worktree",
  "persistence": "checkpoint",
  "interval": "once",
  "continue_until_done": true,
  "completion_criteria": "Record passing project checks including an empty archive regression.",
  "continuation_minutes": 5,
  "max_runs": 6,
  "timeout_minutes": 30,
  "failure_limit": 2,
  "temporary_files": true,
  "network": false,
  "web_search": "disabled",
  "writable_directories": []
}
```

Blocked runs count toward failure pausing. Changing limits keeps prior
usage. Inspect [receipts](scheduling.md#follow-progress) before resuming.
