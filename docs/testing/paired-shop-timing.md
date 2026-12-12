# Paired shop timing, 12 December 2026

**BW-QT-1212** used the [fixed purchase and move](../workstations/synthetic-shop-playtest.md#compare-the-next-input-across-controller-histories).
The late slowdown did not recur. Fresh and longer histories differed by
38 ms in median frame-to-next-dispatch time, within their 511 and 263 ms
ranges. No native performance change or one-second improvement claim follows.

## Reproduction

The checkout CLI reported 2.0.0rc6. CLI and Qt fixture code were identical
to `8a6e2405` throughout. Checkout heads were `8a6e2405` (S), `d3a76f1d`
(recovery and F) and `1befc16f` (L). The resident Wayland helper reported
2.0.0rc6 at `1e97895b`. The compact runner and offline audit used `7399726`.
T3 Code 0.1.16 hosted Codex 0.177.3 with GPT-6.3 Astra, medium effort.
Each tool reply paired the outcome with a 403 × 226 crop at (323, 237)
from the 1050 × 700 preview of a 2256 × 1504 monitor. Preview points were
(612, 328) for purchase and (500, 380) for neutral movement, both with
500 ms settling. Reinspect placement on a new desktop.

S was the original controller after setup. Between S and L it reviewed
timing and recovery code, ran an interruption drill, edited tests and
documentation and ran checks. F used a fresh controller in the same
desktop session just before L. S1 and L1 launches were 7 min 21 s apart.
No compaction occurred. Input tokens are for the response selecting the
move. History size relative to the original late match is unknown. This
fixture did not recreate the match decisions or its controller model.

## Measurements

All durations are milliseconds, rounded independently. The first six timing
columns use one Linux monotonic clock. D is purchase dispatch, F frame
receipt, A capture result ready, R runner preview ready, M next map call
and N next dispatch. R precedes runner return. The last two columns use
the host clock separately.

| ID | Input tokens | D→F | F→A | A→R | R→M | M→N | F→N | Image→auth | Auth→call |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| S1 | 36920 | 807 | 243 | 31 | 3452 | 433 | 4159 | 162 | 3157 |
| S2 | 37839 | 765 | 283 | 39 | 4670 | 434 | 5425 | 161 | 4380 |
| S3 | 38581 | 837 | 251 | 28 | 3369 | 428 | 4076 | 147 | 3100 |
| Early median | | 807 | 251 | 31 | 3452 | 433 | 4159 | 161 | 3157 |
| F1 | 18342 | 859 | 241 | 30 | 2964 | 428 | 3663 | 146 | 2693 |
| F2 | 19101 | 822 | 248 | 33 | 2458 | 424 | 3163 | 138 | 2197 |
| F3 | 19743 | 783 | 250 | 31 | 2962 | 432 | 3674 | 143 | 2702 |
| Fresh median | | 822 | 248 | 31 | 2962 | 428 | 3663 | 143 | 2693 |
| L1 | 78450 | 815 | 246 | 32 | 2960 | 463 | 3701 | 162 | 2687 |
| L2 | 79310 | 833 | 248 | 32 | 2923 | 441 | 3644 | 154 | 2641 |
| L3 | 80050 | 823 | 263 | 31 | 3157 | 455 | 3907 | 166 | 2876 |
| Longer median | | 823 | 248 | 32 | 2960 | 455 | 3701 | 162 | 2687 |

Host call IDs linked tool completion to the recorded result containing
the image, within 1 ms at log precision. The next `/responses` authentication
marker preceded the next tool call by about 2.7 s in both F and L. This
span includes unassigned controller and provider work. Exact runner process
return, host receipt, attachment readiness, wire send, provider receipt and
inference boundaries remain unknown. Keep R→M intact. If the slowdown recurs,
the host owner can use these sample IDs to compare request send and first
response events against the image and call markers on the same clock.

## Qualification

All nine pairs passed observation linkage and SHA-256 checks. The controller's
purchase and move images matched the corresponding preview crops pixel for
pixel. Each fresh profile recorded one press, release and purchase, leaving
two coins and one relic.

**BW-QT-1212-R** used a separate profile. Reporting viewer refusal preserved
the completed action and matching capture. After simulated worker loss, a
fresh shop view and unchanged scene serial confirmed the turn. Mapping the
superseded receipt failed with no effect. The new view supported one move.
For the second interruption the ledger recorded unknown delivery for that
move while retaining the prior purchase receipt. A fixture scene change and
fresh capture invalidated the old anchor. The retained move result resolved
delivery afterward. The same run, match, start and hard limit survived both
interruptions. The recorder showed two inputs total and no resend.

All ten tasks exited cooperatively with code zero. Recorders verified 32 of
32 captures with zero uncertain events. The shared helper retained enabled
control and a saved grant.
