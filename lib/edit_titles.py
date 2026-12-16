"""Measure uninterrupted full-opacity title time from validated edit plans."""

from __future__ import annotations


def _opaque(clip: dict) -> list[tuple[int, int]]:
    """Half-open timeline intervals. Transform interpolates between its keys."""
    start = clip["at"]
    end = start + clip["frames"]
    if "transform" not in clip:
        return [(start, end)]
    intervals = []
    left = None
    previous = start
    for key in clip["transform"]:
        at = start + key[0]
        if len(key) == 5 or key[5] == 100:
            if left is None:
                left = at
        elif left is not None:
            # Only the previous key itself is still at full opacity.
            intervals.append((left, previous + 1))
            left = None
        previous = at
    if left is not None:
        intervals.append((left, end))
    return intervals


def _groups(track: dict) -> list[list[dict]]:
    groups = []
    for clip in track["clips"]:
        if "title" not in clip:
            continue
        if groups:
            prev = groups[-1][-1]
            if prev["title"] == clip["title"] and prev["at"] + prev["frames"] == clip["at"]:
                groups[-1].append(clip)
                continue
        groups.append([clip])
    return groups


def title_holds(plan: dict) -> list[dict]:
    """Keep matching adjacent titles on the same track together across cuts."""
    rows = []
    for track in plan["tracks"]:
        for group in _groups(track):
            runs = []
            for clip in group:
                for start, end in _opaque(clip):
                    if runs and start == runs[-1][1]:
                        start, _ = runs.pop()
                    runs.append((start, end))
            first = group[0]
            at, length = None, 0
            if runs:
                at, stop = max(runs, key=lambda pair: pair[1] - pair[0])
                length = stop - at
            rows.append({"track": track["name"], "text": first["title"]["text"], "frame": first["at"],
                         "frames": sum(c["frames"] for c in group), "full_frame": at, "full_frames": length,
                         "full_seconds": round(length / plan["fps"], 3)})
    return sorted(rows, key=lambda item: item["frame"])
