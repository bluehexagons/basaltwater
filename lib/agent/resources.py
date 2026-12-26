"""Read-only affinity, visible inherited cgroup limits, and pressure snapshots."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re
import stat

from lib.validation import validate_filesystem_path


def _read(path: Path) -> str | None:
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, encoding="ascii") as stream:
            descriptor = -1
            value = stream.read(65537)
        return value if len(value) <= 65536 else None
    except (OSError, UnicodeError):
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _unescape(value: str) -> str:
    return re.sub(r"\\(040|011|012|134)", lambda match: chr(int(match[1], 8)), value)


def _hierarchies(proc: Path, memberships: dict[str, str] | None = None) -> dict[str, tuple[Path, Path, bool]]:
    if memberships is None:
        memberships = {}
        for line in (_read(proc / "self/cgroup") or "").splitlines():
            fields = line.split(":", 2)
            if len(fields) == 3:
                for controller in fields[1].split(",") if fields[1] else ["v2"]:
                    memberships[controller] = fields[2]
    hierarchies = {}
    for line in (_read(proc / "self/mountinfo") or "").splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
            filesystem = fields[separator + 1]
            if separator < 6 or filesystem not in ("cgroup", "cgroup2"):
                continue
            mount_root, mount = _unescape(fields[3]), Path(_unescape(fields[4]))
            controllers = ["v2"] if filesystem == "cgroup2" else fields[separator + 3].split(",")
            for controller in controllers:
                member = memberships.get(controller)
                if member is None or not member.startswith("/") or ".." in Path(member).parts:
                    continue
                if member == mount_root or member == "/":
                    relative = ""
                elif mount_root == "/" or member.startswith(mount_root.rstrip("/") + "/"):
                    relative = member[len(mount_root):].lstrip("/")
                else:
                    continue
                leaf = mount / relative
                validate_filesystem_path(str(leaf), must_exist=True)
                if not leaf.is_dir() or not leaf.resolve().is_relative_to(mount.resolve()):
                    continue
                hierarchies[controller] = (leaf, mount, mount_root == "/")
        except (IndexError, OSError, ValueError):
            continue
    return hierarchies


def _ancestors(leaf: Path, mount: Path) -> list[Path]:
    paths = []
    current = leaf
    for _ in range(64):
        paths.append(current)
        if current == mount:
            return paths
        current = current.parent
    return []


def _limit(hierarchy: tuple[Path, Path, bool] | None, filename: str, *, cpu: bool = False,
           v1: bool = False) -> dict:
    result = {"available": False, "value": None, "unlimited": None, "ancestry_complete": False}
    if hierarchy is None:
        return result
    leaf, mount, complete = hierarchy
    paths = _ancestors(leaf, mount)
    values = []
    seen = False
    for directory in paths:
        path = directory / filename
        text = _read(path)
        if text is None:
            # Controller files legitimately do not exist in an unconstrained
            # hierarchy root or where a controller is not enabled. An existing
            # unreadable interface, however, makes the inherited result partial.
            try:
                path.stat()
            except FileNotFoundError:
                pass
            except OSError:
                complete = False
            else:
                complete = False
            continue
        try:
            if cpu:
                if v1:
                    quota = text.strip()
                    period = (_read(directory / "cpu.cfs_period_us") or "").strip()
                else:
                    quota, period = text.split()
                period_number = int(period)
                if period_number <= 0 or period_number > 2**63 - 1:
                    raise ValueError("Invalid CPU period")
                if quota not in (("-1",) if v1 else ("max",)):
                    quota_number = int(quota)
                    if not 0 < quota_number <= 2**63 - 1:
                        raise ValueError("Invalid CPU quota")
                    values.append(quota_number / period_number)
            else:
                token = text.strip()
                if token != "max":
                    number = int(token)
                    if not 0 <= number <= 2**63 - 1:
                        raise ValueError("Invalid memory limit")
                    # v1's page-rounded LONG_MAX represents unlimited, not RAM.
                    if not (v1 and number >= 2**60):
                        values.append(number)
            seen = True
        except ValueError:
            complete = False
    result.update(available=seen, value=min(values) if values else None,
                  unlimited=not values if seen and complete else None,
                  ancestry_complete=complete and bool(paths))
    return result


def _pressure(path: Path) -> dict:
    text = _read(path)
    records = {}
    for line in (text or "").splitlines():
        fields = line.split()
        if not fields or fields[0] not in ("some", "full"):
            continue
        try:
            raw = dict(field.split("=", 1) for field in fields[1:])
            values = {name: float(raw[name]) for name in ("avg10", "avg60", "avg300")}
            if not all(math.isfinite(value) and 0 <= value <= 100 for value in values.values()):
                continue
            total = int(raw["total"])
            if not 0 <= total <= 2**63 - 1:
                continue
            records[fields[0]] = {**values, "total_microseconds": total}
        except (ValueError, KeyError):
            continue
    return {"available": bool(records), **records}


def _counter(value: object) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        number = int(value)
        return number if number < 2**64 - 1 else None
    return value if type(value) is int and 0 <= value < 2**64 - 1 else None


def _counters(path: Path, names: tuple[str, ...]) -> dict:
    values = {}
    for line in (_read(path) or "").splitlines():
        fields = line.split()
        if fields and fields[0] in names:
            # Duplicate or malformed known fields are unknown, not zero.
            value = _counter(fields[1]) if len(fields) == 2 else None
            values[fields[0]] = value if fields[0] not in values else None
    return {name: values.get(name) for name in names}


def _event_scope(proc: Path, mount: Path) -> str | None:
    for line in (_read(proc / "self/mountinfo") or "").splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
            if separator >= 6 and Path(_unescape(fields[4])) == mount and fields[separator + 1] == "cgroup2":
                options = (fields[5] + "," + fields[separator + 3]).split(",")
                return "local" if "memory_localevents" in options else "hierarchical"
        except (ValueError, IndexError):
            continue
    return None


def _memory_accounting(hierarchy: tuple[Path, Path, bool] | None, *, proc: Path, v1: bool = False) -> dict:
    result = {
        "sampled_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "cgroup_version": "v1" if v1 else "v2" if hierarchy else "unavailable",
        "counter_epoch": None, "current_bytes": None, "anonymous_bytes": None,
        "file_bytes": None, "swap_bytes": None,
        "events": {"scope": "local" if v1 else None, "cumulative": True,
                   "job_attribution": "requires-before-after-same-epoch", "values": {}},
        "memory_max": _limit(None, "memory.max"),
        "memory_high": _limit(None, "memory.high"),
        "pressure": {"available": False},
    }
    if hierarchy is not None:
        leaf, mount, _complete = hierarchy
        try:
            before = leaf.stat()
            result["counter_epoch"] = f"{before.st_dev}:{before.st_ino}"
            stats = _counters(leaf / "memory.stat", ("total_rss", "total_cache") if v1 else ("anon", "file"))
            result.update(
                memory_max=_limit(hierarchy, "memory.limit_in_bytes" if v1 else "memory.max", v1=v1),
                memory_high=_limit(None if v1 else hierarchy, "memory.high"),
                current_bytes=_counter((_read(leaf / ("memory.usage_in_bytes" if v1 else "memory.current")) or "").strip()),
                anonymous_bytes=stats["total_rss" if v1 else "anon"],
                file_bytes=stats["total_cache" if v1 else "file"],
                swap_bytes=None if v1 else _counter((_read(leaf / "memory.swap.current") or "").strip()),
                pressure={"available": False} if v1 else _pressure(leaf / "memory.pressure"),
            )
            events = _counters(leaf / ("memory.oom_control" if v1 else "memory.events"),
                               ("oom_kill",) if v1 else ("low", "high", "max", "oom", "oom_kill", "oom_group_kill"))
            result["events"].update(scope="local" if v1 else _event_scope(proc, mount), values=events)
            after = leaf.stat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                return _memory_accounting(None, proc=proc)
        except OSError:
            return _memory_accounting(None, proc=proc)
    return sanitize_memory_accounting(result)


def inspect_service_memory(control_group: object, *, proc_root: str = "/proc") -> dict:
    """Read only the requested systemd service cgroup, never another workload."""
    validate_filesystem_path(proc_root)
    proc = Path(proc_root)
    try:
        if not isinstance(control_group, str):
            raise ValueError("No service cgroup")
        validate_filesystem_path(control_group)
        if (not control_group.startswith("/") or control_group == "/"
                or os.path.normpath(control_group) != control_group):
            raise ValueError("Invalid service cgroup")
        hierarchies = _hierarchies(proc, {"v2": control_group, "memory": control_group})
        legacy = hierarchies.get("memory")
        return _memory_accounting(legacy or hierarchies.get("v2"), proc=proc, v1=legacy is not None)
    except (OSError, ValueError):
        return _memory_accounting(None, proc=proc)


def sanitize_memory_accounting(value: object) -> dict:
    record = value if isinstance(value, dict) else {}
    events = record.get("events") if isinstance(record.get("events"), dict) else {}
    values = events.get("values") if isinstance(events.get("values"), dict) else {}
    counters = {name: _counter(values.get(name)) for name in ("low", "high", "max", "oom", "oom_kill", "oom_group_kill")}
    pressure = sanitize_workload_limits({"pressure": {"workload": {"memory": record.get("pressure")}}}, include_accounting=False)["pressure"]["workload"]["memory"]
    limits = sanitize_workload_limits(record, include_accounting=False)
    epoch, sampled = record.get("counter_epoch"), record.get("sampled_at")
    result = {
        "sampled_at": sampled if isinstance(sampled, str) and re.fullmatch(r"[0-9T:.Z+\-]{20,40}", sampled) else None,
        "cgroup_version": record.get("cgroup_version") if record.get("cgroup_version") in ("v1", "v2") else "unavailable",
        "counter_epoch": epoch if isinstance(epoch, str) and re.fullmatch(r"[0-9]{1,20}:[0-9]{1,20}", epoch) else None,
        **{name: _counter(record.get(name)) for name in ("current_bytes", "anonymous_bytes", "file_bytes", "swap_bytes")},
        "events": {"available": any(value is not None for value in counters.values()),
                   "scope": events.get("scope") if events.get("scope") in ("local", "hierarchical") else None,
                   "cumulative": True, "job_attribution": "requires-before-after-same-epoch", "values": counters},
        "memory_max": limits["memory_max"], "memory_high": limits["memory_high"], "pressure": pressure,
    }
    result["available"] = any(result[name] is not None for name in ("current_bytes", "anonymous_bytes", "file_bytes", "swap_bytes")) or result["events"]["available"]
    return result


def sanitize_t3_resources(value: object) -> dict:
    record = value if isinstance(value, dict) else {}
    invocation = record.get("invocation_id")
    active_since = _counter(record.get("active_since_monotonic_usec"))
    return {"scope": "service-with-descendants",
            **{name: _counter(record.get(name)) for name in (
                "memory_current_bytes", "memory_peak_bytes", "tasks_current", "restart_count",
            )},
            "active_since_monotonic_usec": active_since if active_since else None,
            "invocation_id": invocation if isinstance(invocation, str) and re.fullmatch(r"[0-9a-f]{32}", invocation) and invocation != "0" * 32 else None,
            "peak_sampled_at": None, "memory_capacity_at_peak_bytes": None,
            "memory_accounting": sanitize_memory_accounting(record.get("memory_accounting"))}


def inspect_workload_limits(*, proc_root: str = "/proc") -> dict:
    """Observe this command's workload, not guest capacity or another service."""
    validate_filesystem_path(proc_root)
    proc = Path(proc_root)
    try:
        affinity = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        affinity = None
    hierarchies = _hierarchies(proc)
    v2 = hierarchies.get("v2")
    # Controllers bound to v1 cannot also belong to v2. A hybrid host may
    # expose a unified mount while its CPU or memory controller remains in v1.
    legacy_cpu = hierarchies.get("cpu")
    legacy_memory = hierarchies.get("memory")
    cpu = _limit(legacy_cpu or v2, "cpu.cfs_quota_us" if legacy_cpu else "cpu.max",
                 cpu=True, v1=legacy_cpu is not None)
    memory = _limit(legacy_memory or v2, "memory.limit_in_bytes" if legacy_memory else "memory.max",
                    v1=legacy_memory is not None)
    high = _limit(None if legacy_memory else v2, "memory.high")  # v1 soft_limit is not v2 memory.high.
    bounds = [value for value in (affinity, cpu["value"]) if value is not None]
    budget = min(bounds) if bounds else None
    version = "hybrid" if v2 and len(hierarchies) > 1 else "v2" if v2 else "v1" if hierarchies else "unavailable"
    result = {"sampled_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "scope": "current-process", "ancestry_scope": "visible-cgroup-mount",
            "affinity_available": affinity is not None,
            "affinity_cpu_count": affinity, "cgroup_version": version,
            "cpu_quota": cpu, "memory_max": memory, "memory_high": high,
            "cpu_budget_upper_bound": budget, "cpu_budget_is_concurrency_recommendation": False,
            "pressure": {"guest": {name: _pressure(proc / "pressure" / name) for name in ("cpu", "memory", "io")},
                         "workload": {name: _pressure(v2[0] / (name + ".pressure")) if v2 else {"available": False}
                                      for name in ("cpu", "memory", "io")}}}
    result["memory_accounting"] = _memory_accounting(legacy_memory or v2, proc=proc, v1=legacy_memory is not None)
    return result


def sanitize_workload_limits(value: object, *, include_accounting: bool = True) -> dict:
    """Keep numeric measurements, fixed scopes, and availability flags only."""
    record = value if isinstance(value, dict) else {}
    def number(value: object) -> int | float | None:
        return value if type(value) in (int, float) and 0 <= value <= 2**63 - 1 and math.isfinite(value) else None
    limits = {}
    for name in ("cpu_quota", "memory_max", "memory_high"):
        item = record.get(name) if isinstance(record.get(name), dict) else {}
        limits[name] = {"available": item.get("available") is True, "value": number(item.get("value")),
                        "unlimited": item.get("unlimited") if type(item.get("unlimited")) is bool else None,
                        "ancestry_complete": item.get("ancestry_complete") is True}
    pressure = {}
    raw_pressure = record.get("pressure") if isinstance(record.get("pressure"), dict) else {}
    for scope in ("guest", "workload"):
        raw_scope = raw_pressure.get(scope) if isinstance(raw_pressure.get(scope), dict) else {}
        pressure[scope] = {}
        for resource in ("cpu", "memory", "io"):
            item = raw_scope.get(resource) if isinstance(raw_scope.get(resource), dict) else {}
            groups = {}
            for name in ("some", "full"):
                group = item.get(name)
                if isinstance(group, dict):
                    groups[name] = {key: number(group.get(key)) for key in ("avg10", "avg60", "avg300", "total_microseconds")}
            pressure[scope][resource] = {"available": item.get("available") is True, **groups}
    timestamp = record.get("sampled_at")
    result = {"sampled_at": timestamp if isinstance(timestamp, str) and re.fullmatch(r"[0-9T:.Z+\-]{20,40}", timestamp) else None,
            "scope": "current-process", "ancestry_scope": "visible-cgroup-mount",
            "affinity_available": record.get("affinity_available") is True,
            "affinity_cpu_count": number(record.get("affinity_cpu_count")),
            "cgroup_version": record.get("cgroup_version") if record.get("cgroup_version") in ("v1", "v2", "hybrid") else "unavailable",
            **limits, "cpu_budget_upper_bound": number(record.get("cpu_budget_upper_bound")),
            "cpu_budget_is_concurrency_recommendation": False, "pressure": pressure}
    if include_accounting:
        result["memory_accounting"] = sanitize_memory_accounting(record.get("memory_accounting"))
    return result


_GIB = 1024 ** 3
_MIN_PARALLEL_CPUS = 5
_MIN_PARALLEL_EFFECTIVE_MEMORY_BYTES = 8 * _GIB
_MIN_PARALLEL_AVAILABLE_MEMORY_BYTES = 4 * _GIB
_MAX_PARALLEL_MEMORY_PRESSURE_AVG60 = 5.0
_MAX_PARALLEL_CPU_PRESSURE_AVG60 = 25.0
_MAX_AUTO_PARALLEL_JOBS = 4


def _read_meminfo(proc: Path) -> dict[str, int]:
    """Read selected /proc/meminfo byte totals without failing on non-Linux hosts."""
    text = _read(proc / "meminfo")
    if not text:
        return {}
    wanted = {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    parsed: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep or key not in wanted:
            continue
        parts = rest.split()
        if not parts or not parts[0].isdigit():
            continue
        value = int(parts[0])
        unit = parts[1].lower() if len(parts) > 1 else "kb"
        scale = 1024 if unit == "kb" else 1
        parsed[key] = value * scale
    return parsed


def _format_gib(value: int) -> str:
    return f"{value / _GIB:.1f} GiB"


def _max_pressure_avg60(limits: dict, resource: str) -> float | None:
    pressure = limits.get("pressure")
    if not isinstance(pressure, dict):
        return None
    values: list[float] = []
    for scope in ("guest", "workload"):
        scope_map = pressure.get(scope)
        if not isinstance(scope_map, dict):
            continue
        entry = scope_map.get(resource)
        if not isinstance(entry, dict) or not entry.get("available"):
            continue
        some = entry.get("some")
        if isinstance(some, dict):
            avg60 = some.get("avg60")
            if isinstance(avg60, (int, float)) and math.isfinite(avg60):
                values.append(float(avg60))
    return max(values) if values else None


def summarize_workload_limits(limits: dict, *, proc_root: str = "/proc") -> dict[str, object]:
    """Derive a concise compute summary and safe concurrency guidance."""
    validate_filesystem_path(proc_root)
    meminfo = _read_meminfo(Path(proc_root))
    raw_cpu = limits.get("cpu_budget_upper_bound")
    cpu_budget: float | int | None = (
        raw_cpu
        if isinstance(raw_cpu, (int, float))
        and not isinstance(raw_cpu, bool)
        and math.isfinite(raw_cpu)
        and raw_cpu > 0
        else None
    )
    if cpu_budget is None:
        detected = os.cpu_count()
        cpu_budget = detected if type(detected) is int and detected > 0 else None

    memory_total = meminfo.get("MemTotal")
    memory_available = meminfo.get("MemAvailable")
    swap_total = meminfo.get("SwapTotal")
    swap_free = meminfo.get("SwapFree")
    swap_used = (
        max(0, swap_total - swap_free)
        if swap_total is not None and swap_free is not None
        else None
    )
    mem_max_entry = limits.get("memory_max") if isinstance(limits.get("memory_max"), dict) else {}
    mem_high_entry = limits.get("memory_high") if isinstance(limits.get("memory_high"), dict) else {}
    raw_cg_max = mem_max_entry.get("value")
    raw_cg_high = mem_high_entry.get("value")
    cgroup_max = raw_cg_max if type(raw_cg_max) is int and raw_cg_max >= 0 else None
    cgroup_high = raw_cg_high if type(raw_cg_high) is int and raw_cg_high >= 0 else None
    accounting = limits.get("memory_accounting") if isinstance(limits.get("memory_accounting"), dict) else {}
    raw_cg_current = accounting.get("current_bytes")
    cgroup_current = raw_cg_current if type(raw_cg_current) is int and raw_cg_current >= 0 else None
    cgroup_limits = [value for value in (cgroup_max, cgroup_high) if value is not None]
    cgroup_headroom = (
        max(0, min(cgroup_limits) - cgroup_current)
        if cgroup_limits and cgroup_current is not None
        else None
    )
    memory_bounds = [value for value in (memory_total, cgroup_max, cgroup_high) if value is not None]
    effective_memory = min(memory_bounds) if memory_bounds else None
    available_bounds = [value for value in (memory_available, cgroup_headroom) if value is not None]
    effective_available = min(available_bounds) if available_bounds else None

    mem_pressure = _max_pressure_avg60(limits, "memory")
    cpu_pressure = _max_pressure_avg60(limits, "cpu")

    reasons: list[str] = []
    if cpu_budget is None:
        reasons.append("CPU budget unavailable")
    elif cpu_budget < _MIN_PARALLEL_CPUS:
        reasons.append(f"<= 4 CPUs ({cpu_budget:g})")
    if effective_memory is None:
        reasons.append("memory limit unavailable")
    elif effective_memory <= _MIN_PARALLEL_EFFECTIVE_MEMORY_BYTES:
        reasons.append(f"effective memory limit {_format_gib(effective_memory)} <= 8.0 GiB")
    if effective_available is not None and effective_available < _MIN_PARALLEL_AVAILABLE_MEMORY_BYTES:
        if cgroup_headroom is not None and (memory_available is None or cgroup_headroom < memory_available):
            reasons.append(f"cgroup memory headroom {_format_gib(cgroup_headroom)} < 4.0 GiB")
        else:
            reasons.append(f"available RAM {_format_gib(effective_available)} < 4.0 GiB")
    if mem_pressure is not None and mem_pressure >= _MAX_PARALLEL_MEMORY_PRESSURE_AVG60:
        reasons.append(f"memory pressure avg60={mem_pressure:.1f}%")
    if cpu_pressure is not None and cpu_pressure >= _MAX_PARALLEL_CPU_PRESSURE_AVG60:
        reasons.append(f"CPU pressure avg60={cpu_pressure:.1f}%")

    if reasons:
        recommended = 1
    else:
        assert cpu_budget is not None and effective_memory is not None
        by_cpu = max(1, int(cpu_budget) - 2)
        mem_basis = effective_available if effective_available is not None else effective_memory
        by_mem = max(1, int(mem_basis // (2 * _GIB)))
        recommended = max(1, min(by_cpu, by_mem, _MAX_AUTO_PARALLEL_JOBS))

    parts: list[str] = []
    if cpu_budget is not None:
        label = f"{int(cpu_budget)}" if float(cpu_budget).is_integer() else f"{cpu_budget:.2f}"
        parts.append(f"{label} CPU{'s' if cpu_budget != 1 else ''}")
    if memory_total is not None:
        mem_text = f"{_format_gib(memory_total)} RAM"
        if memory_available is not None:
            mem_text += f" ({_format_gib(memory_available)} available)"
        parts.append(mem_text)
    if cgroup_max is not None or cgroup_high is not None:
        cg_bits = []
        if cgroup_max is not None:
            cg_bits.append(f"max {_format_gib(cgroup_max)}")
        if cgroup_high is not None:
            cg_bits.append(f"high {_format_gib(cgroup_high)}")
        parts.append("cgroup memory " + ", ".join(cg_bits))
    if swap_used is not None and swap_used >= 256 * 1024 * 1024:
        parts.append(f"swap used {_format_gib(swap_used)}")

    parallel_ok = recommended > 1
    if parallel_ok:
        short_advice = f"up to {recommended} parallel workers fit current headroom"
        guidance = (
            f"Up to {recommended} parallel workers fit current headroom; "
            "keep serial (JOBS=1) when sharing the host with other heavy tasks."
        )
    else:
        short_advice = "prefer serial tests/builds (JOBS=1)"
        guidance = (
            "Prefer serial tests and builds (JOBS=1, avoid make -j and parallel test workers); "
            + ("host or cgroup resources are constrained (" + "; ".join(reasons) + ")." if reasons
               else "host or cgroup resources are constrained.")
        )
    summary_line = (", ".join(parts) + " — " + short_advice) if parts else short_advice

    return {
        "cpu_budget": cpu_budget,
        "memory_total_bytes": memory_total,
        "memory_available_bytes": memory_available,
        "swap_used_bytes": swap_used,
        "cgroup_memory_max_bytes": cgroup_max,
        "cgroup_memory_high_bytes": cgroup_high,
        "cgroup_memory_headroom_bytes": cgroup_headroom,
        "effective_memory_bytes": effective_memory,
        "effective_available_memory_bytes": effective_available,
        "memory_pressure_avg60": mem_pressure,
        "cpu_pressure_avg60": cpu_pressure,
        "recommended_parallel_jobs": recommended,
        "parallel_tests_recommended": parallel_ok,
        "constraint_reasons": reasons,
        "guidance": guidance,
        "summary_line": summary_line,
    }


def inspect_compute_summary(*, proc_root: str = "/proc") -> dict[str, object]:
    """Observe current CPU, RAM, cgroup limits, and safe concurrency guidance."""
    limits = inspect_workload_limits(proc_root=proc_root)
    return summarize_workload_limits(limits, proc_root=proc_root)
