"""CachyOS Wayland automation; never owns or restarts the desktop."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import secrets
import signal
import socket
import stat
import struct
import subprocess
import threading
import time
from typing import TYPE_CHECKING

from desktop import client, control_state, native_grants
from desktop.observations import (
    CaptureObservation, DEFAULT_CAPTURE_MAX_AGE_SECONDS, capture_freshness,
    validate_active_observation, validate_capture_max_age, validate_observation_option,
)
from lib.atomic_io import read_json_file, write_json_atomic
from lib.lazy_imports import lazy_names
from lib.validation import validate_filesystem_path
from desktop.receipts import DesktopRequestError, input_failure, input_request_failure, input_snapshot

if TYPE_CHECKING:
    from desktop import accessibility, session_runtime, team_lease

__getattr__, _lazy = lazy_names(globals(), {
    "accessibility": ("desktop.accessibility", None),
    "session_runtime": ("desktop.session_runtime", None),
    "team_lease": ("desktop.team_lease", None),
})

MAX_MESSAGE = 65536
SESSION_SECONDS = 0
MAX_SESSION_SECONDS = 28800
CONTROL_WINDOW_REQUIRED = (
    "Change native agent permission in the KDE control window "
    "(basaltw desktop --native handoff)"
)

# These describe only our own pending injections, never the user's keyboard.
KEYSYM_MODIFIERS = {0xffe1: "shift", 0xffe2: "shift", 0xffe3: "ctrl", 0xffe4: "ctrl",
                    0xffe9: "alt", 0xffea: "alt", 0xfe03: "altgr", 0xffeb: "super", 0xffec: "super"}
KEYCODE_MODIFIERS = {42: "shift", 54: "shift", 29: "ctrl", 97: "ctrl", 56: "alt",
                     100: "altgr", 125: "super", 126: "super"}


def validate_session_seconds(seconds):
    if type(seconds) is not int or (seconds != 0 and not 60 <= seconds <= MAX_SESSION_SECONDS):
        raise ValueError("Native session lifetime must be 0 (unlimited) or 60–28800 seconds")


def runtime_directory(*, create=False):
    parent = Path(f"/run/user/{os.getuid()}")
    info = parent.lstat()
    if os.getuid() == 0 or parent.is_symlink() or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("A private runtime directory for the desktop user is required")
    path = parent / "basaltwater-wayland"
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Unsafe Wayland automation runtime directory")
    return path


def request(payload):
    is_input = payload.get("action") == "input"
    attempted = False
    try:
        deadline = client.bounded_deadline(payload, seconds=20 if payload.get("delay_ms") is not None else 14)
        client.remaining_seconds(deadline)
        path = runtime_directory() / "control.sock"
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Unsafe Wayland control socket")
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(client.remaining_seconds(deadline))
            connection.connect(str(path))
            _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != os.getuid():
                raise PermissionError("Wayland helper belongs to another user")
            wired_payload = {**payload, "deadline": deadline}
            if os.environ.get("BASALTW_DESKTOP_LEASE_FILE") or "team_lease" in globals():
                wired_payload = _lazy("team_lease").wire_request(wired_payload)
            message = json.dumps(wired_payload).encode() + b"\n"
            if len(message) > MAX_MESSAGE:
                raise ValueError("Wayland request exceeds its size limit")
            connection.settimeout(client.remaining_seconds(deadline))
            attempted = True
            connection.sendall(message)
            data = bytearray()
            while not data.endswith(b"\n"):
                connection.settimeout(client.remaining_seconds(deadline))
                part = connection.recv(4096)
                if not part:
                    raise ValueError("Incomplete desktop response")
                data.extend(part)
                if len(data) > MAX_MESSAGE:
                    raise ValueError("Desktop response is too large")
            result = json.loads(data)
            if not isinstance(result, dict):
                raise ValueError("Desktop response must be an object")
            # Once received, input delivery evidence is useful even after the deadline.
            if not is_input:
                client.remaining_seconds(deadline)
    except (ValueError, RuntimeError, OSError) as exc:
        if is_input:
            context = {key: payload[key] for key in ("generation", "observation_id") if key in payload}
            exc.receipt = input_request_failure(exc, context) if attempted else input_failure(exc, context)
        raise
    if result.get("error"):
        raise DesktopRequestError(result)
    return result


def _request_status(*, deadline=None):
    """Reobserve transient socket teardown without replaying any mutation."""
    for attempt in range(3):
        try:
            return request({"action": "status", **({"deadline": deadline} if deadline is not None else {})})
        except (ConnectionResetError, BrokenPipeError) as exc:
            if attempt == 2:
                raise RuntimeError("Native helper status connection closed; inspect desktop status before retrying") from exc
            time.sleep(.05 if deadline is None else min(.05, client.remaining_seconds(deadline)))


def _is_managed_debian_host() -> bool:
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        return False
    if release.get("ID") == "cachyos":
        return False
    return _lazy("session_runtime").CONFIG_PATH.is_file()


def status(*, deadline=None):
    try:
        result = _request_status(deadline=deadline)
        result.setdefault("worker_provenance", None)  # Legacy workers cannot attest to startup source.
        return result
    except (FileNotFoundError, ConnectionRefusedError):
        path = runtime_directory() / "status.json"
        receipt = {}
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise RuntimeError("Unsafe native status receipt")
            receipt = read_json_file(str(path), max_bytes=16384)
            if not isinstance(receipt, dict):
                raise ValueError("Invalid native status receipt")
        except FileNotFoundError:
            pass
        if not receipt and _is_managed_debian_host():
            message = (
                "This host uses the shared Debian desktop, not CachyOS KDE Wayland. "
                "Use 'basaltw desktop status' without --native."
            )
            return {
                "ok": False,
                "issue": "wrong_desktop_backend",
                "state": "unavailable",
                "desktop": "kde-wayland",
                "backend": "portal",
                "helper_running": False,
                "recommended_command": "basaltw desktop status",
                "detail": message,
                "error": message,
            }
        consent = receipt.get("consent")
        if isinstance(consent, dict) and consent.get("outcome") in ("initializing", "awaiting-response"):
            receipt["consent"] = {**consent, "outcome": "interrupted"}
        grant = native_grants.metadata()
        return {**receipt, **grant, "last_state": receipt.get("state"), "state": "stopped",
                "worker_provenance": receipt.get("worker_provenance"),
                "desktop": "kde-wayland", "backend": "portal", "helper_running": False,
                "portal_stage": None,
                "last_portal_stage": receipt.get("last_portal_stage") or receipt.get("portal_stage"),
                **control_state.status(), "control_active": False, "expires_in": 0,
                "capture_freshness": capture_freshness(), "observation_id": None,
                "consent_expires_in": None,
                "interactive_required": None if grant["grant_saved"] else True,
                "detail": receipt.get("detail") if receipt.get("last_failure") else "Run desktop start; KDE may request selected-monitor/input approval"}


def playtest_attachment():
    current = status()
    if current.get("state") == "running" and "recorded-playtest" not in current.get("capabilities", []):
        raise ValueError("Native helper lacks recorded-playtest; update and restart it at a safe checkpoint")
    recording = current.get("evidence")
    if current.get("state") != "running" or not current.get("evidence_recording") or not recording:
        raise ValueError("Start an evidence recorder for this project before launching a playtest")

    def attach(task: dict) -> str:
        result = request({"action": "evidence", "operation": "attach-playtest", "task": task["task"],
                          "artifact": recording, "generation": current["generation"],
                          "control_revision": task["control_revision"]})
        if result.get("artifact") != recording or result.get("task") != task["task"]:
            raise RuntimeError("Recorder did not confirm the playtest attachment")
        return recording

    return attach


def check_session():
    from lib.cachyos import is_cachyos
    from lib.cachyos_doctor import _owned_socket

    uid = os.getuid()
    display = os.environ.get("WAYLAND_DISPLAY", "")
    kde = "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
    if uid == 0 or os.geteuid() != uid:
        raise RuntimeError("Run native automation as the existing desktop user without sudo")
    if not is_cachyos() or not kde or os.environ.get("XDG_SESSION_TYPE") != "wayland" or not re.fullmatch(r"wayland-[0-9]{1,6}", display):
        raise RuntimeError("Run native automation in your CachyOS KDE Wayland session")
    parent = runtime_directory().parent
    if not _owned_socket(parent / display, uid) or not _owned_socket(parent / "bus", uid):
        raise RuntimeError("The invoking user's Wayland socket and session bus are required")
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        raise RuntimeError("Start native automation locally from the graphical session")
    return display


def wake():
    """Request KDE display power on without injecting input or opening a portal."""
    check_session()
    permission = control_state.status()
    control_state.require_enabled(permission)
    try:
        result = subprocess.run(["/usr/bin/kscreen-doctor", "--dpms", "on"],
                                capture_output=True, text=True, timeout=10, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError("Display wake requires kscreen-doctor from libkscreen; rerun desktop setup") from exc
    if result.returncode:
        raise RuntimeError("KDE display wake failed; inspect kscreen-doctor --dpms show in the graphical session")
    control_state.require_enabled(permission)
    return {**permission, "wake_requested": True, "desktop_preserved": True,
            "detail": "Display power-on requested; wait briefly and take a fresh screenshot to verify readiness"}


def start(*, remember=False, session_seconds=SESSION_SECONDS, touch=False):
    validate_session_seconds(session_seconds)
    if type(touch) is not bool:
        raise ValueError("Touch selection must be boolean")
    current = status()
    if current["state"] not in ("stopped", "unavailable") and touch and "touchscreen" not in current.get("input_capabilities", []):
        raise ValueError("Native session lacks touchscreen consent; finish active work, then stop/start --touch")
    if current["state"] not in ("stopped", "unavailable"):
        if (remember and not current.get("remember_requested")
                or session_seconds != SESSION_SECONDS and session_seconds != current.get("session_seconds")):
            raise ValueError("Native session is already active; use renew for its lifetime, or stop/start --remember for reusable grants")
        return current
    check_session()
    folder = runtime_directory(create=True)
    fd = os.open(folder / "start.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = status()
        if current["state"] not in ("stopped", "unavailable"):
            if touch and "touchscreen" not in current.get("input_capabilities", []):
                raise ValueError("Native session lacks touchscreen consent; finish active work, then stop/start --touch")
            return current
        previous_generation = current.get("generation")
        helper_fd = os.open(folder / "session.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(helper_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Previous native helper is still stopping; inspect status before retrying start") from exc
        finally:
            os.close(helper_fd)
        env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=f"unix:path=/run/user/{os.getuid()}/bus",
                   XDG_RUNTIME_DIR=f"/run/user/{os.getuid()}")
        env.pop("AT_SPI_BUS_ADDRESS", None)
        log_fd = os.open(folder / "helper.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        os.fchmod(log_fd, 0o600)
        with os.fdopen(log_fd, "w") as log:
            argv = ["/usr/bin/python3", "-m", "desktop.native_session", "--serve", "--session-seconds", str(session_seconds)]
            # An interrupted single-use restore can leave no reusable token.
            # Keep the owner's opt-in and saved pause until explicit revocation.
            if remember or native_grants.metadata()["remember_requested"]:
                argv.append("--remember")
            if touch:
                argv.append("--touch")
            process = subprocess.Popen(argv,
                cwd=str(Path(__file__).resolve().parents[1]), env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=log, start_new_session=True)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            current = status()
            if current["state"] != "stopped":
                return current
            exited = process.poll() is not None
            if exited:
                current = status()  # A failure receipt may have landed after the status probe.
            if current.get("generation") not in (None, previous_generation) and current.get("last_failure"):
                return current
            if exited:
                raise RuntimeError(f"Native helper failed; inspect {folder / 'helper.log'}")
            time.sleep(0.05)
        raise RuntimeError("Native helper start is pending; inspect desktop status before retrying")
    except BlockingIOError as exc:
        raise RuntimeError("A native start is already pending; inspect status") from exc
    finally:
        os.close(fd)


def revoke():
    """Close current control and remove its saved grant through the portal store."""
    control_state.status()  # Migrate any legacy human pause before deleting its grant.
    folder = runtime_directory(create=True)
    fd = os.open(folder / "start.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            return request({"action": "revoke"})
        except (FileNotFoundError, ConnectionRefusedError):
            helper_fd = os.open(folder / "session.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                try:
                    fcntl.flock(helper_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError("Native helper is still stopping; retry revocation after it exits") from exc
            finally:
                os.close(helper_fd)
            with native_grants.locked():
                data = native_grants.load()
                if data and (data["token"] or data["consumed"]):
                    from desktop.portal import Portal
                    portal = Portal(lambda: None)
                    try:
                        for token in dict.fromkeys(filter(None, [data["token"], data["consumed"]])):
                            portal.revoke_token(token)
                    finally:
                        portal.close()
            native_grants.forget()
            return {"stopped": True, "grant_saved": False, "remember_requested": False, "desktop_preserved": True}
    finally:
        os.close(fd)


def doctor():
    checks = {}
    try:
        check_session()
        current = status()
        checks["session"] = current
        from desktop.display_power import display_power
        power = display_power()
        checks["display_power"] = power
        result = subprocess.run(["/usr/bin/python3", "-c",
            "import gi; gi.require_version('Atspi','2.0'); gi.require_version('Gst','1.0'); "
            "gi.require_version('GstApp','1.0'); gi.require_version('GstVideo','1.0'); "
            "gi.require_version('Gtk','3.0'); "
            "from gi.repository import Atspi,Gst; import ctypes; ctypes.CDLL('libxkbcommon.so.0'); Gst.init(None); "
            "assert Gst.ElementFactory.find('pipewiresrc') and Gst.ElementFactory.find('videoconvert')"],
            capture_output=True, text=True, timeout=5, check=False)
        if result.returncode:
            raise RuntimeError("Install python-gobject, at-spi2-core, gstreamer, gst-plugins-base, gst-plugin-pipewire, gtk3 and libxkbcommon")
        suggestions = []
        if power["state"] in ("off", "mixed"):
            suggestions.append("A display is asleep; SDL/window creation can stall despite an unlocked session. When agent control is enabled, use 'basaltw desktop --native wake', then recapture.")
        elif power["state"] == "unknown":
            suggestions.append(power["reason"])
        return {"healthy": power["state"] == "on", "checks": checks,
                "suggestions": suggestions,
                "unverified": ["portal consent", "capture/input", "application responsiveness"]}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"healthy": False, "checks": checks, "suggestions": [str(exc)]}


def normalize_window_id(value):
    pid, reference = value.split("/", 1)
    accessibility_mod = _lazy("accessibility")
    accessibility_mod.validate_query({"pid": int(pid)})
    accessibility_mod.reference_path(reference)
    return value


def keysyms(chord):
    import ctypes
    library = ctypes.CDLL("libxkbcommon.so.0")
    library.xkb_keysym_from_name.argtypes = [ctypes.c_char_p, ctypes.c_int]
    library.xkb_keysym_from_name.restype = ctypes.c_uint32
    if not isinstance(chord, str) or not re.fullmatch(r"[A-Za-z0-9_+]{1,100}", chord):
        raise ValueError("Invalid key chord")
    aliases = {"ctrl": "Control_L", "alt": "Alt_L", "shift": "Shift_L", "super": "Super_L",
               "enter": "Return", "esc": "Escape", "space": "space"}
    keys = [library.xkb_keysym_from_name(aliases.get(part.lower(), part).encode(), 1) for part in chord.split("+")]
    if not 1 <= len(keys) <= 8 or not all(keys) or len(set(keys)) != len(keys):
        raise ValueError("Unknown key symbol; use XKB names such as ctrl+s or Return")
    return keys


def capture_worker_provenance():
    """Observe source once at worker startup, never when a client asks for status."""
    from lib.installation_info import inspect_installation_provenance

    observed = inspect_installation_provenance(str(Path(__file__).resolve().parents[1]))
    return {"schema_version": 1, "captured_at": datetime.now(timezone.utc).isoformat(),
            "evidence_source": observed["evidence_source"],
            "source": {key: observed[key] for key in ("version", "commit", "dirty")}}


class NativeSession:
    def __init__(self, portal, *, receipt=None, remember=False, session_seconds=SESSION_SECONDS,
                 worker_provenance=None):
        validate_session_seconds(session_seconds)
        self.portal = portal
        self.worker_provenance = worker_provenance
        self.generation = secrets.token_hex(16)
        self.state = "initializing"
        self.portal_stage = "connecting"
        self.consent_until = None
        self.consent = {"attempt": "unknown" if remember else "fresh", "outcome": "initializing",
                        "prompt_visibility": "unknown", "display_power": {"state": "unknown", "observed_at": None},
                        "last_completed_stage": None, "response_code": None,
                        "token_disposition": "unknown" if remember else "not-requested"}
        self.detail = "Initializing the portal; no consent request has been confirmed"
        self.last_failure = None
        self.receipt = receipt
        self.input_active = False
        self.pending_input_receipts = 0
        self.injected_keysyms = set()
        self.injected_keycodes = set()
        self.injected_touches = set()
        self.touchscreen_granted = False
        self.input_released = threading.Event()
        self.input_released.set()
        self.initialization_done = threading.Event()
        self.initialization_done.set()
        self.remember = remember
        self.grant_saved = False
        self.restore_attempted = False
        self.session_seconds = session_seconds
        self.until = time.monotonic() + session_seconds if session_seconds else float("inf")
        self.geometry = None
        self.captured = 0
        self.capture_max_age = DEFAULT_CAPTURE_MAX_AGE_SECONDS
        self.observation = None
        self.pixel_digest = None
        self.capture_region = None
        self.last_input = None
        self.evidence = None
        self.last_evidence = None
        self.evidence_error = None
        self.elements = {}
        self.control_revision = control_state.status()["control_revision"]
        self.launches = {}
        self.lock = threading.RLock()
        self.capture_admission = threading.Lock()
        self.stopping = threading.Event()

    def snapshot_status(self):
        permission = self.sync_control()
        return {"state": self.state, "generation": self.generation, "desktop": "kde-wayland",
                "worker_provenance": self.worker_provenance,
                "backend": "portal", "origin": "portal", **permission,
                "helper_running": True, "last_failure": self.last_failure,
                "consent": self.consent.copy(),
                "portal_stage": self.portal_stage if self.state != "stopped" else None,
                "last_portal_stage": self.portal_stage if self.state == "stopped" else None,
                "consent_expires_in": (max(0, int(self.consent_until - time.monotonic()))
                                       if self.state == "awaiting-consent" and self.consent_until is not None else None),
                "remember_requested": self.remember, "grant_saved": self.grant_saved,
                "restore_attempted": self.restore_attempted, "session_seconds": self.session_seconds,
                "max_session_seconds": MAX_SESSION_SECONDS,
                "geometry": self.geometry,
                "capture_freshness": capture_freshness(self.captured if self.captured and self.state == "running"
                                                       and time.monotonic() < self.until else None, self.capture_max_age),
                "observation_id": self.observation.id if self.observation is not None else None,
                "evidence": str(self.evidence.path) if self.evidence else self.last_evidence,
                "capabilities": ["recorded-playtest", _lazy("team_lease").CAPABILITY],
                "evidence_recording": self.evidence is not None,
                "evidence_capacity": self.evidence.capacity() if self.evidence else None,
                "image_origin": self.capture_region[:2] if self.capture_region else None,
                "image_geometry": self.capture_region[2:] if self.capture_region else None,
                "evidence_error": self.evidence_error,
                "interactive_required": False if self.state == "running" else (None if self.restore_attempted or self.state == "initializing" else True),
                "expires_in": (None if not self.session_seconds else max(0, int(self.until - time.monotonic()))) if self.state == "running" else 0,
                "control_active": self.input_active,
                "input_capabilities": ["keysym", "keycode", "server-paced-text", "observation-input",
                                       "relative-pointer", "discrete-scroll", "extra-pointer-buttons"]
                                      + (["touchscreen"] if self.touchscreen_granted else []),
                "input_state": {"scope": "helper-injected", "physical_modifiers": "unavailable",
                                "keysym_presses": len(self.injected_keysyms),
                                "keycode_presses": len(self.injected_keycodes),
                                "touch_contacts": len(self.injected_touches),
                                "modifiers": sorted({KEYSYM_MODIFIERS[key] for key in self.injected_keysyms if key in KEYSYM_MODIFIERS}
                                                    | {KEYCODE_MODIFIERS[key] for key in self.injected_keycodes if key in KEYCODE_MODIFIERS})},
                "detail": self.detail}

    def sync_control(self):
        current = control_state.status()
        if self.control_revision != current["control_revision"]:
            self.elements.clear()
            self.captured = 0
            self.observation = None
            self.control_revision = current["control_revision"]
        return current

    def record(self):
        if self.receipt:
            write_json_atomic(str(self.receipt), self.snapshot_status())

    def progress(self, stage, pending=False):
        from desktop.portal import RESPONSE_SECONDS
        with self.lock:
            if self.stopping.is_set():
                raise RuntimeError("Native initialization was stopped")
            self.portal_stage = stage
            self.state = "awaiting-consent" if pending else "initializing"
            self.consent["outcome"] = "awaiting-response" if pending else "initializing"
            if stage.endswith(".complete"):
                self.consent["last_completed_stage"] = stage
            self.consent_until = time.monotonic() + RESPONSE_SECONDS if pending else None
            self.detail = ("KDE accepted Start; waiting for its response. A visible dialog is unverified; "
                           "inspect KDE if approval is requested." if pending else "Initializing portal stage: " + stage)
            print(datetime.now(timezone.utc).isoformat(), self.detail, flush=True)
            self.record()

    def fail(self, error):
        from desktop.portal import PortalRequestError

        with self.lock:
            detail = str(error)
            token = self.portal.restore_token if self.portal else None
            if isinstance(token, str) and token:
                detail = detail.replace(token, "[redacted grant]")
            if self.consent["outcome"] in ("initializing", "awaiting-response"):
                if isinstance(error, PortalRequestError):
                    self.consent.update(outcome=error.outcome, response_code=error.response_code)
                else:
                    self.consent["outcome"] = "failed"
            self.state, self.detail = "failed", detail[:2048]
            self.last_failure = {"stage": self.portal_stage, "detail": self.detail,
                                 "at": datetime.now(timezone.utc).isoformat()}
            print(self.last_failure["at"], "Native control failed at", self.portal_stage, self.detail, flush=True)
            self.record()

    def close(self):
        with self.lock:
            self.state = "stopped"
            if self.consent["outcome"] in ("initializing", "awaiting-response"):
                self.consent["outcome"] = "interrupted"
            self.elements.clear()
            self.observation = None
            self.stopping.set()
            # The in-flight input must journal its release/failure before finish.
            if self.evidence and not self.pending_input_receipts:
                try:
                    self.last_evidence = str(self.evidence.path)
                    self.evidence.finish(self.launches, reason="helper-stopped")
                except (OSError, ValueError, RuntimeError):
                    self.evidence_error = "Evidence checkpoint failed; inspect its private artifact"
                self.evidence = None
            self.record()

    def save_restore_token(self, token):
        with self.lock:
            # Revocation waits for initialization before deleting saved state.
            # A late replacement must remain available if deletion fails.
            native_grants.save_token(token)
            self.grant_saved = True
            self.consent["token_disposition"] = "replacement-saved" if self.restore_attempted else "saved"
            self.record()

    def discard_restore_token(self, token):
        with self.lock:
            native_grants.discard_token(token)
            self.grant_saved = False
            self.consent["token_disposition"] = "revoked"
            self.record()

    def guard(self, payload):
        if callable(payload.get("_cancelled")) and payload["_cancelled"]():
            raise RuntimeError("Native input client disconnected; pressed inputs released")
        if time.monotonic() >= payload.get("deadline", float("inf")):
            raise RuntimeError("Native request expired; observe before retrying")
        if self.state != "running" or time.monotonic() >= self.until:
            raise RuntimeError("Native control is unavailable or expired; inspect desktop status")
        if payload.get("generation") != self.generation:
            raise ValueError("Native session changed; observe again")
        control_state.require_enabled(payload)
        if payload.get("observation_id") is not None:
            validate_active_observation(self.observation, payload)

    def handle(self, payload):
        is_input = payload.get("action") == "input"
        if is_input:
            with self.lock:
                self.pending_input_receipts += 1
        try:
            return self.handle_recorded(payload)
        finally:
            if is_input:
                with self.lock:
                    self.pending_input_receipts -= 1
                    if self.stopping.is_set() and not self.pending_input_receipts:
                        self.close()

    def handle_recorded(self, payload):
        if payload.get("action") == "input":
            payload["input_id"] = secrets.token_hex(16)
            payload["_dispatch_stage"] = "before-input"
            payload["_input_receipt"] = {"input_received_at": datetime.now(timezone.utc).isoformat(),
                                         "input_received_monotonic_ns": time.monotonic_ns()}
        elif payload.get("action") == "screenshot":
            payload["related_input_id"] = self.last_input.get("input_id") if self.last_input else None
        try:
            result = self._handle(payload)
        except Exception as exc:
            if payload.get("action") == "input":
                result = input_failure(exc, payload, stage=payload.get("_dispatch_stage", "before-input"))
                self.remember_input(result)
                self.record_evidence(payload, result)
                raise DesktopRequestError(result) from exc
            result = dict(getattr(exc, "receipt", {"error": str(exc), "reason": "request-failed"}))
            self.record_evidence(payload, result)
            exc.receipt = result
            raise
        self.record_evidence(payload, result)
        return result

    def record_evidence(self, payload, result):
        with self.lock:
            if self.evidence:
                try:
                    self.evidence.event(payload, result)
                except (OSError, ValueError, RuntimeError):
                    # A completed input must never look like a retryable failure
                    # merely because recording ran out of disk space.
                    self.evidence_error = "Evidence checkpoint failed; inspect its private artifact"
                if result is not None:
                    result["evidence_capacity"] = self.evidence.capacity()
            if result is not None and self.evidence_error:
                result["evidence_error"] = self.evidence_error

    def _handle(self, payload):
        validate_observation_option(payload)
        payload["deadline"] = client.bounded_deadline(
            payload, seconds=20 if payload.get("delay_ms") is not None else 14)
        with self.lock:
            self.sync_control()
            action = payload.get("action")
            if action == "status":
                return self.snapshot_status()
            if action == "control":
                raise PermissionError(CONTROL_WINDOW_REQUIRED)
            if action == "stop":
                self.close()
                return {"stopped": True, "desktop_preserved": True}
            if action == "revoke":
                self.close()
                self.lock.release()
                try:
                    self.input_released.wait(4)
                    if self.portal:
                        self.portal.close()
                    if not self.initialization_done.wait(4):
                        raise RuntimeError("Native initialization is still stopping; saved state retained for revocation retry")
                finally:
                    self.lock.acquire()
                data = native_grants.load()
                tokens = [self.portal.restore_token] if self.portal else []
                if data:
                    tokens.extend([data["token"], data["consumed"]])
                if self.portal:
                    for token in dict.fromkeys(filter(None, tokens)):
                        self.portal.revoke_token(token)
                elif any(tokens):
                    from desktop.portal import Portal
                    portal = Portal(lambda: None)
                    try:
                        for token in dict.fromkeys(filter(None, tokens)):
                            portal.revoke_token(token)
                    finally:
                        portal.close()
                native_grants.forget()
                self.remember, self.grant_saved = False, False
                if any(tokens):
                    self.consent["token_disposition"] = "revoked"
                self.record()
                return {"stopped": True, "grant_saved": False, "remember_requested": False, "desktop_preserved": True}
            if time.monotonic() >= payload.get("deadline", float("inf")):
                raise RuntimeError("Native request expired; observe before retrying")
            if payload.get("generation") != self.generation:
                raise ValueError("Native session changed; observe again")
            if self.state != "running" or time.monotonic() >= self.until:
                raise RuntimeError("Native control is not ready; inspect desktop status and the KDE permission dialog")
            if action == "renew":
                seconds = payload.get("seconds", SESSION_SECONDS)
                validate_session_seconds(seconds)
                control_state.require_enabled(payload)
                self.session_seconds = seconds
                self.until = time.monotonic() + seconds if seconds else float("inf")
                self.record()
                return self.snapshot_status()
            if self.input_active:
                raise RuntimeError("A native input is still releasing; observe before retrying")
            if action == "evidence":
                from desktop.evidence import Recorder
                operation = payload.get("operation")
                if operation == "start":
                    if self.evidence is not None:
                        raise DesktopRequestError({"error": "Evidence recording is already active; inspect or finish it first",
                                                   "reason": "recording-active", "artifact": str(self.evidence.path),
                                                   **self.evidence.capacity()})
                    self.evidence = Recorder(payload.get("project"), self.generation, launches=self.launches)
                    self.evidence_error = None
                    self.record()
                    return {"artifact": str(self.evidence.path), "recording": True, "generation": self.generation}
                if operation == "finish":
                    if self.evidence is None:
                        raise ValueError("No evidence recording is active")
                    result = self.evidence.finish(self.launches)
                    self.last_evidence = str(self.evidence.path)
                    self.evidence = None
                    self.record()
                    return result
                if operation == "attach-playtest":
                    from desktop.development import _task, load_task
                    control_state.require_enabled(payload)
                    if self.evidence is None or str(self.evidence.path) != payload.get("artifact"):
                        raise ValueError("Playtest recorder changed; inspect the active recording")
                    task = load_task(_task(payload.get("task")))
                    if (task["kind"] != "playtest" or "session_generation" in task
                            or task.get("control_revision") != payload["control_revision"]):
                        raise ValueError("Expected a native playtest task for the current control revision")
                    return {"artifact": self.evidence.attach_playtest(task), "task": task["task"]}
                raise ValueError("Unknown evidence operation")
            if action == "inspect":
                pid = payload.get("pid")
                accessibility_mod = _lazy("accessibility")
                accessibility_mod.validate_query(payload)
                if Path(f"/proc/{pid}").stat().st_uid != os.getuid():
                    raise ValueError("Inspect only this desktop user's application")
                result = accessibility_mod.worker_request({**payload, "operation": "inspect"})
                for row in result["elements"]:
                    self.elements[row["ref"]] = {"pid": pid, "observed_at": time.monotonic()}
                while len(self.elements) > 512:
                    del self.elements[next(iter(self.elements))]
                return {**result, "generation": self.generation}
            if action == "windows":
                result = _lazy("accessibility").worker_request({"pid": os.getpid(), "operation": "windows"})
                return {**result, "generation": self.generation}
            if action == "launch-status":
                process = self.launches.get(payload.get("launch"))
                if process is None:
                    raise ValueError("Unknown native launch")
                code = process.poll()
                return {"generation": self.generation, "pid": process.pid, "returncode": code,
                        "state": "running" if code is None else "exited"}
            if action == "screenshot":
                if payload.get("control_revision", self.control_revision) != self.control_revision:
                    raise ValueError("Desktop control changed; observe again")
                if not self.capture_admission.acquire(blocking=False):
                    raise RuntimeError("A native capture is already in progress")
                revision = self.control_revision
                started = time.monotonic()
                self.lock.release()
                try:
                    return self.capture(payload, revision=revision, started=started)
                finally:
                    self.lock.acquire()
                    self.capture_admission.release()
            if self.capture_admission.locked():
                raise RuntimeError("A native capture is in progress; observe before input")
            self.guard(payload)
            if action != "input":
                self.observation = None
            self.elements = {ref: row for ref, row in self.elements.items() if time.monotonic() - row["observed_at"] <= 60}
            if action == "element":
                observed = self.elements.get(payload.get("ref"))
                if not observed:
                    raise ValueError("Element reference is stale; inspect again")
                try:
                    result = _lazy("accessibility").worker_request({**payload, "pid": observed["pid"]})
                finally:
                    self.elements.clear()
                return {**result, "generation": self.generation}
            self.elements.clear()
            if action == "exec":
                argv, cwd = payload.get("argv"), payload.get("cwd")
                if not isinstance(argv, list) or not 1 <= len(argv) <= 100 or any(not isinstance(v, str) or len(v) > 4096 or "\0" in v for v in argv):
                    raise ValueError("Application argv must be a bounded nonempty string array")
                validate_filesystem_path(cwd, must_exist=True)
                if not Path(cwd).is_absolute() or not Path(cwd).is_dir():
                    raise ValueError("Application working directory must be an absolute directory")
                environment = dict(os.environ)
                # Agent harnesses commonly disable accessibility. Enable only
                # these task processes; never alter desktop-wide preferences.
                environment["NO_AT_BRIDGE"] = "0"
                modules = environment.get("GTK_MODULES", "").split(":")
                environment["GTK_MODULES"] = ":".join(dict.fromkeys([*(m for m in modules if m), "atk-bridge"]))
                environment["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] = "1"
                environment.pop("AT_SPI_BUS_ADDRESS", None)
                process = subprocess.Popen(argv, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                launch = secrets.token_hex(16)
                self.launches[launch] = process
                while len(self.launches) > 128:
                    del self.launches[next(iter(self.launches))]
                return {"generation": self.generation, "pid": process.pid, "launch": launch}
            if action == "input":
                self.input_active = True
                self.input_released.clear()
                try:
                    return self.input(payload)
                finally:
                    self.observation = None
                    self.input_active = False
                    self.input_released.set()
            raise ValueError("This operation is unavailable on KDE Wayland; use observed accessible controls or portal input")

    def capture(self, payload, *, revision, started):
        from desktop.evidence import capture_digest
        from desktop.portal_capture import validate_crop

        max_age = validate_capture_max_age(payload.get("max_age_seconds", DEFAULT_CAPTURE_MAX_AGE_SECONDS))
        if payload.get("window") or payload.get("active_window"):
            raise ValueError("Portal capture uses the consent-selected monitor; window capture is unavailable")
        next_frame = payload.get("next_frame", False)
        if type(next_frame) is not bool:
            raise ValueError("next_frame must be a boolean")
        crop = payload.get("crop")
        validate_crop(crop)
        output = payload.get("output")
        validate_filesystem_path(output)
        if not Path(output).is_absolute() or Path(output).suffix.lower() != ".png":
            raise ValueError("Capture requires an absolute new PNG path")
        fd = os.open(output, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            argv = ["/usr/bin/python3", str(Path(__file__).with_name("portal_capture.py")),
                    str(self.portal.fd), str(self.node), str(fd)]
            if next_frame or crop is not None:
                argv.append(str(int(next_frame)))
            if crop is not None:
                argv.extend(str(n) for n in crop)
            process = subprocess.run(argv, pass_fds=(self.portal.fd, fd),
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=min(12, client.remaining_seconds(payload["deadline"])), check=False)
            if len(process.stdout) > 4096:
                raise RuntimeError("Capture response exceeded its limit")
            result = json.loads(process.stdout)
            if process.returncode or "error" in result:
                raise RuntimeError(str(result.get("error", "Portal capture failed")) +
                    "; if the display is asleep and agent control is enabled, try 'basaltw desktop --native wake', then recapture")
            if self.stopping.is_set():
                raise RuntimeError("Portal control was revoked during capture")
            geometry = result.get("geometry")
            if not isinstance(geometry, list) or len(geometry) != 2 or any(type(n) is not int or not 0 < n <= 16384 for n in geometry) or geometry[0] * geometry[1] > 32 * 1024 * 1024:
                raise RuntimeError("Invalid capture geometry")
            validate_crop(crop, geometry)
            origin = result.get("image_origin", [0, 0] if crop is None else None)
            image_geometry = result.get("image_geometry", geometry if crop is None else None)
            expected = crop if crop is not None else [0, 0, *geometry]
            if (not isinstance(origin, list) or not isinstance(image_geometry, list)
                    or len(origin) != 2 or len(image_geometry) != 2
                    or any(type(n) is not int for n in origin + image_geometry)
                    or origin + image_geometry != expected):
                raise RuntimeError("Capture crop mapping differs from the request")
            header = os.pread(fd, 24, 0)
            if header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" or len(header) != 24 or list(struct.unpack(">II", header[16:])) != image_geometry:
                raise RuntimeError("Capture artifact does not match its reported PNG geometry")
            digest = result.get("pixel_sha256")
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise RuntimeError("Invalid capture pixel digest")
            artifact_digest = capture_digest(fd)
            with self.lock:
                self.sync_control()
                client.remaining_seconds(payload["deadline"])
                if (self.stopping.is_set() or self.state != "running" or time.monotonic() >= self.until
                        or payload.get("generation") != self.generation or revision != self.control_revision
                        or payload.get("control_revision", revision) != self.control_revision):
                    raise RuntimeError("Desktop control changed during capture; observe again")
                changed = (None if digest is None or self.pixel_digest is None else
                           digest != self.pixel_digest or geometry != self.geometry or expected != self.capture_region)
                self.pixel_digest = digest
                self.capture_region = expected
                self.geometry = geometry
                self.captured = started
                self.capture_max_age = max_age
                self.observation = CaptureObservation(started, max_age, geometry, region=expected)
                payload["related_input_id"] = self.last_input.get("input_id") if self.last_input else None
                return {**self.snapshot_status(), "output": output, "image_geometry": image_geometry, "image_origin": origin,
                    "coordinate_space": "monitor",
                    "captured_at": datetime.now(timezone.utc).isoformat(), "changed": changed,
                    "artifact_sha256": artifact_digest,
                    **{key: result.get(key) for key in ("pixel_sha256", "frame_received_at",
                       "frame_received_monotonic_ns", "frame_pts_ns", "initial_frame_skipped")},
                    "last_input": self.last_input}
        except Exception:
            os.unlink(output)
            raise
        finally:
            os.close(fd)

    def hold(self, milliseconds, payload):
        """Keep human stop/pause responsive while a bounded input is pressed."""
        deadline = time.monotonic() + milliseconds / 1000
        first = True
        while first or time.monotonic() < deadline:
            first = False
            self.lock.release()
            try:
                remaining = max(0, deadline - time.monotonic())
                if remaining:
                    self.stopping.wait(min(.02, remaining))
                else:
                    time.sleep(0)  # Let queued human requests interrupt unpaced text too.
            finally:
                self.lock.acquire()
            self.guard(payload)

    def mark_input_dispatch(self, payload):
        if payload.get("_dispatch_stage") != "input-dispatch":
            payload["_dispatch_stage"] = "input-dispatch"
            payload.setdefault("_input_receipt", {}).update(
                input_dispatch_at=datetime.now(timezone.utc).isoformat(),
                input_dispatch_monotonic_ns=time.monotonic_ns())

    def remember_input(self, result):
        with self.lock:
            # Holds/capture yield the lock. An older result must not replace a
            # newer refusal admitted while that request was still in flight.
            if (self.last_input is None or result["input_received_monotonic_ns"] >=
                    self.last_input.get("input_received_monotonic_ns", 0)):
                self.last_input = input_snapshot(result)

    def input(self, payload):
        client.validate_text_delay(payload)
        codes = client.validate_keycodes(payload)
        hold_ms = client.validate_hold(payload)
        drag_ms = client.validate_drag(payload)
        from desktop import pointer_gestures
        pointer_gestures.validate(payload)
        freshness = capture_freshness(self.captured or None, self.capture_max_age)
        if self.geometry is None or payload.get("geometry") != self.geometry or not freshness["fresh"]:
            age = freshness["age_seconds"]
            detail = ("no current capture" if age is None else
                      f"capture age {age:.1f}s, limit {self.capture_max_age}s")
            reason = ("capture-unavailable" if age is None else "capture-expired" if not freshness["fresh"]
                      else "capture-geometry-changed")
            raise DesktopRequestError({"error": "Capture the selected monitor again before input; geometry must match a recent screenshot "
                                       f"({detail}). Recapture and re-plan before retrying", "reason": reason,
                                       "capture_freshness": freshness})
        kind = payload.get("kind")
        if kind == "touch":
            if not self.touchscreen_granted:
                raise ValueError("Touchscreen consent is required; start a new native session with --touch at a safe checkpoint")
            pointer_gestures.execute_touch(self, payload)
        elif kind in ("relative", "scroll"):
            self.guard(payload)
            self.mark_input_dispatch(payload)
            dx, dy = payload.get("dx", 0), payload.get("dy", 0)
            if kind == "relative":
                self.portal.notify("NotifyPointerMotion", "dd", float(dx), float(dy))
            else:
                for axis, steps in ((0, dy), (1, dx)):
                    if steps:
                        self.guard(payload)
                        self.portal.notify("NotifyPointerAxisDiscrete", "ui", axis, steps)
        elif kind in ("click", "move", "drag"):
            x, y = payload.get("x"), payload.get("y")
            if type(x) is not int or type(y) is not int or not (0 <= x < self.geometry[0] and 0 <= y < self.geometry[1]):
                raise ValueError("Pointer coordinates are outside the selected monitor")
            button = payload.get("button", 1)
            if kind == "click" and (type(button) is not int or button not in range(1, 10)):
                raise ValueError("Button must be 1 through 9")
            self.guard(payload)
            self.mark_input_dispatch(payload)
            self.portal.notify("NotifyPointerMotionAbsolute", "udd", self.node,
                x * self.logical_size[0] / self.geometry[0], y * self.logical_size[1] / self.geometry[1])
            self.guard(payload)
            if kind in ("click", "drag"):
                if 4 <= button <= 7:
                    axis, steps = {4:(0,-1), 5:(0,1), 6:(1,-1), 7:(1,1)}[button]
                    self.portal.notify("NotifyPointerAxisDiscrete", "ui", axis, steps)
                else:
                    code = {1:272, 2:274, 3:273, 8:275, 9:276}[button]
                    try:
                        self.portal.notify("NotifyPointerButton", "iu", code, 1)
                        if kind == "drag":
                            # hold yields the session lock and checks permission,
                            # expiry and client disconnection throughout motion.
                            steps = max(1, (drag_ms + 19) // 20)
                            for step in range(1, steps + 1):
                                self.hold(drag_ms / steps, payload)
                                self.guard(payload)
                                px = x + (payload["to_x"] - x) * step / steps
                                py = y + (payload["to_y"] - y) * step / steps
                                self.portal.notify("NotifyPointerMotionAbsolute", "udd", self.node,
                                    px * self.logical_size[0] / self.geometry[0],
                                    py * self.logical_size[1] / self.geometry[1])
                        else:
                            self.hold(hold_ms, payload)
                    finally:
                        try:
                            self.portal.notify("NotifyPointerButton", "iu", code, 0)
                        except Exception as exc:
                            self.fail("Pointer release failed; native control stopped")
                            self.close()
                            raise RuntimeError("Pointer release failed; native control stopped") from exc
        elif kind in ("key", "keycode", "text"):
            if kind == "text":
                text = payload.get("text")
                if not isinstance(text, str) or len(text) > 1024 or "\0" in text:
                    raise ValueError("Text must contain at most 1024 characters without NUL")
                keys = [[{"\n":0xff0d, "\t":0xff09}.get(char, ord(char) if ord(char) < 256 else 0x01000000 | ord(char))] for char in text]
            elif kind == "keycode":
                keys = [codes]
            else:
                keys = [keysyms(payload.get("key"))]
            method = "NotifyKeyboardKeycode" if kind == "keycode" else "NotifyKeyboardKeysym"
            pending = self.injected_keycodes if kind == "keycode" else self.injected_keysyms
            for index, chord in enumerate(keys):
                if kind == "text" and index and payload.get("delay_ms") is not None:
                    self.hold(payload["delay_ms"], payload)
                self.guard(payload)
                pressed = []
                try:
                    for key in chord:
                        self.guard(payload)
                        pressed.append(key)
                        pending.add(key)
                        self.mark_input_dispatch(payload)
                        self.portal.notify(method, "iu", key, 1)
                    self.hold(hold_ms, payload)
                finally:
                    release_error = None
                    for key in reversed(pressed):
                        try:
                            self.portal.notify(method, "iu", key, 0)
                            pending.discard(key)
                        except Exception as exc:
                            release_error = exc
                    if release_error is not None:
                        self.fail("Key release failed; native control stopped")
                        self.close()
                        raise RuntimeError("Key release failed; native control stopped") from release_error
        else:
            raise ValueError("Unknown native input kind")
        result = {"generation": self.generation, "geometry": self.geometry,
                **payload.get("_input_receipt", {}),
                "input_completed_at": datetime.now(timezone.utc).isoformat(),
                "input_completed_monotonic_ns": time.monotonic_ns(),
                "input_id": payload.get("input_id"), "dispatch_stage": "input-completed", "input_delivery": "completed",
                **({"observation_id": payload["observation_id"]} if payload.get("observation_id") is not None else {}),
                **({"submitted_characters": len(keys)} if kind == "text" else {})}
        self.remember_input(result)
        return result


def serve(*, remember=False, session_seconds=SESSION_SECONDS, touch=False):
    check_session()
    folder = runtime_directory(create=True)
    lock_fd = os.open(folder / "session.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if remember:
        native_grants.enable()
    session = NativeSession(None, receipt=folder / "status.json", remember=remember,
                            session_seconds=session_seconds, worker_provenance=capture_worker_provenance())
    session.initialization_done.clear()
    session.record()
    try:
        from desktop.display_power import display_power
        from desktop.portal import Portal, PortalRequestError
        from gi.repository import GLib
    except Exception as exc:
        session.fail(exc)
        session.close()
        os.close(lock_fd)
        return 1
    path = folder / "control.sock"
    path.unlink(missing_ok=True)
    loop = GLib.MainLoop()

    def portal_closed():
        with session.lock:
            # Startup owns its failure receipt. Closing a failed request can
            # also emit Session.Closed before the startup error is recorded.
            if session.state == "running" and not session.stopping.is_set():
                session.fail("Portal session closed or permission revoked")
                session.close()

    def initialize():
        try:
            power = display_power()
            with session.lock:
                if session.stopping.is_set():
                    return
                session.consent["display_power"] = {key: power[key] for key in ("state", "observed_at")}
                session.record()
            portal = Portal(portal_closed, progress=session.progress)
            with session.lock:
                session.portal = portal
                if session.stopping.is_set():
                    portal.close()
                    return
            if remember:
                previous = native_grants.load()
                with session.lock:
                    session.grant_saved = bool(previous and previous["token"])
                    session.consent["token_disposition"] = ("available" if session.grant_saved else
                        "consumed" if previous and previous["consumed"] else "absent")
                    session.record()
                if previous and previous["consumed"]:
                    portal.revoke_token(previous["consumed"])
                    native_grants.discard_token(previous["consumed"])
            with session.lock:
                if session.stopping.is_set():
                    return
                token = native_grants.consume() if remember else None
                session.restore_attempted = token is not None
                session.grant_saved = False
                session.consent["attempt"] = "restore" if session.restore_attempted else "fresh"
                if remember:
                    session.consent["token_disposition"] = "consumed" if session.restore_attempted else "absent"
                session.record()
            node, size = portal.start(remember=remember, restore_token=token, save_token=session.save_restore_token,
                                      discard_token=session.discard_restore_token,
                                      **({"touch": True} if touch else {}))
            with session.lock:
                if session.stopping.is_set():
                    return
                if portal.cancelled.is_set():
                    raise PortalRequestError("portal-closed", "Portal session closed before native control was ready")
                session.node, session.logical_size = node, size
                session.touchscreen_granted = touch
                session.until = time.monotonic() + session_seconds if session_seconds else float("inf")
                session.state, session.detail = "running", "User-approved selected-monitor capture and input"
                session.portal_stage = "ready"
                session.consent["outcome"] = "ready"
                print(datetime.now(timezone.utc).isoformat(), session.detail, flush=True)
                session.record()
        except Exception as exc:
            with session.lock:
                if not session.stopping.is_set():
                    session.fail(exc)
                session.close()
        finally:
            session.initialization_done.set()

    def connected(connection):
        with connection:
            connection.settimeout(15)
            payload = {}
            try:
                _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid():
                    raise PermissionError("Only the owning desktop user may control this session")
                payload = _lazy("session_runtime").receive(connection)
                payload["deadline"] = client.bounded_deadline(
                    payload, seconds=20 if payload.get("delay_ms") is not None else 14)
                if payload.get("action") == "input":
                    def cancelled():
                        import select
                        try:
                            ready, _, _ = select.select([connection], [], [], 0)
                            return bool(ready) and connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
                        except OSError:
                            return True
                    payload["_cancelled"] = cancelled
                result = _lazy("team_lease").dispatch_helper(folder, payload, session.generation, session.handle)
            except Exception as exc:
                if payload.get("action") == "revoke":
                    session.fail(exc)
                    session.close()
                result = getattr(exc, "receipt", {"error": str(exc)})
            try:
                connection.sendall(json.dumps(result).encode() + b"\n")
            except OSError:
                pass

    workers = []

    def accepting(server):
        nonlocal workers
        while not session.stopping.is_set():
            workers = [worker for worker in workers if worker.is_alive()]
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            if len(workers) >= 8:
                connection.close()
                continue
            worker = threading.Thread(target=connected, args=(connection,), daemon=True)
            workers.append(worker)
            worker.start()

    def tick():
        from lib.cachyos_doctor import _owned_socket
        display = os.environ["WAYLAND_DISPLAY"]
        if (session.state == "running" and time.monotonic() >= session.until
                or not _owned_socket(folder.parent / display, os.getuid())):
            session.close()
        if session.stopping.is_set():
            loop.quit()
            return False
        return True

    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        os.chmod(path, 0o600)
        server.listen(8)
        server.settimeout(.25)
        signal.signal(signal.SIGTERM, lambda *_: session.close())
        signal.signal(signal.SIGINT, lambda *_: session.close())
        accepting_thread = threading.Thread(target=accepting, args=(server,), daemon=True)
        accepting_thread.start()
        initializing_thread = threading.Thread(target=initialize, daemon=True)
        initializing_thread.start()
        GLib.timeout_add(250, tick)
        try:
            loop.run()
        finally:
            session.close()
            session.input_released.wait(26)
            if session.portal:
                session.portal.close()
            initializing_thread.join(4)
            # Complete revocation and its response before daemon workers exit.
            accepting_thread.join(1)
            deadline = time.monotonic() + 14
            for worker in tuple(workers):
                worker.join(max(0, deadline - time.monotonic()))
            path.unlink(missing_ok=True)
            os.close(lock_fd)
    return 0


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", action="store_true", required=True)
    parser.add_argument("--remember", action="store_true")
    parser.add_argument("--touch", action="store_true")
    parser.add_argument("--session-seconds", type=int, default=SESSION_SECONDS)
    options = parser.parse_args()
    raise SystemExit(serve(remember=options.remember, session_seconds=options.session_seconds, touch=options.touch))
