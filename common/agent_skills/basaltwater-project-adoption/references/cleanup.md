# Artifacts and cleanup

`.basaltwater/cleanup.json` tells agents which output is disposable and which
needs review. Keep the project's own cleanup tools and output paths. The
survey's `unlisted_output` names ignored directories that no rule covers. They
can hold release packages or evidence, so check their contents before writing a rule.

```json
{
  "version": 1,
  "instructions": "Follow AGENTS.md. Stop builds before cleaning.",
  "preserve": ["docs/history"],
  "rules": [
    {
      "name": "build-output",
      "paths": ["dist"],
      "strategy": "generated",
      "instructions": "npm run build recreates this directory."
    },
    {
      "name": "review-evidence",
      "paths": ["artifacts/review"],
      "strategy": "agent",
      "instructions": "Keep captures that explain a release or an open issue."
    }
  ]
}
```

| Strategy | Use for |
| --- | --- |
| `generated` | Whole directories that a build recreates and Git does not track. Basaltwater removes them. |
| `script` | A cleanup command the project owns. Add literal `preview` and `apply` arrays. |
| `agent` | Captures, logs and anything mixed. An agent proposes what to keep. |

Targets must not overlap. Keep them apart from source, original media, review
evidence and archives. A project without conventions can use `artifacts/generated`,
an ignored `artifacts/review` and an indexed, sanitized
`artifacts/archive/YYYY-MM-DD--milestone`.
[Policy fields and curation](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-cleanup.md)

```bash
basaltw agent storage project /absolute/repo --json
basaltw agent storage clean-generated /absolute/repo --rule RULE_NAME
```

The first command validates and measures. The second previews one generated
rule. Both leave files alone and accept `--policy PATH` for another file in the
project. Read a project's script before running even its preview. Removal with
`--apply` needs its own approval and a check that nothing uses the directory.
