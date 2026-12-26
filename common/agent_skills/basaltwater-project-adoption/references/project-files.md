# Project files

Each file is optional and works alone. The examples pass the survey in a
project that has the scripts they name.

## Write agent instructions

Keep `AGENTS.md` to local rules and links. Document each command once, in the
README or contributor guide. Put longer integration notes in a page such as
`docs/basaltwater.md`.

```markdown
Run `npm run check:ci` before committing. [Contributor guide](CONTRIBUTING.md)

Basaltwater is optional. [Integration notes](docs/basaltwater.md) cover CI and
previews. Where it is installed, run `basaltw manifest survey` after changing a
script that `basaltwater.json`, `t3.json` or `basaltwater-agent.json` names.
```

- For a web app or game, say how to [refresh and verify its preview](../../basaltwater-project-development/SKILL.md#keep-development-previews-current).
  Name the site and leave its private address out.
- Claude Code skips `AGENTS.md` when a `CLAUDE.md` exists. Add a line with
  `@AGENTS.md` there. A Markdown link does not load the file.

## Declare recipes

`basaltwater-agent.json` at the Git root tells agents about checks, tools and
output that the project's scripts leave unclear, such as a check that needs a
GPU. Leave out plain copies of package scripts.

```json
{
  "version": 1,
  "required_tools": ["node", "npm"],
  "recipes": {
    "check": {
      "description": "Full gate. Takes about two minutes and needs npm ci first.",
      "argv": ["npm", "run", "check:ci"],
      "requires": ["node", "npm"]
    }
  },
  "artifact_directories": ["dist"]
}
```

`argv` is literal, without shell expansion. `directory` selects a
subdirectory. Unknown fields are rejected. [Branch deployments, playtests,
visual checks and limits](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-environment.md#declare-project-workflows)

## Share T3 actions

`t3.json` adds buttons to T3 Code and can prepare new worktrees. Keep each
action to one native command.

```json
{
  "$schema": "https://t3.codes/schema/t3.json",
  "scripts": [
    {"name": "Install dependencies", "command": "npm ci", "runOnWorktreeCreate": true, "async": false},
    {"name": "Check project", "command": "npm run check:ci"}
  ]
}
```

Use `async: false` when the first turn needs the result.
[Worktrees, sparse checkouts and action lifecycle](../../basaltwater-project-development/references/t3-workflows.md#project-commands-and-worktree-setup)

## Keep private state out of Git

Publishing writes private records to `.basaltwater/`, and generated Go builds
put their binary there. Git cannot restore a file inside an ignored directory,
so ignore the contents and list the reviewed files.

```gitignore
/.basaltwater/*
!/.basaltwater/cleanup.json
!/.basaltwater/publishing.json
```

## Pin Node

Put one version in `.node-version` or `.nvmrc`. Match the version that CI
tests and `engines` in `package.json`. The survey reports a pin that
`basaltw node` does not support. `basaltw node status --json` shows the
runtime this machine selects.
