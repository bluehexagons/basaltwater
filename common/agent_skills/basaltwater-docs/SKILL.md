---
name: basaltwater-docs
description: Find Basaltwater commands, troubleshooting steps or setup guidance across local skills and documentation when the owning guide is unclear.
metadata:
  managed-by: basaltwater
---

# Find local guidance

Follow a known procedure link directly. Otherwise run [search](scripts/search.py)
with Python 3.11+ using this skill's absolute directory on the execution host.

```text
python3 <skill-directory>/scripts/search.py "KEYWORDS"
python3 <skill-directory>/scripts/search.py "KEYWORDS" --skill NAME --json
```

Use a few distinctive words or an exact flag after `--`. Read the best
matching section and its owning skill for prerequisites and authority.
Check the platform and live command help before acting. If Python is absent,
use the provider's file search in the relevant managed bundle.

Installed search covers this catalog's managed instructions. In a Basaltwater
checkout its **source** script also accepts `--scope docs` or `--scope all`.
[Options, examples and coverage](https://github.com/bluehexagons/basaltwater/blob/main/docs/agents/agent-skills.md#search-local-guidance)
