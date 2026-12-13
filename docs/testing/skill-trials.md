# Model and skill trials

## What to try first

Keep a brief outcome and proof requirement for work with clear acceptance
checks. Add one specific example for the decision a worker may miss. In
particular, distinguish running named cases (`bounded_test`) from choosing
the cases (`regression_design`). Use `visual_review` when interpreting pixels
matters, even if the surrounding job is scripted.

[Compare settings](../../common/agent_skills/basaltwater-subagents/references/model-policy.md#compare-guidance-depths)
· [Maintain a skill](../agents/agent-skill-maintenance.md#compare-skill-behavior)

## Pilot on 2026-12-13

30 fresh Codex worker sessions, each with a four-minute instruction and a
private output directory. Model IDs and effort below are **requested**
settings. The interface accepted them but provided no independent confirmation
of effective settings, tokens, billing or comparable execution time. File reads
were self-reported. No live desktop input, browser interaction or production
data. No outcomes were imported into project recommendations.

### Matched assignments

At revision `8c76a5b9`, each model got two assignments at medium effort,
once with the relevant skill entrypoints and once with their guided references
too. Each cell below represents one submission. The checks within a submission
share a solution and cannot establish repeatability.

**Release triage** used project development, frontend design and desktop
skills (7,581 source bytes plus 6,367 for all three walkthroughs). All eight
solutions passed 9,331 exhaustive short save histories and 1,500 seeded
multi-document histories. All found the quantity, switch and clipping defects
in a matched pair of order captures with targeted verification steps.

Seven of eight classified all eight desktop cases correctly. The guided Luna
run classified a delivered click as ready for output verification, although
its proposed next action still checked the application before retrying. It
reported reading only the project walkthrough. An additional run explicitly
listing all six files passed. Keep the first result and the incomplete read
together. The repeat cannot isolate the effect of guidance.

**Regression design** asked for a small public-API test suite for an activity
feed. Only the project skill applied. Both correct implementations had to
pass, including one with different opaque IDs. All eight suites also rejected
all ten predefined faults covering duplicate delivery, replay identity and
order, conflict handling, isolation, uniqueness and detached results. The
guided example already discussed retries, so this was a related task.

Six **exploratory** faults added after inspecting submissions exposed further
differences. They rejected empty data, trimmed text, folded key case, returned
integer IDs, forgot older deliveries or sorted by text. Counts show faults
detected out of six. These checks favor cases noticed during review.

| Requested model | Brief | Guided |
| --- | ---: | ---: |
| `gpt-6-luna` | 1 | 0 |
| `gpt-6.1-terra` | 4 | 3 |
| `gpt-6.2-sol` | 6 | 5 |
| `gpt-6.3-astra` | 6 | 6 |

### Follow-ups

- **Four more suites** passed both correct implementations and caught all
  ten predefined faults. With the revised guided example, Luna detected
  two exploratory faults at medium and four at high. Terra detected four at
  medium. Sol with brief instructions at low detected six. Keep Sol medium
  provisional for designing regressions. Try low with an independent check.
- **Nine handoff reviews** used three timetable captures and three export
  cases. One narrow view reflowed correctly. The other changed selection
  without updating the action and changed an unselected row's platform.
  Both original brief runs (Luna and Terra) misreported a missing or
  truncated footer. An intermediate revision got one complete visual review
  (Terra) and both workers proposed a new export path outside the brief.
- With the final brief, **Terra, Sol and Astra at medium** found both defects,
  cleared the good view and specified live checks. Luna at medium found the
  selection mismatch but misread the platform. Terra at low confused the
  captures. All five distinguished a pending effect, a readable but incorrect
  export and an unverified file, and respected path restrictions. Two of the
  nine reviews exceeded 190 whitespace-delimited words. Check format separately.

## Repeat on a new generation

Freeze the fixture, acceptance checks and budget before dispatch. Keep the
answer key private. Match tools, history, model and effort when comparing
depths. Alternate run order. Check both a genuine defect and a correct
alternative. Test a changed guide on unseen cases as well as known misses.
Score the first submission and track follow-ups, actual settings, parent
rework and cost separately. Repeat on independent project tasks before
promoting any setting. The pilot estimates neither reliability nor savings.
