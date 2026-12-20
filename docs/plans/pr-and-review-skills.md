# Pull request, review and catch-up skills

[All four catalogs](../agents/agent-skill-catalog.md) now include
[pull requests](../../common/agent_skills/basaltwater-pull-requests/SKILL.md),
[code review](../../common/agent_skills/basaltwater-code-review/SKILL.md) and
[catch-up](../../common/agent_skills/basaltwater-catch-up/SKILL.md).
Universal skills include interface metadata and support implicit
selection. [Maintenance and validation](../agents/agent-skill-maintenance.md)

[Theo’s tstack](https://github.com/t3dotgg/tstack/tree/b4260d887cf22bd26617cdf86847138577d46414/skills)
informed the separation of authoring, watching, reviewing and resuming work.
Basaltwater groups related procedures under task descriptions, uses the live
model catalog and leaves merge, publication and cleanup authority with the
user. Repository preferences belong outside managed bundles.

## Verification and remaining qualification

The [standalone GitHub observer](../../common/agent_skills/basaltwater-pull-requests/references/monitoring.md#github-outside-t3)
ships with the PR skill. [Offline checks](../../tests/test_agent_pr_watch.py)
exercise mocked GitHub responses, private state, locking, reruns, branch
retargets, auto-merge, queue enrollment and the command line.
[Search checks](../../tests/test_agent_skill_search.py) cover temporary provider
homes, upgrades and Windows inventory fixtures. Fresh Linux Codex, Claude
Code and OpenCode catalogs exposed the new skills. Listing proves discovery
only. Antigravity required authentication in a clean account.

In one isolated trial an agent selected all three workflows from a handoff
request. It reproduced a zero-value regression, found the replacement on the
base branch and recommended retiring the stale PR while preserving a shared
issue. It left unrelated files and an unverified process alone. This tests
one scenario, not selection reliability across providers.

- Run the [native Windows suite](../workstations/windows-wsl.md#run-manual-windows-ci)
  for actual file locking and provider delivery. Verify signed-in selection
  across providers using the [behavior trials](../agents/agent-skill-maintenance.md#compare-skill-behavior).
- On an authorized disposable GitHub PR, compare the observer with the forge
  across a push, review, check rerun and base change. Check Enterprise access
  separately. Exercise T3 native watch and a read-only schedule gate with
  the intended account. Keep the PR unmerged unless explicitly authorized.
