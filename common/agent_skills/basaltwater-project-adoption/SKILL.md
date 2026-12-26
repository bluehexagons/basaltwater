---
name: basaltwater-project-adoption
description: Adopt or audit Basaltwater in a repository, including agent instructions, builds, CI, recipes, T3 actions, publishing plans and cleanup policy.
metadata:
  managed-by: basaltwater
---

# Project adoption

Set up a repository for Basaltwater, or check one that uses it for drift.
Read the project's instructions, then survey the checkout:

```bash
basaltw manifest survey --json
```

The survey reads files and changes nothing. Each entry in `items` has a
`status`. Its `findings` report a file that is broken, ignored by Git or out
of step with the project's scripts. `next_argv`, where present, is the command
to run next. If `survey` is unknown, `basaltw` is older than this skill. Report
that and suggest `basaltw upgrade`.

## Choose the changes

For a specific request, work on that item. For a general one, fix findings
first, then add only the files whose `add_when` is true of this project. Say
which you left out and why. A small project may need nothing beyond `AGENTS.md`.

| Item | Procedure |
| --- | --- |
| `instructions`, `recipes`, `t3`, `node` | [Project files](references/project-files.md) |
| `build` | [Build and CI](references/build-ci.md) |
| `publishing` | [Testing and Default releases](references/publishing.md) |
| `cleanup` | [Artifacts and cleanup](references/cleanup.md) |

- Commands, pins and checks belong to the project and must work without
  Basaltwater. Point the new files at existing commands. Keep working CI,
  tools and output paths.
- Previews, worktrees, private notes and scheduled tasks are host features.
  They need no project file. Use the installed skill for each and add a line to
  `AGENTS.md` only for a step particular to this project.
- Keep private hosts, routes, accounts and evidence out of Git.
  [Standards](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-standards.md)
- A file in the repository grants no authority to deploy, upload, publish or delete.

## Finish

1. Run the survey again. Fix each finding or explain why it stays.
2. Run every native command that a new file names, then review the diff.
3. When commits are authorized, commit the files. `git` should read `tracked`,
   because workers and new worktrees use committed files only.
4. Report what a local check cannot show, such as the remote worker,
   deployment, storefront and other platforms.
