# Review project storage

Use [project conventions](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/project-cleanup.md). Without one, consider
`artifacts/generated` for reproducible output, ignored `artifacts/review` for
private material and an indexed, sanitized `artifacts/archive/YYYY-MM-DD--milestone`
for curated history.

```bash
basaltw agent storage project /absolute/repo --json
basaltw agent storage clean-generated /absolute/repo --rule RULE_NAME
```

The first command reads policy only. Use `--policy PATH` for a project-relative
alternative. Inspect proposed argv and scripts before running anything.
The second previews a generated rule. Keep generated targets separate from
source, tracked markers, original media, sessions, review evidence and archives.
Check active use before any authorized `--apply`. Script and agent rules
follow their own review process.
