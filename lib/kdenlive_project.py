"""Build one editable Kdenlive 1.1 sequence from validated, frame-based cuts."""

from __future__ import annotations

import time
import uuid
import xml.etree.ElementTree as ET


def _props(node: ET.Element, fields: dict) -> None:
    for key, value in fields.items():
        ET.SubElement(node, "property", name=key).text = str(value)


def _chain(root: ET.Element, media: dict, name: str, kind: str = "") -> None:
    node = ET.SubElement(root, "chain", id=name, out=str(media["frames"] - 1))
    _props(node, {"resource": media["source"], "mlt_service": "avformat",
                  "kdenlive:id": media["id"], "kdenlive:folderid": -1,
                  "kdenlive:clipname": media["name"], "length": media["frames"]})
    if kind:
        # Separate producers let two tracks use the same file at different offsets.
        other = "audio" if kind == "video" else "video"
        _props(node, {f"{other}_index": -1, f"set.test_{other}": 1})


def _track(root: ET.Element, track: dict, index: int, media: dict) -> str:
    kind = track["kind"]
    audio = kind == "audio"
    producers = {}
    for clip in track["clips"]:
        source = clip["source"]
        if source not in producers:
            name = f"source{media[source]['id']}_{index}"
            _chain(root, media[source], name, kind)
            producers[source] = name
    # Kdenlive alternates between a pair of playlists for same-track mixes.
    lanes = [ET.SubElement(root, "playlist", id=f"playlist{index}_{i}") for i in range(2)]
    if audio:
        for lane in lanes:
            _props(lane, {"kdenlive:audio_track": 1})
    end = 0
    for clip in track["clips"]:
        if clip["at"] > end:
            ET.SubElement(lanes[0], "blank", length=str(clip["at"] - end))
        entry = ET.SubElement(lanes[0], "entry", producer=producers[clip["source"]],
                              **{"in": str(clip["in"]), "out": str(clip["in"] + clip["frames"] - 1)})
        _props(entry, {"kdenlive:id": media[clip["source"]]["id"]})
        end = clip["at"] + clip["frames"]
    name = f"tractor{index}"
    tractor = ET.SubElement(root, "tractor", id=name, out=str(end - 1))
    _props(tractor, {"kdenlive:track_name": track["name"], "kdenlive:timeline_active": 1})
    if audio:
        _props(tractor, {"kdenlive:audio_track": 1})
    for lane in lanes:
        ET.SubElement(tractor, "track", producer=lane.attrib["id"], hide="video" if audio else "audio")
    return name


def project(plan: dict, media: dict) -> bytes:
    """Serialize native bin clips, independent tracks and the active sequence."""
    fps, height = plan["fps"], plan["height"]
    length = max(c["at"] + c["frames"] for t in plan["tracks"] for c in t["clips"])
    last = str(length - 1)
    root = ET.Element("mlt", LC_NUMERIC="C", producer="main_bin")
    ET.SubElement(root, "profile", frame_rate_num=str(fps), frame_rate_den="1",
                  width=str(height * 16 // 9), height=str(height), progressive="1",
                  sample_aspect_num="1", sample_aspect_den="1", colorspace="709",
                  display_aspect_num="16", display_aspect_den="9",
                  description=f"HD {height}p {fps} fps")
    black = ET.SubElement(root, "producer", id="black", out=last)
    _props(black, {"resource": "black", "mlt_service": "color", "length": length,
                   "kdenlive:playlistid": "black_track", "set.test_audio": 0})
    tracks = sorted(plan["tracks"], key=lambda track: track["kind"])
    ids = [_track(root, track, i, media) for i, track in enumerate(tracks)]
    audio_count = sum(t["kind"] == "audio" for t in tracks)
    uid = "{" + str(uuid.uuid4()) + "}"
    sequence = ET.SubElement(root, "tractor", id=uid, out=last)
    _props(sequence, {"kdenlive:uuid": uid, "kdenlive:clipname": "Rough cut",
                      "kdenlive:producer_type": 17, "kdenlive:id": 3, "kdenlive:folderid": 2,
                      "kdenlive:maxduration": length, "kdenlive:sequenceproperties.documentuuid": uid,
                      "kdenlive:sequenceproperties.hasAudio": int(audio_count > 0),
                      "kdenlive:sequenceproperties.hasVideo": 1,
                      "kdenlive:sequenceproperties.activeTrack": audio_count,
                      "kdenlive:sequenceproperties.tracksCount": len(tracks),
                      "kdenlive:sequenceproperties.zonein": 0, "kdenlive:sequenceproperties.zoneout": length})
    for name in ["black", *ids]:
        ET.SubElement(sequence, "track", producer=name)
    for i in range(1, len(ids) + 1):
        transition = ET.SubElement(sequence, "transition", id=f"transition{i}")
        _props(transition, {"a_track": 0, "b_track": i, "always_active": 1, "internal_added": 237})
        if i <= audio_count:
            _props(transition, {"mlt_service": "mix", "kdenlive_id": "mix", "accepts_blanks": 1, "sum": 1})
        else:
            _props(transition, {"mlt_service": "qtblend"})
    for item in media.values():
        _chain(root, item, f"bin{item['id']}")
    library = ET.SubElement(root, "playlist", id="main_bin")
    _props(library, {"xml_retain": 1, "kdenlive:folder.-1.2": "Sequences", "kdenlive:sequenceFolder": 2,
                     "kdenlive:docproperties.version": "1.1", "kdenlive:docproperties.patchversion": 1,
                     "kdenlive:docproperties.profile": f"atsc_{height}p_{fps}",
                     "kdenlive:docproperties.documentid": time.time_ns() // 1_000_000,
                     "kdenlive:docproperties.uuid": uid, "kdenlive:docproperties.opensequences": uid,
                     "kdenlive:docproperties.audioChannels": 2})
    ET.SubElement(library, "entry", producer=uid, out="0")
    for item in media.values():
        ET.SubElement(library, "entry", producer=f"bin{item['id']}", out=str(item["frames"] - 1))
    wrapper = ET.SubElement(root, "tractor", id="project", out=last)
    _props(wrapper, {"kdenlive:projectTractor": 1})
    ET.SubElement(wrapper, "track", producer=uid, out=last)
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
