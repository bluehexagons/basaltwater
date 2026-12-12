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

## Follow-up on native CLI startup

**BW-QT-1212-CLI** isolated a smaller cost after the controller chose its
move. Profiling one native mapping process counted 466 argparse subparsers.
Both mapping and input paid for unrelated setup imports and command trees.
The managed script now loads just the desktop tree for direct
`desktop --native map-point`, `input` and `screenshot` calls. These still use
the existing parser, batch tracking, receipt checks and desktop handler.
Root options, completion and imported entry points retain their usual route.

A used the `c4368e36` script and B used the focused startup path. The six
trials ran in the order below with the same helper, controller, runner,
geometry and 500 ms settling as above. The controller had 130–135 thousand
input tokens without compaction. Durations are milliseconds.

| ID | D→F | F→A | A→R | R→M | M→N | F→N |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A1 | 811 | 255 | 31 | 2684 | 426 | 3396 |
| B1 | 768 | 251 | 13 | 3168 | 209 | 3641 |
| B2 | 807 | 245 | 14 | 2495 | 201 | 2956 |
| A2 | 751 | 244 | 31 | 3461 | 430 | 4165 |
| A3 | 796 | 257 | 30 | 2502 | 463 | 3253 |
| B3 | 843 | 262 | 14 | 5252 | 198 | 5727 |
| A median | 796 | 255 | 31 | 2684 | 430 | 3396 |
| B median | 807 | 251 | 14 | 3168 | 201 | 3641 |

The median map-to-dispatch saving was 228 ms (53%, calculated before
rounding). It exceeded the preselected 100 ms minimum and both within-group
ranges (37 and 11 ms). Frame-to-dispatch was inconclusive. The median rose
246 ms, with large variation before mapping. On B3 the host logged 4962 ms
between its authentication marker and the next tool call. The one-second
end-to-end target remains open.

After restoring the full parser's omitted workspace default, a separate
qualification pair Q1 on `a4f5bdfe` took 198 ms from map to dispatch.
All seven pairs passed linkage and hash checks. Each task recorded one
purchase, press and release, exited cooperatively with code zero and verified
three captures.

An offline replay of the six purchase captures also tested FFmpeg settings.
Single-threaded decoding and filtering left median preview time at 113 ms.
Adding compression level 1 reduced it to 91 ms but grew the PNGs by 53%.
All decoded pixels matched. Neither variant met the 25 ms saving and 10%
maximum growth criteria, so the renderer stayed unchanged.

## Controller request and response timing

**BW-QT-1212-HOST** compared a separate viewer request (C) with a
[paired controller reply](../workstations/playtest-preparation.md#pair-the-verified-preview-with-the-result)
(P). Both used checkout `cb076d76`, the same resident helper, runner,
controller model, effort, fixture, crop and settle as above. Both resolved
the original action with `evidence records view`, compared the retained
receipt copy byte for byte and inspected identical-size crops before moving.
Input history grew from 184k to 187k tokens without compaction. Each viewer
or move response used 19 output tokens. The interleaved trials below used
one controller and one desktop session.

| ID | R→M | M→N | F→N | Auth→viewer item | Auth→move item |
| --- | ---: | ---: | ---: | ---: | ---: |
| C2 | 8066 | 205 | 8539 | 3858 | 3445 |
| P1 | 3253 | 201 | 3714 | — | 2726 |
| P2 | 3237 | 199 | 3703 | — | 2677 |
| C3 | 9336 | 213 | 9828 | 4164 | 4383 |
| C4 | 7365 | 205 | 7837 | 3691 | 2874 |
| P3 | 3405 | 206 | 3867 | — | 2839 |
| Separate median | 8066 | 205 | 8539 | 3858 | 3445 |
| Paired median | 3253 | 201 | 3714 | — | 2726 |

Pairing removed one controller request. The median frame-to-dispatch saving
of 4825 ms exceeded one second and the larger within-group range (1992 ms).
Move response times also varied. This comparison measures the cost of
splitting a reply. It does not explain a slowdown on an already paired route.

For the last two columns, match the preceding tool completion by call ID
and the next Codex stream output item by its item ID. Require exactly one
`/responses` authentication marker between them in the same thread. Report
the host-clock interval from that marker to the item in milliseconds.
Never subtract these timestamps from Linux monotonic ticks. Across nine
exchanges the tool-completion-to-auth interval was 148–169 ms. The logged
tool call followed the output item within 95 ms at millisecond precision.
The next command started 172–176 ms after the move call. The output item
is an observed host event. It cannot establish first byte, provider queue
time or inference duration. Those stages remain unassigned.

All six pairs passed the receipt audit. The presented purchase crops matched
the verified preview pixels. Each shop recorded one press, release and
purchase. Setup trial C1 stopped after a completed purchase because the
initial harness compared paths for two byte-identical receipts. It was
excluded without retrying the purchase. All seven tasks exited cooperatively
with code zero and all 20 captures verified.

### Saved preview resolution

Separately, the managed launcher now uses its desktop parser for
`desktop evidence records view` with or without `--native`. In an offline
replay of the six purchases, alternating the launch order for each receipt,
median native resolver time fell from 225.4 to 100.6 ms. The 124.7 ms saving
exceeded the 75 ms threshold and both ranges (under 8 ms). All six JSON
replies matched byte for byte. These measurements exclude image presentation
and use a separate comparison from the controller trials above.

## Desktop parser cost

**BW-QT-1212-PARSER** compared the managed launcher at `3ab6dea1` (K)
with the code committed as `e65e1df7` (N). A native mapping process built
108 subparsers at K and four at N. Direct screenshot, mapping and input
calls now skip development, session and evidence parser setup. Saved
preview resolution keeps the evidence commands. The helper, runner,
controller, paired reply, monitor, crop and settle were unchanged.

The controller compacted after the N1 move call. N2 through N3 used the
recovered history. Each condition therefore has one long-history and two
post-compaction samples. The order below is chronological. The last two
columns use the host markers defined in the first comparison.

| ID | Input tokens | D→F | F→A | A→R | R→M | M→N | F→N | Image→auth | Auth→call |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| K1 | 239321 | 830 | 251 | 13 | 3155 | 204 | 3623 | 151 | 2879 |
| N1 | 239973 | 854 | 253 | 11 | 2528 | 163 | 2954 | 159 | 2252 |
| N2 | 20597 | 839 | 247 | 11 | 2625 | 158 | 3040 | 164 | 2331 |
| K2 | 21247 | 822 | 249 | 13 | 2543 | 202 | 3007 | 163 | 2253 |
| K3 | 21777 | 762 | 249 | 13 | 2920 | 202 | 3384 | 156 | 2637 |
| N3 | 22429 | 752 | 251 | 11 | 2713 | 156 | 3130 | 166 | 2421 |
| K median | | 822 | 249 | 13 | 2920 | 202 | 3384 | 156 | 2637 |
| N median | | 839 | 251 | 11 | 2625 | 158 | 3040 | 164 | 2331 |

Median map-to-dispatch time fell 43.6 ms (22%), exceeding the preselected
40 ms threshold and the 2.2 and 7.1 ms ranges. The purchase itself showed
a similar drop from 202.3 to 156.8 ms for this stage. Median frame-to-dispatch
time fell 344 ms, within K's 616 ms range and short of one second. Most time
remains between the authentication marker and the next call. The data cannot
separate provider processing from other work in this interval.

All six pairs passed observation and hash checks. All 12 presented crops
matched the saved preview pixels. Each profile recorded one press, release
and purchase, exited cooperatively with code zero and verified three
captures. Mapping a superseded receipt returned no effect. An alternating
offline replay of the six purchase receipts reduced median native preview
resolution from 105.1 to 86.7 ms with byte-identical JSON.
