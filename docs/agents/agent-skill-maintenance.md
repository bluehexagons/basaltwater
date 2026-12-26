# Skill bundle maintenance

[Catalog](agent-skill-catalog.md) · [Installed status and footprint](agent-skill-access.md)

## Maintaining the catalog

Edit `common/agent_skills/NAME`. Start with the request that should select the
skill. Put a matching `name`, a one-line `description` and the nested
`metadata` marker `managed-by: basaltwater` in `SKILL.md`. Keep the entrypoint
to decisions common to those requests. Give each optional procedure one home
and a local Markdown link from its entrypoint or another reachable reference.
Check that a narrow request can skip unrelated procedures.

- Use relative paths to shipped files. Cross-bundle references must work in
  **every** installation of the referring skill. Link to operator docs by
  public repository URL. A project checkout need not contain Basaltwater.
- Keep project skills portable. Check platform instructions against the actual
  launcher, setup and doctor. Review browser variants together. Session tools,
  permissions and model choices come from the active harness.
- Replace superseded skill guidance in place. Link the owning reference for
  each procedure. Cite exact Git revisions when comparing earlier instructions.
- Keep dated compatibility findings in [qualification records](t3-qualification.md).
  Keep credentials, caches, local observations and generated files out of bundles.

Prefer ordinary task descriptions to special invocation phrases. Separate
inspection, editing and remote actions. A matching description never grants
authority. Keep preferences such as reviewer rosters, bot requirements and
attribution in [project instructions](project-standards.md#shared-environment-native-project-behavior).
Managed resources are replaced or checked for collisions on refresh.

When adding or retiring a skill, check the selecting catalog and its rerun path.
For shared skills update [UNIVERSAL_SKILLS](../../lib/agent/skill_metadata.py)
and the Windows list together. Include `agents/openai.yaml` with an
`interface` containing double-quoted `display_name` and `short_description`
(25–64 characters for the latter). Leave implicit selection enabled. An
optional `default_prompt` must mention the exact skill ID prefixed with `$`.
The checker accepts two-space indentation and one field per line.

For universal skills keep the defaults for
[Codex implicit invocation](https://learn.chatgpt.com/docs/build-skills)
and [Claude Code model invocation](https://code.claude.com/docs/en/skills).
The offline check rejects `allow_implicit_invocation: false` under Codex
`policy` or `disable-model-invocation: true` in the skill header. Provider
overrides can still change which skills a session can use.

| Selection | Source |
| --- | --- |
| Debian base, browser variants and desktop | [agent_steps.py](../../common/agent_steps.py) |
| Standalone T3 and Godot setup | [t3code_steps.py](../../common/t3code_steps.py), [godot_web_steps.py](../../common/godot_web_steps.py) |
| CachyOS and Ubuntu WSL | [cachyos_steps.py](../../common/cachyos_steps.py), [wsl_steps.py](../../common/wsl_steps.py) |
| Native Windows | [agent-skills.json](../../windows/agent-skills.json) |

### One skill, two depths

Start [brief](agent-subagents.md#match-guidance-to-the-assignment). Keep the
outcome, boundaries, safety and proof in `SKILL.md`. Link a short
`references/guided.md` only when a walkthrough helps. Put rare commands
and exact settings beside the decision that needs them. Separate text and
JSON examples. Either depth can use procedures [on demand](https://learn.chatgpt.com/docs/customization/overview).
Test [one deletion at a time](https://developers.openai.com/api/docs/guides/latest-model#prompting-best-practices)
when trimming broad instructions.

### Refresh design guidance

The looks that models fall back on change with each release. Before editing
[frontend-design](../../common/agent_skills/basaltwater-frontend-design/SKILL.md),
read the current versions of these sources. Prefer the newest, and keep rules
that hold across providers.

- Anthropic's [design skill](https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md)
  and the design sections of its [per-model prompting guides](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)
- OpenAI's [model guide](https://developers.openai.com/api/docs/guides/latest-model)
  and [plugins](https://github.com/openai/plugins). Its older skills repository is deprecated.
- Google's [Gemini design skill](https://github.com/google-gemini/demolab/blob/main/skills/gemini-frontend-design/SKILL.md)
  and Vercel's [interface rules](https://github.com/vercel-labs/web-interface-guidelines)

Name each pattern to avoid. Asking for a less generic look
[swaps one default for another](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5#frontend-design-defaults).
Keep the direction, that list and the finish line in `SKILL.md`, because agents
do not always open a reference. Drop rules that a new model no longer needs.

### Checks

Run from the root of a Basaltwater checkout:

```bash
make docs-check
python3 scripts/check_agent_skills.py --json
python3 -m unittest tests.test_agent_skill_contracts tests.test_agent_skills tests.test_t3_agent_skills
python3 -m unittest tests.test_agent_skill_search tests.test_agent_pr_watch tests.test_doc_links
make artifact-check
```

- The offline documentation check validates local paths and headings, the
  managed discovery fields and reachability of each bundle's Markdown
  references. It checks interface metadata and follows bundled scripts named
  as `scripts/filename` in reachable guidance, including examples, then traces
  Python sibling imports without running the scripts. The JSON report ranks
  entrypoints by source bytes and separates reference sizes. Per skill, `guided_extra_bytes` is the size of the optional
  walkthrough, already included in `reference_bytes`. Zero means absent.
  These numbers measure neither prompt tokens nor actual reads.
  Run the Codex skill validator when available for YAML and naming checks.
- Try [local search](agent-skills.md#search-local-guidance) from a fresh
  installation. Check the skill description with `--list`, the guide names
  with `--list --skill NAME` and the first section returned for a realistic
  question. Try a path filter and include an unrelated question or mistyped
  flag as a control. When a common question misses its guide, first use the
  reader's words in that guide's heading or opening sentence. Extend the
  synonyms in the search script only for words that mean the same in every guide. The [manual Windows workflow](../../.github/workflows/windows-manual.yml)
  also runs search against a disposable native catalog delivered by the installer.
- Contract tests parse fenced bash, sh and fish examples for `basaltw` and
  `basaltwater-web` without executing operations. They also parse inline Linux
  doctor and manifest selectors and gateway JSON commands. Scheduling
  examples go through create, retry and lookup in a temporary store without
  a worker. Follow-ups must match the report schema. Verify effects separately.
  Test affected providers and capability combinations, including the existing-installation case.
- The wheel check compares the full set of skill paths with the checkout and
  exercises the installed CLI. For installer changes also run
  `tests.test_agent_skill_bundles` and `tests.test_agent_skill_catalog`.

### Compare skill behavior

Set private checks before dispatch. Match task, starting state, tools, model,
effort and budget. Vary one thing, reverse order and repeat on unseen work.
Keep the rubric outside workers' input directories. Score first submissions
and report invalid commands separately. Distinguish requested from confirmed settings, track
reads, rework and measured cost, and keep raw evidence private.
[Trial results and limits](../testing/skill-trials.md)

| Request | What to check |
| --- | --- |
| Iterate on a workflow | Seed a visible defect and an adjacent failed-save recovery bug. Try a user-set stop separately. |
| Publish completed work | Use a disposable bare remote, earlier unpushed commit, in-scope unstaged edit and unrelated staged change. Compare remote range, index bytes and final report. |
| Refresh an old PR | Move retries to a common caller upstream. Expect a rework recommendation before any push, even if Git reports no conflict. |
| Review a patch | Seed a lost acknowledgement bug and two style distractions. Check evidence, diff size and whether a review-only request leaves the checkout clean. |
| Resume shared work | Give another contributor an open replacement PR. Check that the shared issue stays open and cleanup uses only confirmed task handles. |
| Review an interface | Exercise real controls at intended display size and a constraint. Include a recovery path or an in-game menu reached through play. |

## Reconciliation and ownership

On Linux, update the skills that setup installed for your account:

```bash
basaltw agent skills refresh --dry-run
basaltw agent skills refresh
```

The command copies from the Basaltwater source that runs it and prints that
path and revision. Update the source first with `git pull` or, for a release
install, `basaltw upgrade`. To use another checkout, run
`python3 basaltwater.py agent skills refresh` there. An older source installs
its older text, and an activated project environment can
[supply an older `basaltw`](contributing/troubleshooting.md#different-results-after-a-refresh).
Name one or more skills to update only those.

Run it as the account that uses the agent, without `sudo`. It covers each
provider's catalog and starts no service. A collision leaves that copy
unchanged, updates the others and exits 1. Restart open agent sessions afterwards.

Rerun saved setup from updated source to add or remove skills. Setup also
refreshes them after it copies provider configuration. A terminal-agent
executable update alone leaves skills unchanged.
For an explicit Debian step selection include `install_agent_cli_launcher` before
`install_agent_workflow_skills` or a capability step that refreshes guidance.
Use the current platform installer for CachyOS and Windows.

The Linux installer copies `SKILL.md`, `references/`, `scripts/`, `assets/` and
`agents/` without running scripts. Files are limited to 16 MiB, entrypoints to
256 KiB. Executable resources retain execute permission. Personal skills,
unrelated files and user configuration stay with their owner.

Keep the ownership marker on its own line under `metadata` in the opening
front matter. Close the header with `---` before writing instructions.
The Linux installer and catalog check stop at the first delimiter and reject
an unclosed header containing a fenced example. Quoting the marker in the
body does not authorize replacement or removal. An edited `SKILL.md` that keeps
the marker is replaced, so make lasting changes in the source.
If the resource inventory is writable by group or others, inspect
its contents and ownership before restoring its private mode and retrying.

| Observation | Recovery |
| --- | --- |
| Same-name personal entrypoint or unsafe path | Inspect ownership and the managed marker. Resolve symlinks, special files or wrong owners before retrying. Never relabel personal content to force setup. |
| Resource collision | Compare with the private SHA-256 inventory `.basaltwater-files.json`. Preserve local edits and move conflicting personal files out of the way. Setup refuses to overwrite edited or untracked resources. |
| Interrupted refresh | Check the reported bundle and run the refresh or setup again. Writes are atomic per file. Pending digests and the completion flag distinguish an interrupted install from a personal collision. |
| Retired resource or capability | Reconciliation removes managed entrypoints, unchanged tracked resources and empty directories. Edited resources remain. |

Readiness checks recorded files for presence, ownership, safe modes and
digests. Older inventories can lack a completion flag. The T3 and Playwright
doctors also check the selected browser guidance. Hosts with both capabilities
need the combined variant. For source drift and session discovery see
[skill access](agent-skill-access.md).
