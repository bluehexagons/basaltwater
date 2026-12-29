"""Public contracts for reviewing individual storage routines without filesystem IO."""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import os

from lib.samba_accounts import HEX_ID, HEX_REVISION
from lib.setup_rules.storage import validate_backup_specs, validate_scrub_specs, validate_sync_specs
from lib.task_utils import parse_backup_options
from lib.validation import has_control_characters, validate_filesystem_path

ROUTINE_HELPER = "/opt/basaltwater/sync/routine_job.py"
ROUTINE_STATE = "/var/lib/basaltwater-privilege-broker/storage-routine.json"
ROUTINE_UNIT = "basaltwater-storage-routine.service"
ROUTINE_TIMEOUT = 6 * 60 * 60
MAX_ROUTINES = 256
# Copies and scrubs yield the processor and disk to other work. The idle I/O
# class would let a busy disk starve them until their deadline.
BACKGROUND_PROPERTIES = ("Nice=10", "CPUWeight=20", "IOWeight=20",
                         "IOSchedulingClass=best-effort", "IOSchedulingPriority=7")
SPEC_FIELDS = {"sync": "sync_specs", "backup": "backup_specs", "scrub": "scrub_specs"}


def _path_is_relative_to(path: str, base: str) -> bool:
    """Return True when normalized absolute non-root ``path`` equals or lies inside ``base``."""
    return path == base or path.startswith(base + "/")


def _disjoint_prefix_index(sorted_prefixes: list[str], candidate: str) -> int | None:
    """Return insertion index for ``candidate`` (ending in ``/``), or None if it overlaps."""
    index = bisect.bisect_left(sorted_prefixes, candidate)
    if (index > 0 and candidate.startswith(sorted_prefixes[index - 1])
            or index < len(sorted_prefixes) and sorted_prefixes[index].startswith(candidate)):
        return None
    return index


def _endpoints(kind: str, spec: list[str] | tuple[str, ...]) -> tuple[str, str]:
    first, second = spec[:2]
    if kind == "scrub" and not os.path.isabs(second):
        second = os.path.join(first, second)
    return os.path.normpath(first), os.path.normpath(second)


def _valid_shape(kind: str, spec: object) -> bool:
    """Only backups accept trailing options."""
    return (isinstance(spec, (list, tuple)) and all(isinstance(part, str) for part in spec)
            and (len(spec) == 4 if kind == "scrub" else len(spec) == 3 or kind == "backup" and len(spec) > 3))


def restore_points_kept(kind: str, spec: list[str] | tuple[str, ...]) -> int:
    """Return how many dated copies a routine keeps; mirrors keep none."""
    return parse_backup_options(spec[3:]).keep if kind == "backup" else 0


def validate_restore_point_destinations(saved: dict) -> None:
    """Keep mirrors and scrubs out of restore points.

    A mirror would delete them. A scrub would report every expired one as
    missing files and store parity again for each unchanged copy.
    """
    rows = [(kind, spec) for kind, field in SPEC_FIELDS.items() for spec in saved.get(field) or []
            if _valid_shape(kind, spec)]
    for kind, spec in rows:
        if not restore_points_kept(kind, spec):
            continue
        destination = os.path.normpath(spec[1])
        for other_kind, other in rows:
            if other is spec:
                continue
            first, second = _endpoints(other_kind, other)
            for path in (first, second) if other_kind == "scrub" else (second,):
                if _path_is_relative_to(path, destination) or _path_is_relative_to(destination, path):
                    raise ValueError(f"The restore points in {destination} need their own directory; "
                                     f"--{other_kind} also uses {path}")


def validate_unique_routine_endpoints(saved: dict) -> None:
    """Require one declaration per cadence identity, including paused routines."""
    seen = set()
    for kind, field in SPEC_FIELDS.items():
        declarations = saved.get(field)
        if not isinstance(declarations, (list, tuple)):
            continue
        namespace = "scrub" if kind == "scrub" else "sync"
        for spec in declarations:
            if not _valid_shape(kind, spec):
                continue  # Leave malformed declaration reporting to each caller.
            first, second = _endpoints(kind, spec)
            identity = (namespace, first, second)
            if identity in seen:
                label = "scrub" if kind == "scrub" else "sync or backup"
                raise ValueError(f"Duplicate {label} endpoints {first!r} and {second!r}. Keep one declaration for this pair.")
            seen.add(identity)


def validate_configured_storage_specs(config) -> None:
    validate_sync_specs(config.sync_specs)
    validate_backup_specs(config.backup_specs)
    validate_scrub_specs(config.scrub_specs)
    saved = {field: getattr(config, field) for field in SPEC_FIELDS.values()}
    validate_unique_routine_endpoints(saved)
    validate_restore_point_destinations(saved)


def routine_identity(kind: str, spec: list[str]) -> str:
    """Stable lexical identity; relative scrub databases have one canonical ID."""
    if kind not in SPEC_FIELDS or len(spec) < 2 or any(not isinstance(path, str) for path in spec[:2]):
        raise ValueError("Invalid routine identity")
    identity = [kind, *_endpoints(kind, spec)]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()


def validate_routine(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"kind", "spec", "paused"}:
        raise ValueError("Invalid storage routine fields")
    kind, spec = value["kind"], value["spec"]
    if (not isinstance(kind, str) or kind not in SPEC_FIELDS or type(value["paused"]) is not bool
            or not isinstance(spec, list) or not _valid_shape(kind, spec)):
        raise ValueError("Invalid storage routine declaration")
    for path in spec[:2]:
        if (not path or len(path) > 512 or not os.path.isabs(path) or path == "/"
                or path.startswith("//") or os.path.normpath(path) != path
                or has_control_characters(path)):
            raise ValueError("Routine paths must be normalized absolute directories, up to 512 characters")
        validate_filesystem_path(path)
    if kind == "scrub":
        validate_scrub_specs([spec])
        if _path_is_relative_to(spec[0], spec[1]):
            raise ValueError("Parity storage cannot equal or contain its scrub root")
    elif kind == "backup":
        validate_backup_specs([spec])
        spec = [*spec[:3], *parse_backup_options(spec[3:]).fields()]
    else:
        validate_sync_specs([spec])
    return {"kind": kind, "spec": list(spec), "paused": value["paused"]}


def configured_routines(saved: dict, paused: set[str]) -> list[dict]:
    """Return a complete supported selection; an omitted row cannot become removal."""
    configured = [saved[field] for field in SPEC_FIELDS.values() if saved.get(field) is not None]
    if any(not isinstance(group, list) for group in configured) or sum(map(len, configured)) > MAX_ROUTINES:
        raise ValueError("Routine management needs a complete inventory of up to 256 routines")
    validate_unique_routine_endpoints(saved)
    rows = []
    parity: list[str] = []
    for kind, key in SPEC_FIELDS.items():
        declarations = saved.get(key)
        if declarations is None:
            continue
        for raw in declarations:
            if not isinstance(raw, list) or any(not isinstance(part, str) for part in raw):
                raise ValueError("Invalid saved storage routine")
            spec = list(raw)
            if kind == "scrub" and len(spec) == 4 and not os.path.isabs(spec[1]):
                spec[1] = os.path.normpath(os.path.join(spec[0], spec[1]))
            identifier = routine_identity(kind, spec)
            row = validate_routine({"kind": kind, "spec": spec, "paused": identifier in paused})
            if kind == "scrub":
                database = spec[1] + "/"
                index = _disjoint_prefix_index(parity, database)
                if index is None:
                    raise ValueError("Scrub routines need separate parity directories")
                parity.insert(index, database)
            rows.append(row)
    if parity:
        for row in rows:
            if row["kind"] != "scrub":
                if _disjoint_prefix_index(parity, row["spec"][1] + "/") is None:
                    raise ValueError("Mirror destinations cannot overlap parity storage")
    validate_restore_point_destinations(saved)
    return rows


def validate_routine_action(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"action", "before", "after", "revision", "job_id"}:
        raise ValueError("Invalid storage routine review")
    if value["action"] not in ("change", "run"):
        raise ValueError("Choose a routine change or run once")
    result = dict(value)
    for key in ("before", "after"):
        if value[key] is not None:
            result[key] = validate_routine(value[key])
    before, after = result["before"], result["after"]
    if value["action"] == "run":
        if before is None or after is not None:
            raise ValueError("Run once requires one existing reviewed routine")
    elif (before == after or before is not None and after is not None and before["kind"] != after["kind"]):
        raise ValueError("Choose a routine change; changing kind requires a separate replacement")
    for key, pattern in (("revision", HEX_REVISION), ("job_id", HEX_ID)):
        if not isinstance(value[key], str) or not pattern.fullmatch(value[key]):
            raise ValueError("Invalid storage routine review identity")
    return result


def routine_label(value: dict) -> str:
    if value["action"] == "run":
        return "Run routine once"
    if value["after"] is None:
        return "Remove routine"
    if value["before"] is None:
        return "Create routine"
    if all(value["before"][key] == value["after"][key] for key in ("kind", "spec")):
        return "Pause routine" if value["after"]["paused"] else "Resume routine"
    return "Update routine"


def validate_routine_snapshot(value: object) -> dict:
    if not isinstance(value, dict) or value.get("available") is not True:
        return {"available": False}
    if (set(value) not in ({"available", "revision", "routines"}, {"available", "revision", "routines", "history"}) or not isinstance(value["revision"], str)
            or not HEX_REVISION.fullmatch(value["revision"]) or not isinstance(value["routines"], list)
            or len(value["routines"]) > MAX_ROUTINES):
        raise ValueError("Invalid routine management snapshot")
    saved, paused = {}, set()
    for row in value["routines"]:
        row = validate_routine(row)
        saved.setdefault(SPEC_FIELDS[row["kind"]], []).append(row["spec"])
        if row["paused"]:
            paused.add(routine_identity(row["kind"], row["spec"]))
    configured_routines(saved, paused)
    if "history" in value:
        value = dict(value)
        try:
            value["history"] = validate_routine_history(value["history"], {
                routine_identity(row["kind"], row["spec"]) for row in value["routines"]})
        except (ValueError, TypeError, OverflowError):
            value["history"] = {"available": False}
    return value


def validate_routine_history(value: object, identities: set[str]) -> dict:
    if not isinstance(value, dict) or value.get("available") is not True:
        return {"available": False}
    if (set(value) != {"available", "routines"} or not isinstance(value["routines"], dict)
            or set(value["routines"]) != identities):
        raise ValueError("Invalid routine history selection")
    def timestamp(number):
        return type(number) in {int, float} and math.isfinite(number) and number >= 0
    for entry in value["routines"].values():
        if not isinstance(entry, dict) or set(entry) != {"cadence_at", "retry", "parity_at", "parity_retry"}:
            raise ValueError("Invalid routine history")
        for key in ("cadence_at", "parity_at"):
            if entry[key] is not None and not timestamp(entry[key]):
                raise ValueError("Invalid routine history timestamp")
        for key in ("retry", "parity_retry"):
            retry = entry[key]
            if retry is not None and (not isinstance(retry, dict) or set(retry) != {"failed_at", "retry_after", "failures"}
                    or type(retry["failures"]) is not int or not 1 <= retry["failures"] <= 6
                    or not timestamp(retry["failed_at"]) or not timestamp(retry["retry_after"])
                    or not retry["failed_at"] <= retry["retry_after"] <= retry["failed_at"] + 86400):
                raise ValueError("Invalid routine retry history")
    return value


def routine_effect(value: dict) -> str:
    row = value["after"] or value["before"]
    if value["action"] == "run":
        keep = restore_points_kept(row["kind"], row["spec"])
        effect = ("Run one full verification and staged repair, retain originals, update parity and record findings. "
                  if row["kind"] == "scrub" else
                  f"Add a dated restore point, then delete the oldest ones beyond {keep}. "
                  if keep else
                  "Mirror the source to the destination, including replacement and deletion of destination files; this is not a versioned backup. ")
        return effect + "Ignore this routine's cadence and retry delay for this run only; keep its paused state. Preserve all mount and integrity guards. Record completion/retry history."
    return ("Save only the reviewed storage declaration and paused state; do not copy files or run PAR2 now. "
            "Active mirrors can replace and delete destination content on a later scheduled run. "
            "Backups with restore points delete the oldest ones beyond the number kept. "
            "Active scrubs perform scheduled verification/repair and daily parity maintenance. "
            "Pause skips both scrub verification and parity maintenance; it retains integrity protections for mirrors. "
            "Removal retains files, parity, findings, completion history and logs. Removing a scrub also stops mirror safeguards based on its findings; pause keeps those protections. "
            "An interrupted save can require setup recovery.")


def routine_dispatch_argv(value: dict) -> list[str]:
    value = validate_routine_action(value)
    return ["/usr/bin/systemd-run", "--no-ask-password", "--quiet", "--collect", "--unit=" + ROUTINE_UNIT,
            "--property=Type=exec", "--property=Restart=no", f"--property=RuntimeMaxSec={ROUTINE_TIMEOUT}",
            *("--property=" + setting for setting in BACKGROUND_PROPERTIES),
            "--property=TimeoutStopSec=30", "--property=KillMode=control-group", "--property=UMask=0077",
            "--property=StandardInput=null", "--property=StandardOutput=null", "--property=StandardError=null",
            "--working-directory=/", "--uid=root", "--", "/usr/bin/python3", "-I", ROUTINE_HELPER, value["job_id"]]
