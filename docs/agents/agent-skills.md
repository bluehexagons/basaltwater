# Managed agent workflow skills

[Find a skill by task and platform](agent-skill-catalog.md). For routine edits
start with the [project workflow](../../common/agent_skills/basaltwater-project-development/SKILL.md).

Describe the outcome in your own words. “What’s left on this branch?” can
lead to [catch-up](../../common/agent_skills/basaltwater-catch-up/SKILL.md).
“Review the retry fix” calls for [code review](../../common/agent_skills/basaltwater-code-review/SKILL.md).
“Watch this PR until it’s ready” uses [PR monitoring](../../common/agent_skills/basaltwater-pull-requests/references/monitoring.md).
No special syntax is required. An explicit selection can help diagnose a
missing skill or disambiguate overlapping descriptions.

## Search local guidance

For a known task follow the skill's links. If the owner is unclear, the
[docs skill](../../common/agent_skills/basaltwater-docs/SKILL.md) ranks matching
sections by keyword coverage, rarity, headings, file names and terms appearing
together on a line. Long sections rank lower when they only mention a term
in passing. Ask in ordinary words. Word forms match each other and common
synonyms such as “disk” and “storage” add a weaker match.
Open the returned path at the given lines and check the owning skill for
prerequisites. Each hit's `partial` and `missing_terms` show whether its section,
heading ancestry and path contain the words you asked for. A hit through a
synonym still lists your word as missing. A focused partial
hit can rank above a broad match. Shorten the query or narrow by path when
results span platforms. Flags like `--installation-context` must occur exactly,
including case. Put them after `--`.

From a Basaltwater checkout, search the skill sources, operator docs or both.

```bash
python3 common/agent_skills/basaltwater-docs/scripts/search.py "review threads"
python3 common/agent_skills/basaltwater-docs/scripts/search.py --scope docs "OpenCode override"
python3 common/agent_skills/basaltwater-docs/scripts/search.py --scope docs --path docs/workstations "Windows process audio"
python3 common/agent_skills/basaltwater-docs/scripts/search.py --scope all --json -- --installation-context
```

From any project, use the provider's installed copy on the execution host.
For example, with the default Codex or OpenCode catalog on Linux or WSL

```bash
python3 ~/.agents/skills/basaltwater-docs/scripts/search.py --list
python3 ~/.agents/skills/basaltwater-docs/scripts/search.py --list --skill project-development
python3 ~/.agents/skills/basaltwater-docs/scripts/search.py "restart stale session"
```

On native Windows, first verify Python 3.11+ with `python --version` in the
provider terminal. If a Store alias shadows it, use the full path to an existing
interpreter. For Codex or OpenCode in PowerShell

```powershell
$search = Join-Path $env:USERPROFILE '.agents\skills\basaltwater-docs\scripts\search.py'
python $search --list
python $search --path 'basaltwater-windows-workspace\references' 'process audio'
```

Use [the provider's actual catalog](agent-skill-access.md) for Claude Code
or Antigravity. Run the Linux commands inside Ubuntu when the provider uses WSL.
The installed script searches only managed entrypoints and
recorded Markdown references in that catalog. No checkout, service, network
or persistent index is required. Each query indexes the current files in
memory. A checkout can include procedures for other platforms and plans
for future work. Check capabilities and the active version separately.

- `--scope skills` is the default. Narrow it with `--skill` and a short or full ID.
  With no keywords, use `--list` for task descriptions or `--list --skill NAME`
  for one bundle's files and a preview of their headings.
- Use the checkout's script for `--scope docs` (root README and AGENTS,
  Markdown in `docs/` and guides in `web/config/`) or `--scope all` to include skills.
- `--path` accepts one relative filename or directory with `/` or `\`.
  Resolve it from the checkout root when running the source script and from
  the catalog's `skills` directory when running an installed copy. With
  `--list`, a path can select individual guides as well as skill entrypoints.
- `--limit` defaults to five (1–20). With `--json` read `items[].path`,
  one-based inclusive `line` and `end_line`, `heading` and a short `excerpt`.
  Search hits include `match_line` for the excerpt. Read `entrypoint` for the owning
  skill's constraints (null for repository docs).
  Repeat the query with `--offset` set to `next_offset` until null.
- `coverage_complete: false` means a source was skipped, for example after
  interrupted delivery, a changed digest or an installed Linux file with a
  different owner or write access for group or others. Check
  [installation status](agent-skill-access.md).
  Older Linux inventories without a completion flag can still supply recorded
  references. Personal additions without inventories are outside the search.
  Exit 0 includes an empty match list, 1 means unavailable sources and
  2 means invalid input.

## Access from different sessions

Check the [provider account and loaded session](agent-skill-access.md) on the
[selected connection](../../common/agent_skills/basaltwater-project-development/references/t3-workflows.md#establish-the-execution-environment).

- Linux and WSL — `basaltw agent manifest . --capability skills --json` compares with the invoked source.
- Windows — `basaltw doctor --skills --json` compares with saved setup.
- Refresh — on Linux, [`basaltw agent skills refresh`](agent-skill-maintenance.md#reconciliation-and-ownership). On Windows, `basaltw refresh`.
- Author or package a skill — [maintain and test the catalog](agent-skill-maintenance.md).
