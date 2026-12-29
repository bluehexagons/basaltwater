"""Press keys by physical position on Debian's XRDP desktop.

Linux games that read key positions expect evdev numbering. xorgxrdp through
0.10.5 numbers a person's keys the older XFree86 way, so its session keymap
must stay as it is. X keeps a separate keymap for injected (XTEST) keys. This
worker changes only that one. Applications see the keymap of whichever
keyboard was used last.

The supervisor runs it as a subprocess because Xlib exits on protocol errors.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time

MAX_CODE = 247  # X keycodes end at 255 and add 8 to evdev codes.
PRESS_MS = 20
CLIENT_SETTLE_SECONDS = 0.15
# Up, Left, Right and Down distinguish the two numbering schemes.
EVDEV_ARROWS = {111: 0xFF52, 113: 0xFF51, 114: 0xFF53, 116: 0xFF54}
CORE_KEYBOARD = 0x100
MASTER_KEYBOARD, SLAVE_KEYBOARD = 2, 4
UNUSED_KEYCODE = 255
UNAVAILABLE = "Physical keys are unavailable and nothing changed"


class _Device(ctypes.Structure):
    _fields_ = [("deviceid", ctypes.c_int), ("name", ctypes.c_char_p), ("use", ctypes.c_int),
                ("attachment", ctypes.c_int), ("enabled", ctypes.c_int),
                ("num_classes", ctypes.c_int), ("classes", ctypes.c_void_p)]


class _KeymapNames(ctypes.Structure):
    _fields_ = [(name, ctypes.c_char_p) for name in
                ("keymap", "keycodes", "types", "compat", "symbols", "geometry")]


class Keyboards:
    """One X connection with the injected and human keyboards identified."""

    def __init__(self) -> None:
        self.x11 = ctypes.CDLL("libX11.so.6")
        self.xtst = ctypes.CDLL("libXtst.so.6")
        self.xi = ctypes.CDLL("libXi.so.6")
        pointer, integer = ctypes.c_void_p, ctypes.c_int
        unsigned = ctypes.c_uint
        self.x11.XOpenDisplay.restype = pointer
        self.x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.x11.XSync.argtypes = [pointer, integer]
        self.x11.XkbGetMap.restype = pointer
        self.x11.XkbGetMap.argtypes = [pointer, unsigned, unsigned]
        self.x11.XkbFreeKeyboard.argtypes = [pointer, unsigned, integer]
        self.x11.XkbTranslateKeyCode.argtypes = [
            pointer, ctypes.c_ubyte, unsigned, ctypes.POINTER(unsigned), ctypes.POINTER(ctypes.c_ulong)]
        self.x11.XkbGetKeyboardByName.restype = pointer
        self.x11.XkbGetKeyboardByName.argtypes = [
            pointer, unsigned, ctypes.POINTER(_KeymapNames), unsigned, unsigned, integer]
        self.xtst.XTestFakeKeyEvent.argtypes = [pointer, unsigned, integer, ctypes.c_ulong]
        self.xtst.XTestFakeDeviceKeyEvent.argtypes = [
            pointer, pointer, unsigned, integer, pointer, integer, ctypes.c_ulong]
        self.xi.XOpenDevice.restype = pointer
        self.xi.XOpenDevice.argtypes = [pointer, ctypes.c_ulong]
        self.xi.XIQueryVersion.argtypes = [pointer, ctypes.POINTER(integer), ctypes.POINTER(integer)]
        self.xi.XIQueryDevice.restype = ctypes.POINTER(_Device)
        self.xi.XIQueryDevice.argtypes = [pointer, integer, ctypes.POINTER(integer)]
        self.xi.XIFreeDeviceInfo.argtypes = [ctypes.POINTER(_Device)]
        self.display = self.x11.XOpenDisplay(None)
        if not self.display:
            raise RuntimeError("Could not open the desktop display")
        major, minor = integer(2), integer(0)
        if self.xi.XIQueryVersion(self.display, ctypes.byref(major), ctypes.byref(minor)):
            raise RuntimeError("The X server does not support separate keyboards")
        self.injected, self.human = self._identify()

    def _identify(self) -> tuple[int, int]:
        count = ctypes.c_int()
        found = self.xi.XIQueryDevice(self.display, 0, ctypes.byref(count))
        devices = [(item.deviceid, item.name or b"", item.use, item.attachment)
                   for item in (found[index] for index in range(count.value))]
        self.xi.XIFreeDeviceInfo(found)
        masters = [row[0] for row in devices if row[2] == MASTER_KEYBOARD]
        attached = [row for row in devices if row[2] == SLAVE_KEYBOARD and row[3] in masters]
        injected = [row[0] for row in attached if row[1].endswith(b" XTEST keyboard")]
        human = [row[0] for row in attached if row[0] not in injected]
        if len(masters) != 1 or len(injected) != 1 or len(human) != 1:
            raise RuntimeError("Expected one session keyboard and one injected keyboard")
        return injected[0], human[0]

    def uses_evdev(self, device: int) -> bool:
        keymap = self.x11.XkbGetMap(self.display, 7, device)
        if not keymap:
            raise RuntimeError("Could not read a keyboard map")
        try:
            modifiers, symbol = ctypes.c_uint(), ctypes.c_ulong()
            for code, expected in EVDEV_ARROWS.items():
                self.x11.XkbTranslateKeyCode(keymap, code, 0, ctypes.byref(modifiers), ctypes.byref(symbol))
                if symbol.value != expected:
                    return False
            return True
        finally:
            self.x11.XkbFreeKeyboard(keymap, 0, 1)

    def _load_evdev(self) -> None:
        names = _KeymapNames(None, b"evdev+aliases(qwerty)", b"complete", b"complete", b"pc+us+inet(evdev)", None)
        # Need types, compatibility, symbols, indicators and key names, without geometry.
        loaded = self.x11.XkbGetKeyboardByName(
            self.display, self.injected, ctypes.byref(names), 0x2F, 0x2F, 1)
        if not loaded:
            raise RuntimeError("The X server could not load the physical key layout")
        self.x11.XkbFreeKeyboard(loaded, 0, 1)

    def _copy_human(self) -> None:
        """Copy the complete map, including key names, that the session gave its own keyboard."""
        display = os.environ["DISPLAY"]
        dump = subprocess.run(["xkbcomp", "-w0", "-i", str(self.human), display, "-"],
                              capture_output=True, timeout=3, check=False)
        if dump.returncode or not dump.stdout:
            raise RuntimeError("Could not read the session key layout")
        load = subprocess.run(["xkbcomp", "-w0", "-i", str(self.injected), "-", display],
                              input=dump.stdout, capture_output=True, timeout=3, check=False)
        if load.returncode:
            raise RuntimeError("Could not restore the session key layout for injected keys")

    def _publish(self, *, physical: bool) -> None:
        """Make the session keymap a full copy of one keyboard's map.

        The server copies everything, including the key names some toolkits read
        at launch, only when a different keyboard is used. Releasing a key that
        is not down types nothing but counts as use.
        """
        human = self.xi.XOpenDevice(self.display, self.human)
        if not human:
            raise RuntimeError("Could not open the session keyboard")
        self.xtst.XTestFakeDeviceKeyEvent(self.display, human, UNUSED_KEYCODE, 0, None, 0, 0)
        if physical:
            self.xtst.XTestFakeKeyEvent(self.display, UNUSED_KEYCODE, 0, 0)
        self.x11.XSync(self.display, 0)

    def select(self, *, physical: bool) -> bool:
        """Give injected keys the requested map and wait until applications can see it."""
        if self.uses_evdev(self.human):
            # A later XRDP driver already uses evdev numbering for everyone.
            expected = True
        else:
            expected = physical
            if physical and not self.uses_evdev(self.injected):
                self._load_evdev()
            elif not physical:
                self._copy_human()
        if self.uses_evdev(self.injected) != expected:
            raise RuntimeError("Injected keys did not take the requested layout")
        changed = self.uses_evdev(CORE_KEYBOARD) != expected
        self._publish(physical=physical)
        deadline = time.monotonic() + 1
        while self.uses_evdev(CORE_KEYBOARD) != expected:
            if time.monotonic() >= deadline:
                raise RuntimeError("Applications did not receive the requested key layout")
            time.sleep(0.01)
        if changed:
            time.sleep(CLIENT_SETTLE_SECONDS)  # Clients reload the map and key shortcuts.
        return changed

    def tap(self, codes: list[int]) -> None:
        """Press a chord in order and release it in reverse."""
        if not self.uses_evdev(self.injected) or not self.uses_evdev(CORE_KEYBOARD):
            raise RuntimeError("The key layout changed before the press; no key was sent")
        for code in codes:
            self.xtst.XTestFakeKeyEvent(self.display, code + 8, 1, 0)
        # The server holds the delay, so releases are already queued with their presses.
        for index, code in enumerate(reversed(codes)):
            self.xtst.XTestFakeKeyEvent(self.display, code + 8, 0, 0 if index else PRESS_MS)
        self.x11.XSync(self.display, 0)


def connect() -> Keyboards:
    try:
        return Keyboards()
    except (OSError, RuntimeError) as exc:
        raise RuntimeError(f"{UNAVAILABLE}: {exc}") from exc


def main(arguments: list[str]) -> int:
    try:
        operation, *codes = arguments
        if operation in ("physical", "session") and not codes:
            connect().select(physical=operation == "physical")
        elif operation == "tap" and codes:
            values = [int(code) for code in codes]
            if any(not 1 <= code <= MAX_CODE for code in values):
                raise ValueError("Physical key code is out of range")
            connect().tap(values)
        else:
            raise ValueError("Expected physical, session or tap CODE...")
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
