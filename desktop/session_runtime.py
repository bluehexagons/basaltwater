"""Private control channel for the one desktop owned by the setup account.

Sesman owns display creation and authentication. This process is its window
manager: it owns the desktop process group and accepts local same-UID requests.
It is deliberately not a boot service and never restarts a logged-out desktop.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import pwd
import re
import secrets
import signal
import socket
import struct
import subprocess
import sys
import time
from typing import Any, Iterator, TYPE_CHECKING

from desktop import control_state
from desktop.observations import (
    CaptureObservation, DEFAULT_CAPTURE_MAX_AGE_SECONDS, capture_freshness,
    validate_active_observation, validate_capture_max_age, validate_observation_option,
)
from desktop.receipts import DesktopRequestError, input_failure, input_snapshot
from lib.lazy_imports import lazy_names
from lib.validation import validate_filesystem_path
from lib.validators import validate_username

if TYPE_CHECKING:
    from desktop import accessibility, physical_keys, team_lease

__getattr__, _lazy = lazy_names(globals(), {
    "accessibility": ("desktop.accessibility", None),
    "physical_keys": ("desktop.physical_keys", None),
    "team_lease": ("desktop.team_lease", None),
})

CONFIG_PATH = Path("/etc/basaltwater/desktop.json")
SESSION_COMMANDS = {
    "xfce": ["xfce4-session"],
    "i3": ["i3"],
    "cinnamon": ["cinnamon-session"],
    "lxqt": ["startlxqt"],
}
MAX_MESSAGE = 65536
START_REQUEST_TIMEOUT = 30
START_READY_TIMEOUT = 30
BROWSER_CONTROL_TIMEOUT = 45
INPUT_TIMEOUT = 8
# Physical key presses switch the keymap applications see. Give it back soon.
PHYSICAL_KEYS_IDLE = 5
INPUT_UNCERTAIN = ("Desktop input completion is uncertain; a prefix or partial chord may have arrived. "
                   "Inspect the desktop and modifier state before further input; do not replay this request.")


def input_deadline(payload: dict[str, Any]) -> float:
    """Cap input admission, probes and injection with one monotonic budget."""
    now = time.monotonic()
    deadline = payload.get("deadline", now + INPUT_TIMEOUT)
    try:
        valid = type(deadline) in (int, float) and math.isfinite(deadline)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("Input deadline must be a finite absolute monotonic time")
    if deadline <= now:
        raise ValueError("Desktop input deadline expired; request was not started")
    return min(deadline, now + INPUT_TIMEOUT)


def input_remaining(deadline: float, maximum: float = INPUT_TIMEOUT) -> float:
    budget = deadline - time.monotonic()
    if budget <= 0:
        raise ValueError("Desktop input deadline expired; no further input was sent")
    return min(maximum, budget)


def request_deadline(payload: dict[str, Any]) -> float | None:
    """Honor an optional controller budget for observations and handoff too."""
    if "deadline" not in payload:
        return None
    deadline = payload["deadline"]
    try:
        valid = type(deadline) in (int, float) and math.isfinite(deadline)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("Desktop request deadline must be a finite monotonic timestamp")
    request_remaining(deadline)
    return min(deadline, time.monotonic() + 30)


def request_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("Desktop request deadline expired; inspect before further actions")
    return min(30, remaining)


def configuration() -> dict[str, Any]:
    """Read the root-owned machine desktop declaration."""
    try:
        info = CONFIG_PATH.lstat()
    except FileNotFoundError as exc:
        raise RuntimeError("Shared desktop is not configured; rerun VM setup with --desktop xfce") from exc
    if not CONFIG_PATH.is_file() or CONFIG_PATH.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("Unsafe desktop configuration")
    config = json.loads(CONFIG_PATH.read_text())
    if (not isinstance(config, dict) or config.get("version") != 1
            or not isinstance(config.get("desktop"), str)
            or config["desktop"] not in SESSION_COMMANDS):
        raise ValueError("Unsupported desktop configuration")
    owner = config.get("username", "")
    if not isinstance(owner, str) or not validate_username(owner) or pwd.getpwnam(owner).pw_uid != os.getuid() or os.getuid() == 0:
        raise PermissionError("Run desktop commands as the configured non-root desktop account")
    return config


def runtime_directory() -> Path:
    """Use logind's private runtime directory, never a caller-selected path."""
    parent = Path(f"/run/user/{os.getuid()}")
    info = parent.lstat()
    if parent.is_symlink() or not parent.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("A private logind runtime directory is required")
    path = parent / "basaltwater-desktop"
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or not path.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("Unsafe desktop runtime directory")
    return path


@contextlib.contextmanager
def session_lock(name: str) -> Iterator[None]:
    fd = os.open(runtime_directory() / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + START_REQUEST_TIMEOUT + START_READY_TIMEOUT + 30
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Desktop operation is busy; retry after it finishes")
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def receive(connection: socket.socket, *, deadline: float | None = None) -> dict[str, Any]:
    data = bytearray()
    while not data.endswith(b"\n"):
        if deadline is not None:
            connection.settimeout(request_remaining(deadline))
        part = connection.recv(4096)
        if not part:
            raise ValueError("Incomplete desktop request")
        data.extend(part)
        if len(data) > MAX_MESSAGE:
            raise ValueError("Desktop request is too large")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("Desktop request must be an object")
    return value


def request(payload: dict[str, Any]) -> dict[str, Any]:
    is_input = payload.get("action") == "input"
    attempted = False
    try:
        deadline = input_deadline(payload) if is_input else request_deadline(payload)
        if deadline is not None:
            payload = {**payload, "deadline": deadline}
        configuration()
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(30 if deadline is None else request_remaining(deadline))
            connection.connect(str(runtime_directory() / "control.sock"))
            wired = (
                _lazy("team_lease").wire_request(payload)
                if os.environ.get("BASALTW_DESKTOP_LEASE_FILE") or "team_lease" in globals()
                else payload
            )
            data = json.dumps(wired).encode() + b"\n"
            if deadline is not None:
                connection.settimeout(request_remaining(deadline))
            attempted = True
            connection.sendall(data)
            result = receive(connection) if deadline is None else receive(connection, deadline=deadline)
    except (ValueError, RuntimeError, OSError) as exc:
        if is_input:
            if attempted:
                exc.add_note(INPUT_UNCERTAIN)
            context = {key: payload[key] for key in ("generation", "observation_id") if key in payload}
            receipt = input_failure(exc, context, stage="transport" if attempted else "before-input")
            if attempted:
                receipt["reason"] = "transport-failed"
            receipt["error"] = "\n".join([str(exc), *getattr(exc, "__notes__", [])])
            exc.receipt = receipt
        raise
    if result.get("error"):
        raise DesktopRequestError(result)
    return result


def status(*, include_control: bool = True, deadline: float | None = None) -> dict[str, Any]:
    config = configuration()
    try:
        return request({"action": "status", **({"deadline": deadline} if deadline is not None else {})})
    except (FileNotFoundError, ConnectionRefusedError):
        return {"state": "stopped", "desktop": config["desktop"], "username": config["username"],
                "observation_id": None, "capture_freshness": capture_freshness(),
                **(control_state.status() if include_control else {})}


def set_control(mode, *, seconds=control_state.DEFAULT_OVERRIDE_SECONDS, human_approved=False):
    configuration()
    # Persist before contacting the serialized supervisor: an in-flight text
    # request must see revocation between characters, not after it completes.
    current = control_state.change(mode, seconds=seconds, human_approved=human_approved)
    try:
        return request({"action": "status"})
    except (FileNotFoundError, ConnectionRefusedError):
        return {"state": "stopped", **current}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        # Permission was saved even if the separate health observation failed.
        return {"state": "unknown", **current, "detail": f"Control saved; backend status unavailable: {exc}"}


def start() -> dict[str, Any]:
    """Authenticate to sesman with Unix peer credentials, never a saved password."""
    configuration()
    with session_lock("start.lock"):
        # The confined browser gateway has no writable home. A stopped
        # display needs no local permission read to start its supervisor.
        current = status(include_control=False)
        if current["state"] == "running":
            return current
        if current["state"] not in {"stopped", "starting"}:
            raise RuntimeError("Desktop is changing state; inspect status before retrying")
        startup_failed = False
        if current["state"] == "stopped":
            try:
                result = subprocess.run(
                    # Native media editors can require more than 720px height.
                    ["xrdp-sesrun", "-t", "Xorg", "-g", "1600x900", "-b", "32"],
                    capture_output=True, text=True, timeout=START_REQUEST_TIMEOUT, check=False,
                )
                startup_failed = result.returncode != 0
            except subprocess.TimeoutExpired:
                startup_failed = True
            # A human can win the login race before our control socket appears.
            # Even a failed/timed-out sesrun request may have created a session.
        deadline = time.monotonic() + START_READY_TIMEOUT
        while time.monotonic() < deadline:
            current = status(include_control=False)
            if current["state"] == "running":
                return current
            time.sleep(0.2)
        reason = "Desktop startup request failed" if startup_failed else "Desktop did not become ready"
        raise RuntimeError(f"{reason}; run 'basaltwater desktop status' and inspect xrdp-sesman and the per-session Xorg log")


def run_tool(argv: list[str], *, timeout: float = 8) -> str:
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"{argv[0]} failed: {result.stderr.strip()[:500]}")
    return result.stdout.strip()


def geometry(*, timeout: float = 3) -> list[int]:
    output = run_tool(["xdotool", "getdisplaygeometry"], timeout=timeout)
    parts = output.split()
    if len(parts) != 2 or not all(part.isdecimal() for part in parts):
        raise RuntimeError("Could not determine desktop geometry")
    return [int(part) for part in parts]


def window_manager_ready() -> bool:
    """Require an EWMH window manager, not merely an accepting X server."""
    try:
        value = run_tool(["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"], timeout=3)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False
    return re.search(r"window id # 0x[1-9a-fA-F][0-9a-fA-F]*", value) is not None


def window_ids(property_name: str = "_NET_CLIENT_LIST_STACKING", *, fallback: bool = True) -> list[str]:
    """Read typed WM metadata; unavailable properties never prove absence."""
    properties = ((property_name, "_NET_CLIENT_LIST") if fallback and property_name == "_NET_CLIENT_LIST_STACKING"
                  else (property_name,))
    for candidate in properties:
        try:
            value = run_tool(["xprop", "-root", candidate], timeout=3)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            continue
        match = re.fullmatch(
            rf"{re.escape(candidate)}\(WINDOW\): window id #(?: (0x[0-9a-fA-F]+(?:, 0x[0-9a-fA-F]+)*))?",
            value,
        )
        if match is None:
            continue
        ids = [hex(int(item, 16)) for item in match[1].split(", ")] if match[1] else []
        if candidate == "_NET_ACTIVE_WINDOW":
            active = [item for item in ids if item != "0x0"]
            if not ids or len(active) > 1:
                continue
            return active
        if "0x0" not in ids:
            return ids
    raise RuntimeError(
        f"Desktop window metadata unavailable ({', '.join(properties)}); inspect the window manager"
    )


def windows_above(window: dict[str, Any]) -> list[dict[str, Any]]:
    """List visible windows drawn over this one. Only a stacking list can establish that order."""
    ids = window_ids(fallback=False)
    if window["id"] not in ids:
        raise RuntimeError("Window closed or changed during capture; list windows again")
    left, top = window["origin"]
    right, bottom = left + window["geometry"][0], top + window["geometry"][1]
    above = []
    for window_id in ids[ids.index(window["id"]) + 1:]:
        try:
            other = window_details(window_id)
            hints = run_tool(["xprop", "-id", window_id, "_NET_FRAME_EXTENTS", "_GTK_FRAME_EXTENTS",
                              "WM_TRANSIENT_FOR"], timeout=3)
        except RuntimeError:
            if window_is_gone(window_id):
                continue
            raise
        if not other["visible"]:
            continue
        # The client area excludes decorations and can include an invisible GTK shadow.
        frame = [0, 0, 0, 0]
        for name, sign in (("_NET_FRAME_EXTENTS", 1), ("_GTK_FRAME_EXTENTS", -1)):
            match = re.search(rf"^{name}\(CARDINAL\) = (\d+), (\d+), (\d+), (\d+)$", hints, re.MULTILINE)
            if match:
                frame = [size + sign * int(value) for size, value in zip(frame, match.groups())]
        x, y = other["origin"]
        width, height = other["geometry"]
        if (x - frame[0] < right and x + width + frame[1] > left
                and y - frame[2] < bottom and y + height + frame[3] > top):
            parent = re.search(r"^WM_TRANSIENT_FOR\(WINDOW\): window id # (0x[0-9a-fA-F]+)$", hints, re.MULTILINE)
            # Some toolkits, including Tk, publish no PID but still name a dialog's parent.
            same_application = (window["pid"] is not None and other["pid"] == window["pid"]
                                or parent is not None and int(parent[1], 16) == int(window["id"], 16))
            above.append({"id": other["id"], "title": other["title"], "same_application": same_application,
                          "system_window": other["system_window"]})
    return above


def window_details(window_id: str) -> dict[str, Any]:
    value = run_tool(["env", "LC_ALL=C.UTF-8", "xwininfo", "-id", window_id], timeout=3)
    fields = {}
    for name in ("Absolute upper-left X", "Absolute upper-left Y", "Width", "Height"):
        match = re.search(rf"^\s*{name}:\s*(-?\d+)\s*$", value, re.MULTILINE)
        if match is None:
            raise RuntimeError("Could not inspect application window geometry")
        fields[name] = int(match[1])
    title = re.search(r'^xwininfo: Window id: \S+ "(.*)"$', value, re.MULTILINE)
    properties = run_tool(["xprop", "-id", window_id, "_NET_WM_PID", "WM_CLASS", "_NET_WM_WINDOW_TYPE"], timeout=3)
    pid = re.search(r"_NET_WM_PID\(CARDINAL\) = (\d+)", properties)
    wm_class = re.search(r'^WM_CLASS\(STRING\) = (.*)$', properties, re.MULTILINE)
    name = title[1] if title else ""
    pid_value = int(pid[1]) if pid else None
    class_value = wm_class[1] if wm_class else ""
    identity = hashlib.sha256(json.dumps([window_id, pid_value, class_value, name]).encode()).hexdigest()[:24]
    return {"id": window_id, "title": name, "pid": pid_value, "class": class_value,
            "identity": identity,
            "system_window": any(kind in properties for kind in ("_NET_WM_WINDOW_TYPE_DESKTOP", "_NET_WM_WINDOW_TYPE_DOCK")),
            "origin": [fields["Absolute upper-left X"], fields["Absolute upper-left Y"]],
            "geometry": [fields["Width"], fields["Height"]],
            "visible": re.search(r"Map State:\s*IsViewable", value) is not None}


def normalize_window_id(selected: Any) -> str:
    if not isinstance(selected, str) or not re.fullmatch(r"(?:0x[0-9a-fA-F]+|[0-9]+)", selected):
        raise ValueError("Window ID must be decimal or hexadecimal")
    return hex(int(selected, 16 if selected.startswith("0x") else 10))


def window_is_gone(window_id: str) -> bool:
    """Only a missing-resource error from X11 proves exact window absence."""
    try:
        run_tool(["env", "LC_ALL=C", "xwininfo", "-id", window_id], timeout=3)
    except RuntimeError as exc:
        detail = str(exc)
        return (
            re.match(r"env failed: X Error: (?:9: Bad Drawable|3: Bad Window)\n", detail) is not None
            and f"  ResourceID in failed request: {window_id}" in detail.splitlines()
            and detail.endswith(f"xwininfo: error: No such window with id {window_id}.")
        )
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def change_window(payload: dict[str, Any]) -> dict[str, Any]:
    """Request normal WM operations, never destroy an X client or its process."""
    selected = normalize_window_id(payload.get("window"))
    if selected not in window_ids():
        raise ValueError("Window closed; list windows again")
    window = window_details(selected)
    if window["system_window"]:
        raise ValueError("Desktop and panel windows cannot be controlled as applications")
    if payload.get("identity") != window["identity"]:
        raise ValueError("Window identity changed; list windows again")
    operation = payload.get("operation")
    if operation == "focus":
        argv = ["wmctrl", "-ia", selected]
    elif operation == "close":
        argv = ["wmctrl", "-ic", selected]
    elif operation == "minimize":
        argv = ["xdotool", "windowminimize", selected]
    elif operation in ("maximize", "restore"):
        mode = "add" if operation == "maximize" else "remove"
        argv = ["wmctrl", "-ir", selected, "-b", f"{mode},maximized_vert,maximized_horz"]
    elif operation in ("move", "resize"):
        width, height = geometry()
        names = ("x", "y") if operation == "move" else ("width", "height")
        first, second = (payload.get(name) for name in names)
        lower = 0 if operation == "move" else 1
        if (type(first) is not int or type(second) is not int
                or not lower <= first <= width or not lower <= second <= height
                or (operation == "move" and (first == width or second == height))):
            raise ValueError("Window coordinates or dimensions are outside the desktop")
        placement = f"0,{first},{second},-1,-1" if operation == "move" else f"0,-1,-1,{first},{second}"
        argv = ["wmctrl", "-ir", selected, "-e", placement]
    else:
        raise ValueError("Unknown window operation")
    run_tool(argv)
    if operation == "restore":
        run_tool(["wmctrl", "-ia", selected])
    return {"requested": operation, "window": selected, "identity": window["identity"]}


def capture_window(payload: dict[str, Any]) -> dict[str, Any] | None:
    selected = payload.get("window")
    active = payload.get("active_window", False)
    if type(active) is not bool or (active and selected is not None):
        raise ValueError("Choose either a window ID or the active window")
    if active:
        ids = window_ids("_NET_ACTIVE_WINDOW")
        if not ids:
            raise ValueError("No active application window")
        selected = ids[0]
    if selected is None:
        return None
    selected = normalize_window_id(selected)
    if selected not in window_ids():
        raise ValueError("Window is no longer managed by this desktop; list windows again")
    window = window_details(selected)
    if not window["visible"]:
        raise ValueError("Window is minimized or hidden; make it visible before capture")
    return window


def _png_pixel_sha256(fd: int, expected_geometry: list[int]) -> str | None:
    """Hash decoded 8-bit RGBA pixels of a captured PNG to match native receipts."""
    from desktop.evidence import CAPTURE_BYTES_LIMIT

    size = os.fstat(fd).st_size
    if size <= 24 or size > CAPTURE_BYTES_LIMIT:
        return None
    chunks = []
    offset = 0
    while offset < size:
        block = os.pread(fd, min(1024 * 1024, size - offset), offset)
        if not block:
            break
        chunks.append(block)
        offset += len(block)
    raw = b"".join(chunks)
    if len(raw) != size:
        return None
    width, height = expected_geometry
    try:
        from PIL import Image
    except ImportError:
        from desktop import png_regions
        try:
            dec_w, dec_h, channels, pixels = png_regions.decode_samples(
                raw, max_pixels=32 * 1024 * 1024, max_bytes=CAPTURE_BYTES_LIMIT, accelerate=False,
            )
        except ValueError:
            return None
        if [dec_w, dec_h] != [width, height]:
            raise RuntimeError("Capture pixel dimensions do not match PNG header")
        if channels == 3:
            rgba = bytearray(dec_w * dec_h * 4)
            rgba[0::4] = pixels[0::3]
            rgba[1::4] = pixels[1::3]
            rgba[2::4] = pixels[2::3]
            rgba[3::4] = b"\xff" * (dec_w * dec_h)
            return hashlib.sha256(rgba).hexdigest()
        return hashlib.sha256(pixels).hexdigest()
    previous_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = 32 * 1024 * 1024
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
            if list(image.size) != [width, height]:
                raise RuntimeError("Capture pixel dimensions do not match PNG header")
            rgba = image.convert("RGBA").tobytes()
            return hashlib.sha256(rgba).hexdigest()
    except (Image.DecompressionBombError, SyntaxError, OSError):
        return None
    finally:
        Image.MAX_IMAGE_PIXELS = previous_max


class DesktopSession:
    """Serialize bounded GUI operations and keep launches in the desktop group."""

    def __init__(self, config: dict[str, Any], process: subprocess.Popen[Any]):
        self.config = config
        self.process = process
        self.generation = secrets.token_hex(16)
        self.browser_pause: str | None = None
        self.browser_pause_until = 0.0
        self.browser_control_revision: str | None = None
        self.maintenance = False
        self.children: list[subprocess.Popen[Any]] = []
        self.launches: dict[str, subprocess.Popen[Any]] = {}
        self.elements: dict[str, dict[str, Any]] = {}
        self.control_revision = control_state.status()["control_revision"]
        self.observation: CaptureObservation | None = None
        self.pixel_digest: str | None = None
        self.capture_region: list[int] | None = None
        self.capture_geometry: list[int] | None = None
        self.evidence = None
        self.last_evidence = None
        self.evidence_error = None
        self.last_input = None
        self.physical_keys_until: float | None = None

    def select_keys(self, layout: str, *, timeout: float = 5) -> None:
        """Choose the layout of injected keys only; a person's keyboard keeps its own."""
        previous = self.physical_keys_until
        # Record ownership first so that a failed or partial switch is still undone.
        self.physical_keys_until = time.monotonic() + PHYSICAL_KEYS_IDLE
        try:
            run_tool(["/usr/bin/python3", str(Path(__file__).with_name("physical_keys.py")), layout], timeout=timeout)
        except RuntimeError as exc:
            if _lazy("physical_keys").UNAVAILABLE in str(exc):
                self.physical_keys_until = previous  # Ordinary keys still work.
            raise
        if layout == "session":
            self.physical_keys_until = None

    def expire_physical_keys(self) -> None:
        """Restore the session layout after a pause or as soon as control changes."""
        if self.physical_keys_until is None:
            return
        try:
            if (time.monotonic() < self.physical_keys_until
                    and control_state.status()["agent_control"] == "enabled"):
                return
            self.select_keys("session")
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"Could not restore the session key layout: {exc}", file=sys.stderr, flush=True)

    def sync_control(self):
        current = control_state.status()
        if self.control_revision != current["control_revision"]:
            self.elements.clear()
            self.observation = None
            self.control_revision = current["control_revision"]
        return current

    def snapshot_status(self) -> dict[str, Any]:
        self.expire_browser_control()
        state = "stopping" if self.process.poll() is not None else "starting"
        size = None
        detail = None
        if state != "stopping":
            ready = window_manager_ready()
            try:
                size = geometry()
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                detail = str(exc)
            if ready and size is not None:
                state = "running"
        result = {
            "state": state,
            "generation": self.generation, "desktop": self.config["desktop"],
            "username": self.config["username"], "display": os.environ["DISPLAY"],
            "geometry": size, **self.sync_control(),
            "browser_pause": self.browser_pause,
            "pid": self.process.pid,
            "control_active": False,
            "input_capabilities": ["observation-input", "server-paced-text", "keycode"],
            "capabilities": ["supervised-development", "manual-evidence", "receipt-mapping", "recorded-playtest",
                             "disposable-browser", "safe-window-capture", "frame-timestamps",
                             _lazy("team_lease").CAPABILITY],
            "observation_id": self.observation.id if self.observation is not None and state == "running" else None,
            "capture_freshness": self.observation.freshness() if self.observation is not None and state == "running"
                                 else capture_freshness(),
            "image_origin": self.observation.region[:2] if self.observation else None,
            "image_geometry": self.observation.region[2:] if self.observation else None,
            "coordinate_space": "desktop",
            "evidence": str(self.evidence.path) if self.evidence else self.last_evidence,
            "evidence_recording": self.evidence is not None,
            "evidence_capacity": self.evidence.capacity() if self.evidence else None,
            "evidence_error": self.evidence_error,
        }
        if detail:
            result["detail"] = detail
        return result

    def expire_browser_control(self) -> None:
        """Expire a browser connection without changing the human's durable choice."""
        if self.browser_pause is not None:
            current = control_state.status()
            if (time.monotonic() >= self.browser_pause_until
                    or current["agent_control"] != "human-override"
                    or current["control_revision"] != self.browser_control_revision):
                self.release_browser_control()

    def release_browser_control(self) -> None:
        self.browser_pause = None
        self.browser_pause_until = 0.0
        self.browser_control_revision = None

    def logout(self) -> dict[str, Any]:
        """Request normal logout, allowing applications to ask about unsaved work."""
        commands = {
            "xfce": ["xfce4-session-logout", "--logout"],
            "i3": ["i3-msg", "exit"],
            "cinnamon": ["cinnamon-session-quit", "--logout"],
            "lxqt": ["lxqt-leave", "--logout"],
        }
        self.children.append(subprocess.Popen(commands[self.config["desktop"]], process_group=self.process.pid))
        return {"logout_requested": True, "generation": self.generation}

    def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload)
        if payload.get("action") == "screenshot":
            payload["related_input_id"] = self.last_input.get("input_id") if self.last_input else None
        try:
            result = self.dispatch(payload)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            receipt = getattr(exc, "receipt", {"error": str(exc)})
            if payload.get("action") == "input":
                self.last_input = input_snapshot(receipt)
            self.record_evidence(payload, receipt)
            exc.receipt = receipt
            raise
        if payload.get("action") == "input":
            self.last_input = input_snapshot(result)
        self.record_evidence(payload, result)
        return result

    def record_evidence(self, payload: dict, result: dict) -> None:
        if self.evidence:
            try:
                self.evidence.event(payload, result)
            except (OSError, ValueError, RuntimeError):
                self.evidence_error = "Evidence checkpoint failed; inspect its private artifact"
            result["evidence_capacity"] = self.evidence.capacity()
        if self.evidence_error:
            result["evidence_error"] = self.evidence_error

    def close(self) -> None:
        if self.evidence:
            try:
                self.last_evidence = str(self.evidence.path)
                self.evidence.finish(self.launches, reason="helper-stopped")
            except (OSError, ValueError, RuntimeError):
                self.evidence_error = "Evidence checkpoint failed; inspect its private artifact"
            self.evidence = None

    def dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("action") != "input":
            return self._handle(payload)
        # Worker-owned identities/stages cannot be supplied by a caller.
        payload = {**payload, "input_id": secrets.token_hex(16), "_dispatch_stage": "before-input",
                   "_input_receipt": {"input_received_at": datetime.now(timezone.utc).isoformat(),
                                      "input_received_monotonic_ns": time.monotonic_ns()}}
        payload.pop("_submitted_characters", None)
        try:
            return self._handle(payload)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            receipt = input_failure(exc, payload, stage=payload["_dispatch_stage"])
            if "_submitted_characters" in payload:
                submitted = payload["_submitted_characters"]
                unknown = payload["_dispatch_stage"] == "input-dispatch"
                receipt.update(submitted_characters=submitted, completion_unknown=unknown,
                               input_delivery="unknown" if unknown else "partial" if submitted else "not-sent")
            receipt["error"] = "\n".join([str(exc), *getattr(exc, "__notes__", [])])
            exc.receipt = receipt
            raise

    def _handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        validate_observation_option(payload)
        deadline = input_deadline(payload) if payload.get("action") == "input" else request_deadline(payload)
        self.sync_control()
        self.expire_browser_control()
        action = payload.get("action")
        if action == "status":
            return self.snapshot_status()
        browser_actions = ("browser-take", "browser-refresh", "browser-release", "browser-logout")
        if action in browser_actions or (action == "control" and "generation" in payload):
            # Remote human handoffs must not act on a replacement desktop.
            # The local human control UI can still target the current one.
            if payload.get("generation") != self.generation:
                raise ValueError("Desktop session changed; inspect it again")
            # Cleanup is conditional on ownership and generation, even after
            # resizing or while the window manager is shutting down.
            if action == "browser-release":
                if self.browser_pause is not None and payload.get("pause_token") == self.browser_pause:
                    self.release_browser_control()
                return self.snapshot_status()
            snapshot = self.snapshot_status()
            if snapshot["state"] != "running":
                raise RuntimeError("Desktop is not ready for control handoff")
            if (action in browser_actions or "geometry" in payload) and payload.get("geometry") != snapshot["geometry"]:
                raise ValueError("Desktop geometry changed; inspect it again")
        if action in browser_actions:
            token = payload.get("pause_token")
            if action == "browser-take" and self.browser_pause is None and token is None:
                current = control_state.change("human-override", seconds=payload.get("override_seconds", 900),
                                               human_approved=payload.get("human_approved", False))
                self.browser_pause = secrets.token_hex(16)
                self.browser_control_revision = current["control_revision"]
                self.elements.clear()
            elif self.browser_pause is None or token != self.browser_pause:
                raise ValueError("Browser control expired or belongs to another connection")
            self.browser_pause_until = time.monotonic() + BROWSER_CONTROL_TIMEOUT
            if action == "browser-logout":
                return self.logout()
            return self.snapshot_status()
        if action == "control":
            control_state.change(payload.get("mode"), seconds=payload.get("seconds", 900),
                                 human_approved=payload.get("human_approved", False))
            self.release_browser_control()
            self.elements.clear()
            return self.snapshot_status()
        if payload.get("generation") != self.generation:
            raise ValueError("Desktop session changed; inspect it again")
        if self.process.poll() is not None:
            raise RuntimeError("Desktop is stopping")
        if action == "maintenance-logout":
            # Setup may request normal logout without changing durable permission.
            self.maintenance = True
            self.release_browser_control()
            self.elements.clear()
            self.observation = None
            return self.logout()
        if action == "evidence":
            from desktop.evidence import Recorder
            operation = payload.get("operation")
            if operation == "start":
                if self.evidence:
                    raise DesktopRequestError({"error": "Evidence recording is already active; inspect or finish it first",
                                               "reason": "recording-active", **self.evidence.capacity()})
                self.evidence = Recorder(payload.get("project"), self.generation, launches=self.launches)
                self.evidence_error = None
                return {"artifact": str(self.evidence.path), "recording": True, "generation": self.generation}
            if operation == "finish":
                if not self.evidence:
                    raise ValueError("No evidence recording is active")
                result = self.evidence.finish(self.launches)
                self.last_evidence = str(self.evidence.path)
                self.evidence = None
                return result
            raise ValueError("Evidence operation must be start or finish")
        if action == "development":
            from desktop.debian_development import handle_task
            options = payload.get("options", {})
            preview = isinstance(options, dict) and options.get("dry_run") is True
            if self.maintenance or self.snapshot_status()["state"] != "running":
                raise RuntimeError("Desktop is not ready for development tasks")
            if payload.get("operation") != "doctor" and not preview:
                control_state.require_enabled(payload)
                if self.physical_keys_until is not None:
                    self.select_keys("session")  # Some toolkits choose key tables at launch.
                self.elements.clear()
                self.observation = None
            if payload.get("operation") == "playtest":
                return handle_task(payload, self.generation, recorder=self.evidence)
            return handle_task(payload, self.generation)
        if action == "inspect":
            result = _lazy("accessibility").worker_request({**payload, "operation": "inspect"})
            for row in result["elements"]:
                self.elements[row["ref"]] = {"pid": result["pid"], "name": row["name"],
                    "role": row["role"], "observed_at": time.monotonic()}
            while len(self.elements) > 512:
                del self.elements[next(iter(self.elements))]
            return {**result, "generation": self.generation}
        if action == "windows":
            windows = []
            try:
                ids = window_ids()
            except RuntimeError as exc:
                result = {"generation": self.generation, "windows": [], "truncated": True,
                          "active_window": None, "coverage": "unavailable", "detail": str(exc)}
                # XFWM can remove both client lists when its last window closes.
                if "verify_absent_window" in payload:
                    window_id = normalize_window_id(payload["verify_absent_window"])
                    if window_is_gone(window_id):
                        result["absent_window"] = window_id
                return result
            deadline = time.monotonic() + 10
            inspected = 0
            incomplete = False
            for window_id in ids[:64]:
                if time.monotonic() >= deadline:
                    break
                inspected += 1
                try:
                    windows.append(window_details(window_id))
                except (RuntimeError, OSError, subprocess.SubprocessError):
                    incomplete = True
                    continue  # A window may close while we enumerate it.
            active = window_ids("_NET_ACTIVE_WINDOW")
            return {"generation": self.generation, "windows": windows, "truncated": incomplete or len(ids) > inspected,
                    "active_window": active[0] if active else None}
        if action == "launch-status":
            launch = payload.get("launch")
            if not isinstance(launch, str) or launch not in self.launches:
                raise ValueError("Unknown application launch in this session")
            process = self.launches[launch]
            code = process.poll()
            return {"generation": self.generation, "launch": launch, "pid": process.pid,
                    "state": "running" if code is None else "exited", "returncode": code}
        if action == "screenshot":
            started = time.monotonic()
            revision = self.control_revision
            max_age = validate_capture_max_age(payload.get("max_age_seconds", DEFAULT_CAPTURE_MAX_AGE_SECONDS))
            if payload.get("control_revision", revision) != revision:
                raise ValueError("Desktop control changed; observe again")
            window = capture_window(payload)
            require_active = payload.get("require_active", False)
            if type(require_active) is not bool:
                raise ValueError("require_active must be boolean")
            if require_active and window is None:
                raise ValueError("require_active requires a selected window")
            path = payload.get("output")
            if not isinstance(path, str):
                raise ValueError("Screenshot output path is required")
            validate_filesystem_path(path)
            if any(char in path for char in ("%", "$", "\\")):
                raise ValueError("Screenshot paths cannot contain scrot format characters: %, $, or backslash")
            output = Path(path)
            if not output.is_absolute() or output.suffix.lower() != ".png":
                raise ValueError("Screenshot output must be an absolute PNG path")
            desktop_geometry = geometry()
            if window:
                x, y = window["origin"]
                width, height = window["geometry"]
                if (x < 0 or y < 0 or x + width > desktop_geometry[0]
                        or y + height > desktop_geometry[1]):
                    raise ValueError(
                        "Window extends beyond the desktop; move or resize it fully "
                        "on screen before capture. If its minimum size is too large, "
                        "hide editor panels or use a larger desktop resolution."
                    )
                if require_active:
                    active = window_ids("_NET_ACTIVE_WINDOW")
                    if active != [window["id"]]:
                        raise DesktopRequestError({
                            "issue": "window_not_active",
                            "active_window": active[0] if active else None,
                            "effect": "none",
                            "error": (
                                "The selected window is not active. No capture was made. "
                                "Check who is using the desktop, then focus it with `basaltw desktop window focus`."
                            ),
                        })
                # Read the screen instead of raising the window: a person may be
                # using another one, and taking focus would hide a lost focus.
                above = windows_above(window)
                hidden_by = [other for other in above
                             if not other["system_window"] and not other["same_application"]]
                if hidden_by:
                    raise ValueError(
                        f"Window is covered by {hidden_by[-1]['title']!r} ({hidden_by[-1]['id']}). Capture does not "
                        "raise windows. Inspect the covering window, or use 'window focus' if taking focus is in scope."
                    )
            # Refuse overwrite and symlinks; create a private file before capture.
            fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            try:
                options = ["--autoselect", ",".join(map(str, window["origin"] + window["geometry"]))] if window else []
                run_tool(["scrot", "--overwrite", *options, str(output)])
                frame_received_at = datetime.now(timezone.utc).isoformat()
                frame_received_monotonic_ns = time.monotonic_ns()
                from desktop.evidence import capture_digest
                with os.fdopen(os.open(output, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as captured:
                    header = captured.read(24)
                    artifact_digest = capture_digest(captured.fileno())
                    if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
                        raise RuntimeError("Desktop capture did not produce a PNG")
                    captured_geometry = list(struct.unpack(">II", header[16:24]))
                    expected = window["geometry"] if window else desktop_geometry
                    if captured_geometry != expected:
                        raise RuntimeError("Desktop or window resized during capture; take a new screenshot")
                    pixel_digest = _png_pixel_sha256(captured.fileno(), captured_geometry)
                if window:
                    after = window_details(window["id"])
                    if after != window or windows_above(window) != above:
                        raise RuntimeError("Window changed during capture; take a new screenshot")
                snapshot = self.snapshot_status()
                if snapshot["geometry"] != desktop_geometry:
                    raise RuntimeError("Desktop resized during capture; take a new screenshot")
                if snapshot["control_revision"] != revision:
                    raise RuntimeError("Desktop control changed during capture; take a new screenshot")
            except Exception:
                output.unlink(missing_ok=True)
                raise
            region = window["origin"] + window["geometry"] if window else [0, 0, *desktop_geometry]
            changed = (
                None if pixel_digest is None or self.pixel_digest is None
                else pixel_digest != self.pixel_digest
                     or desktop_geometry != self.capture_geometry
                     or region != self.capture_region
            )
            self.pixel_digest = pixel_digest
            self.capture_region = region
            self.capture_geometry = desktop_geometry
            self.observation = CaptureObservation(started, max_age, desktop_geometry, window=window,
                                                  region=window["origin"] + window["geometry"] if window else None)
            return {**snapshot, "observation_id": self.observation.id,
                    "capture_freshness": self.observation.freshness(),
                    "coordinate_space": "desktop", "image_origin": window["origin"] if window else [0, 0],
                    "image_geometry": captured_geometry,
                    "artifact_sha256": artifact_digest, "pixel_sha256": pixel_digest, "changed": changed,
                    "frame_received_at": frame_received_at,
                    "frame_received_monotonic_ns": frame_received_monotonic_ns,
                    "last_input": self.last_input,
                    "window": window, **({"overlaid_by": above} if window and above else {}),
                    "output": str(output), "captured_at": datetime.now(timezone.utc).isoformat()}
        if action == "handoff":
            process = subprocess.Popen(
                ["/usr/bin/python3", str(Path(__file__).with_name("handoff.py"))],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                process_group=self.process.pid,
            )
            self.children.append(process)
            return {"pid": process.pid, "generation": self.generation, "control_window_requested": True,
                    "window_visibility": "unverified", "ownership_transferred": False,
                    "permission_changed": False, "desktop_preserved": True}
        control_state.require_enabled(payload)
        if self.maintenance:
            raise RuntimeError("Desktop is logging out for setup; finish logout and restart the session")
        observation = self.observation if payload.get("observation_id") is not None else None
        if payload.get("observation_id") is not None:
            validate_active_observation(observation, payload)
        # Retire before dispatch: even a failed mutation may have changed the UI.
        self.observation = None
        if action == "element":
            ref = payload.get("ref")
            observed = self.elements.get(ref) if isinstance(ref, str) else None
            if observed is None or time.monotonic() - observed["observed_at"] > 60:
                raise ValueError("Element reference expired; inspect again")
            self.elements.clear()  # Actions can change the entire accessible tree.
            result = _lazy("accessibility").worker_request({**payload, **observed})
            return {**result, "generation": self.generation}
        self.elements.clear()
        if action == "window":
            return {**change_window(payload), "generation": self.generation}
        if action == "exec":
            argv = payload.get("argv")
            if not isinstance(argv, list) or not argv or not all(isinstance(v, str) and "\0" not in v for v in argv):
                raise ValueError("Application argv must be a nonempty string array")
            cwd = payload.get("cwd")
            if cwd is not None:
                if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                    raise ValueError("Application working directory must be an absolute directory")
                validate_filesystem_path(cwd, must_exist=True)
                if not Path(cwd).is_dir():
                    raise ValueError("Application working directory must be a directory")
            if self.physical_keys_until is not None:
                self.select_keys("session")  # Some toolkits choose key tables at launch.
            process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, process_group=self.process.pid)
            self.children.append(process)
            launch = secrets.token_hex(16)
            self.launches[launch] = process
            while len(self.launches) > 128:
                del self.launches[next(iter(self.launches))]
            return {"pid": process.pid, "generation": self.generation, "launch": launch}
        if action == "logout":
            return self.logout()
        if action == "input":
            return self.input(payload, deadline, observation=observation)
        raise ValueError("Unknown desktop action")

    def input(self, payload: dict[str, Any], deadline: float, *, observation: CaptureObservation | None = None) -> dict[str, Any]:
        """Admit each injection again after probes; never replay uncertain input."""
        attempted = False
        focused_window = None

        def remaining(maximum: float = INPUT_TIMEOUT) -> float:
            return input_remaining(deadline, maximum)

        def inject(argv: list[str], *, paced_text: bool = False) -> str:
            nonlocal attempted, focused_window
            control_state.require_enabled(payload)
            if self.maintenance or self.process.poll() is not None:
                raise RuntimeError("Desktop is stopping")
            if observation is not None:
                observation.validate(payload)
                if payload.get("geometry") != geometry(timeout=remaining(3)):
                    raise ValueError("Desktop geometry changed; capture and inspect again")
                if observation.window is not None:
                    observed_window = observation.window
                    current_window = window_details(observed_window["id"])
                    if focused_window is not None:
                        # Text can add an unsaved marker to the title. After the
                        # first character, use the stable window fields and X focus.
                        current_window = current_window | {"title": observed_window["title"],
                                                           "identity": observed_window["identity"]}
                    if current_window != observed_window:
                        raise ValueError("Observed window changed; capture and inspect again")
                    if window_ids("_NET_ACTIVE_WINDOW") != [observed_window["id"]]:
                        raise ValueError("Observed window must remain active before input")
                    if paced_text and observed_window.get("pid") and observed_window.get("class"):
                        focus = run_tool(["xdotool", "getwindowfocus", "-f"], timeout=remaining(3))
                        if not focus.isascii() or not focus.isdecimal() or int(focus) <= 1:
                            raise ValueError("Could not verify X keyboard focus; capture and inspect again")
                        if focused_window is not None and focus != focused_window:
                            raise ValueError("X keyboard focus changed; capture and inspect again")
                        focused_window = focus
                observation.validate(payload)
                control_state.require_enabled(payload)
                if self.maintenance or self.process.poll() is not None:
                    raise RuntimeError("Desktop is stopping")
            timeout = remaining()
            attempted = True
            payload["_dispatch_stage"] = "input-dispatch"
            if "input_dispatch_at" not in payload["_input_receipt"]:
                payload["_input_receipt"].update(input_dispatch_at=datetime.now(timezone.utc).isoformat(),
                                                   input_dispatch_monotonic_ns=time.monotonic_ns())
            return run_tool(argv, timeout=timeout)

        try:
            if "hold_ms" in payload or "duration" in payload:
                raise ValueError("Debian input does not support hold_ms or duration; use discrete input")
            if payload.get("geometry") != geometry(timeout=remaining(3)):
                raise ValueError("Desktop geometry changed; capture a new screenshot")
            control_state.require_enabled(payload)
            remaining()
            kind = payload.get("kind")
            if not isinstance(kind, str):
                raise ValueError("Unknown desktop input kind")
            from desktop.client import validate_debian_keycodes, validate_text_delay
            validate_text_delay(payload)
            codes = validate_debian_keycodes(payload)
            if kind in ("text", "key") and self.physical_keys_until is not None:
                self.select_keys("session", timeout=remaining(5))
            if kind == "text":
                text = payload.get("text")
                if not isinstance(text, str) or len(text) > 1024 or "\0" in text:
                    raise ValueError("Text must contain at most 1024 characters")
                # Do not clear/restore modifiers held by a human. xdotool has
                # no per-request ownership receipt for restoration or cleanup.
                delay = payload.get("delay_ms")
                if delay is None:
                    inject(["xdotool", "type", "--delay", "1", "--", text])
                else:
                    payload["_submitted_characters"] = 0
                    for index, character in enumerate(text):
                        if index:
                            time.sleep(min(delay / 1000, remaining()))
                        # Even without a token, recheck resize between characters.
                        if payload.get("geometry") != geometry(timeout=remaining(3)):
                            raise ValueError("Desktop geometry changed; capture and inspect again")
                        inject(["xdotool", "type", "--delay", "1", "--", character], paced_text=True)
                        payload["_submitted_characters"] += 1
                        payload["_dispatch_stage"] = "between-characters"
            elif kind == "key":
                key = payload.get("key")
                if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_+]{1,100}", key):
                    raise ValueError("Invalid key chord")
                inject(["xdotool", "key", key])
            elif codes is not None:
                self.select_keys("physical", timeout=remaining(5))
                inject(["/usr/bin/python3", str(Path(__file__).with_name("physical_keys.py")), "tap", *map(str, codes)])
                self.physical_keys_until = time.monotonic() + PHYSICAL_KEYS_IDLE
            elif kind in {"click", "move"}:
                width, height = payload["geometry"]
                x, y = payload.get("x"), payload.get("y")
                if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
                    raise ValueError("Pointer coordinates are outside the desktop")
                button = payload.get("button", 1)
                if kind == "click" and (type(button) is not int or button not in range(1, 8)):
                    raise ValueError("Button must be 1 through 7 (4–7 scroll)")
                # --sync waits for a position change and hangs on a no-op move.
                # Query on the same X connection to flush the move and verify
                # its destination before any click, without waiting for motion.
                location = inject(["xdotool", "mousemove", str(x), str(y),
                                     "getmouselocation", "--shell"])
                actual_x = re.search(r"^X=(\d+)$", location, re.MULTILINE)
                actual_y = re.search(r"^Y=(\d+)$", location, re.MULTILINE)
                if actual_x is None or actual_y is None or (int(actual_x[1]), int(actual_y[1])) != (x, y):
                    raise RuntimeError("Pointer did not reach the requested coordinates; inspect the desktop")
                if kind == "click":
                    inject(["xdotool", "click", str(button)])
            else:
                raise ValueError("Unknown desktop input kind")
            # Completion must survive a later display/probe failure. Return
            # the geometry admitted for this input; a new capture observes size.
            return {"generation": self.generation, "geometry": payload["geometry"],
                    "input_id": payload["input_id"], "input_delivery": "completed", "dispatch_stage": "input-completed",
                    **payload["_input_receipt"],
                    "input_completed_at": datetime.now(timezone.utc).isoformat(),
                    "input_completed_monotonic_ns": time.monotonic_ns(),
                    **({"submitted_characters": payload["_submitted_characters"]}
                       if "_submitted_characters" in payload else {}),
                    **({"observation_id": observation.id} if observation is not None else {})}
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            if attempted:
                exc.add_note(INPUT_UNCERTAIN)
            raise


def serve() -> int:
    config = configuration()
    if not re.fullmatch(r":[0-9]+(?:\.0)?", os.environ.get("DISPLAY", "")):
        raise RuntimeError("The session supervisor must be started by sesman")
    os.chdir(pwd.getpwnam(config["username"]).pw_dir)
    # Xlib defaults to ~/.Xauthority, but clients such as PulseAudio pass an
    # explicitly empty authority filename unless the session declares it.
    os.environ["XAUTHORITY"] = os.environ.get("XAUTHORITY") or str(Path.home() / ".Xauthority")
    with session_lock("session.lock"):
        path = runtime_directory() / "control.sock"
        path.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX) as server, contextlib.ExitStack() as cleanup:
            server.bind(str(path))
            cleanup.callback(path.unlink, missing_ok=True)
            os.chmod(path, 0o600)
            server.listen(8)
            server.settimeout(0.25)
            process = subprocess.Popen(SESSION_COMMANDS[config["desktop"]], process_group=0)
            session = DesktopSession(config, process)
            def stop(_signum: int, _frame: Any) -> None:
                raise KeyboardInterrupt
            signal.signal(signal.SIGTERM, stop)
            try:
                while process.poll() is None:
                    session.expire_browser_control()
                    session.expire_physical_keys()
                    session.children = [child for child in session.children if child.poll() is None]
                    try:
                        connection, _ = server.accept()
                    except TimeoutError:
                        continue
                    with connection:
                        connection.settimeout(10)
                        try:
                            _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                            if uid != os.getuid():
                                raise PermissionError("Desktop control requires the session owner's UID")
                            result = _lazy("team_lease").dispatch_helper(path.parent, receive(connection), session.generation, session.handle)
                        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                            result = getattr(exc, "receipt", {"error": "\n".join([str(exc), *getattr(exc, "__notes__", [])])})
                        try:
                            connection.sendall(json.dumps(result).encode() + b"\n")
                        except OSError:
                            pass
            except KeyboardInterrupt:
                pass
            finally:
                session.close()
                path.unlink(missing_ok=True)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            return 0


if __name__ == "__main__":
    raise SystemExit(serve())
