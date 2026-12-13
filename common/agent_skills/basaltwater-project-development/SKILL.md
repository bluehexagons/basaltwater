---
name: basaltwater-project-development
description: Choose an architecture or stack, implement and verify changes, iterate and refresh development previews.
metadata:
  managed-by: basaltwater
---

# Project development

Follow applicable project instructions, including full-file rules. Inspect
callers, tests and configuration. Preserve unrelated work. The active session
governs tools, browser use and delegation.

## Work and verify

- Identify an observable outcome. Check it through the affected workflow,
  run native project checks and review the diff for scope and secrets.
- Retain job handles. Prefer completion notifications or space out polls.
  Reconcile effects before retrying. Keep logs private and recover missing
  output with [bounded reads](references/tool-output.md#capture-and-inspect).
- Report changes, evidence and gaps. Before handoff or context loss,
  [checkpoint](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/handoffs.md)
  the revision, dirty state, open jobs and next action. Keep private details
  and raw evidence outside Git.
- Replace superseded instructions and checkpoint state in place. Link the
  owning evidence and cite exact Git revisions for prior versions or
  comparison conditions.

For guided work or a first unfamiliar change, use the [worked example](references/guided.md).
For a new system or redesign, review [architecture and stack choices](references/architecture.md).

## Iterate on the outcome

For iteration requests, sample representative workflows, fix and verify
material findings, then check adjacent paths and alternative causes. Revisit
the brief. Continue until a fresh pass finds no useful in-scope change, a
user limit is reached or a concrete blocker prevents further progress.
Report coverage and the stopping reason. Respect review and planning scopes.

## Keep development previews current

For web apps, sites and browser games, check for an authorized preview of this
checkout. Distinguish a live server, forward and copied snapshot even when
names match. Follow project commands to check hot reload, rebuild and restart,
or republish the same development snapshot. Keep its access settings and
leave it running. Verify a changed resource at the exact route.

Use `basaltwater-web-gateway` for managed routes. Loopback works on the VM or
through [T3 preview](references/collaborative-preview.md). For another device,
share the verified managed HTTPS URL including the review path. Report refresh
failures or missing access. Create exposure or deploy to production only within
the requested scope.

## Publish authorized work

Reconcile the full request with local commits, index and working tree, including
earlier passes. Review the entire staged diff. Isolate mixed hunks or use
`git commit --only -- PATH ...` for whole paths to preserve unrelated staging.
Verify the resulting patch. Before pushing, review the outgoing range against
the current remote branch. Verify remote inclusion after pushing, recheck local
state and account for any requested work still local.

## Bound optimization work

Set a baseline, quality gates, minimum useful benefit and finite
[experiment budget](references/optimization.md).

## Specialist procedures

| Need | Open |
| --- | --- |
| Project setup, UI design or authorized delegation | The corresponding project-adoption, frontend-design or subagents skill |
| Shared decisions, todos or secret-file references on managed Linux | [Account-local project memory](references/project-memory.md) |
| Disposable test environment | [Rootless Podman](references/containers.md) or [Electron by platform](references/electron-testing.md) |
| T3 | [Connection and skills](references/t3-workflows.md#establish-the-execution-environment), [project actions](references/t3-workflows.md#project-commands-and-worktree-setup), [issue to PR](references/t3-issue-to-pr.md) or [visual replies](references/t3-visual-replies.md) |
