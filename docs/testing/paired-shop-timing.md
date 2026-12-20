# Shop input timing

The [fixed purchase-and-move fixture](../workstations/synthetic-shop-playtest.md#compare-the-next-input-across-controller-histories)
isolated controller and launcher effects. The late slowdown from a prior game
did not recur. Each condition below had three matched observations with fixed
fixture geometry, controller model/effort, helper session and settling delay.

| Comparison | Median observed result | Decision |
| --- | --- | --- |
| Fresh vs longer controller history | Frame-to-next-dispatch 3.663 s vs 3.701 s | 38 ms difference was within each group's range. |
| Focused native launcher | Map-to-dispatch 430 ms to 201 ms | 228 ms saving exceeded the 100 ms target. End-to-end remained inconclusive. |
| Paired verified preview with result | Frame-to-dispatch 8.539 s to 3.714 s | Pairing saved one controller request and exceeded the one-second target for the split-reply workflow. |
| Direct desktop parser | Map-to-dispatch 202 ms to 158 ms | 43.6 ms saving exceeded the 40 ms stage target. Frame-to-dispatch saving remained within the earlier group's range. |
| Saved preview resolver | 225.4 ms to 100.6 ms | Alternating receipt replays passed byte-for-byte. The later parser comparison separately measured 105.1 ms to 86.7 ms. |

The verified crop pairs matched saved pixels. Each successful trial recorded one
purchase and cooperative exit. A separate interrupted-run fixture retained
completed and unknown input states and recovered on the original clocks without
replaying input. An FFmpeg compression trial preserved pixels but exceeded the
output-size budget, so it was not adopted.

## Repeat the measurement

Pair verified image and result. Record purchase dispatch, frame receipt, result
and preview readiness, next map call, and next dispatch on the same Linux
monotonic clock. Link the preceding tool result and next streamed output item
on the host clock, and report the intervening authentication-to-call interval
separately. It includes unassigned controller and provider work and cannot
establish inference or input-to-photon latency. Keep original receipts, selected
conditions and per-sample data in private evidence.
