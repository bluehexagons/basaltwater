# Model and skill trials

Start brief. Specify the outcome, constraints and proof. Add one example for
a known gap. Respect existing project choices. [Compare depths](../../common/agent_skills/basaltwater-subagents/references/model-policy.md#compare-guidance-depths)
· [Repeat a trial](../agents/agent-skill-maintenance.md#compare-skill-behavior)

## Basaltwater tasks on 2026-12-13

32 fresh sessions used the relevant skill at `51d60d44`, with or without its
walkthrough. Scores are **brief / guided** on preselected checks per task.
Each cell covers one submission per depth except disk tests, which had two.
Checks within a submission are related. Compare within a column only.

| Requested model at medium | Disk faults (16) | Focus review (6) | Telemetry repair (8) |
| --- | ---: | ---: | ---: |
| `gpt-6-luna` | 9 / 10 | 1 / 2 | 7 / 7 |
| `gpt-6.1-terra` | 13 / 12 | 5 / 5 | 8 / 7 |
| `gpt-6.2-sol` | 14 / 14 | 4 / 5 | 8 / 8 |
| `gpt-6.3-astra` | 14 / 14 | 5 / 5 | 7 / 8 |
| Combined | 50 / 50 (64 possible each) | 15 / 17 (24 each) | 30 / 30 (32 each) |

- **Disk tests** passed on both correct implementations. Eight seeded faults
  survived the existing tests. Brief led 26 to 24, then trailed 24 to 26
  with order reversed. All 16 missed a nonempty disk with zero bytes free.
  The [expanded suite](../../tests/test_disk_utils.py) catches all eight.
- **Publishing review** used `publishing.ts` at `4e7f824a`. Checks covered the
  account, workflow and rollout paths, scoped focus recovery, form safety and
  keyboard activation. Only two reviews explained how duplicate rollout links
  could redirect focus. Both were guided. Reviews were scored in shuffled
  order with assignments hidden. One per depth exceeded the word limit.
  Terra brief reported also reading the walkthrough. Scores retain assignment.
- **Telemetry repair** used `agent_models.py` at `4df6e899`. Checks covered
  partial history, appends, validation, arithmetic and CLI errors. All four
  misses involved overflow before scaling a representable estimate.

## Shorter documentation

Eight more sessions used the CLI at `cd6df69e` with fixed fixture history.
Each model got the subagent skill and policy guide at `51d60d44` (8,396 bytes)
and `1c907885` (5,520) separately. All identified guided Terra
as the default and brief Sol as provisional. Both versions scored 22/24.
Each had one omission of Terra's brief acceptance shortfall and one missing
explicit confirmation that the override left policy unchanged. All flagged
the unknown model and distinguished estimates from measured costs. File
hashes confirmed unchanged policy and history. The CLI now returns
[recent shortfalls](../reference/cli-agent-diagnostics.md) directly.

## Earlier pilot and limits

Across 30 pilot sessions starting at `8c76a5b9`, eight release submissions
passed the save and visual cases. One missed a desktop delivery distinction.
All eight initial regression suites caught ten planned faults. On six more
chosen **after** review, brief / guided counts in model order were 1 / 0,
4 / 3, 6 / 5 and 6 / 6. Later capture reviews exposed false clipping reports.

Workers had a four-minute instruction. Settings were requested and reads
self-reported. Effective settings, tokens, time and spend were unverified.
No live UI was exercised or trial history imported. Small samples and mixed
results support testing targeted examples before changing project defaults.
