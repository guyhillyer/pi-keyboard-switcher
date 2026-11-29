"""Exclusive capture of the local keyboard(s) and, optionally, mice/trackballs
via evdev."""

import logging

import evdev
from evdev import ecodes as e
from gi.repository import GLib

from . import hid

log = logging.getLogger(__name__)

_KEYBOARD_KEYS = {e.KEY_A, e.KEY_Z, e.KEY_SPACE, e.KEY_ENTER}


def _is_pointer(caps):
    rel = set(caps.get(e.EV_REL, []))
    return {e.REL_X, e.REL_Y} <= rel and e.BTN_LEFT in caps.get(e.EV_KEY, [])


def find_input_devices(include_mice=False, exclude_paths=()):
    """Return InputDevices to capture:
    - real keyboards, plus sibling nodes of those same keyboards that carry
      media keys (their 'Consumer Control' interface);
    - if include_mice, relative pointers (mice, trackballs).
    Nodes that only have power/sleep keys, HDMI-CEC, touchscreens and virtual
    devices such as bluetoothd's AVRCP remote are left alone."""
    candidates = []
    for path in evdev.list_devices():
        if path in exclude_paths:
            continue
        try:
            dev = evdev.InputDevice(path)
            caps = dev.capabilities()
        except OSError:
            continue
        if dev.name.startswith("vc4-hdmi"):
            dev.close()
            continue
        candidates.append((dev, caps))

    keyboard_ids = set()
    for dev, caps in candidates:
        keys = set(caps.get(e.EV_KEY, []))
        if _KEYBOARD_KEYS <= keys and not _is_pointer(caps):
            keyboard_ids.add((dev.info.bustype, dev.info.vendor, dev.info.product))

    devices = []
    for dev, caps in candidates:
        keys = set(caps.get(e.EV_KEY, []))
        ident = (dev.info.bustype, dev.info.vendor, dev.info.product)
        if _is_pointer(caps):
            wanted = include_mice
        else:
            # The keyboard itself, or a sibling node with media keys. A
            # power/sleep "System Control" node has neither and stays local.
            wanted = ident in keyboard_ids and (
                _KEYBOARD_KEYS <= keys or bool(keys & set(hid.CONSUMER_USAGE)))
        if wanted:
            devices.append(dev)
        else:
            dev.close()
    return devices


class InputCapture:
    """Grabs input devices exclusively and reports their events.

    on_key(code, pressed): key or mouse button press (True) / release (False);
        autorepeat is dropped because the host generates its own repeat.
    on_motion(dx, dy, wheel, hwheel): relative pointer motion, one call per
        device report.
    on_lost(all_gone): a captured device disappeared; held keys should be
        released on the host since their key-ups will never come.
    Devices plugged in while capturing are grabbed too.
    """

    def __init__(self, on_key, on_motion, on_lost=None):
        self.on_key = on_key
        self.on_motion = on_motion
        self.on_lost = on_lost
        self.include_mice = False
        self.devices = []
        self.watches = {}
        self.motion = {}               # path -> [dx, dy, wheel, hwheel]
        self.active = False
        self._pending = None
        self.leds = 0
        self._saved_leds = {}
        self._rescan = None

    @property
    def mice_captured(self):
        return self.active and any(_is_pointer(d.capabilities()) for d in self.devices)

    # A key or button held when we grab would have its release swallowed and
    # stay "stuck" in X; so wait until everything is released first.
    def start(self, on_started=None):
        if self.active or self._pending:
            return
        self.devices = find_input_devices(self.include_mice)
        if not self.devices:
            log.warning("no input devices found to capture")
            return

        def try_grab():
            try:
                busy = any(d.active_keys() for d in self.devices)
            except OSError:
                busy = False
            if busy:
                return True  # poll again
            self._pending = None
            self._grab_all()
            if on_started:
                on_started()
            return False

        if try_grab():
            self._pending = GLib.timeout_add(30, try_grab)

    def _grab_all(self):
        candidates, self.devices = self.devices, []
        for dev in candidates:
            self._grab(dev)
        self.active = bool(self.devices)
        if self.active:
            self._rescan = GLib.timeout_add_seconds(2, self._hotplug)

    def _grab(self, dev):
        try:
            dev.grab()
        except OSError as ex:
            log.warning("cannot grab %s: %s", dev.path, ex)
            dev.close()
            return
        if self._has_leds(dev):
            try:
                self._saved_leds[dev.path] = dev.leds()
            except OSError:
                pass
        self.devices.append(dev)
        self.motion[dev.path] = [0, 0, 0, 0]
        self.watches[dev.path] = GLib.io_add_watch(
            dev.fd, GLib.PRIORITY_HIGH, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
            self._on_input, dev)
        self._apply_leds([dev])
        log.info("captured %s (%s)", dev.name, dev.path)

    def _hotplug(self):
        if not self.active:
            self._rescan = None
            return False
        for dev in find_input_devices(self.include_mice,
                                      exclude_paths={d.path for d in self.devices}):
            try:
                busy = bool(dev.active_keys())
            except OSError:
                busy = True
            if busy:  # grab on a later pass, once its keys are up
                dev.close()
            else:
                self._grab(dev)
        return True

    def stop(self):
        if self.active:
            log.info("released input devices")
        if self._rescan:
            GLib.source_remove(self._rescan)
            self._rescan = None
        if self._pending:
            GLib.source_remove(self._pending)
            self._pending = None
        for w in self.watches.values():
            GLib.source_remove(w)
        self.watches.clear()
        for dev in self.devices:
            try:
                if dev.path in self._saved_leds:
                    saved = self._saved_leds[dev.path]
                    for led in (e.LED_NUML, e.LED_CAPSL, e.LED_SCROLLL):
                        dev.set_led(led, 1 if led in saved else 0)
                dev.ungrab()
            except OSError:
                pass
            dev.close()
        self._saved_leds.clear()
        self.motion.clear()
        self.devices = []
        self.active = False

    def _on_input(self, fd, cond, dev):
        try:
            events = list(dev.read())
        except BlockingIOError:
            return True
        except OSError as ex:
            log.warning("lost device %s: %s", dev.path, ex)
            self._drop(dev)
            return False
        m = self.motion.setdefault(dev.path, [0, 0, 0, 0])
        for ev in events:
            if ev.type == e.EV_KEY and ev.value in (0, 1):
                self.on_key(ev.code, ev.value == 1)
            elif ev.type == e.EV_REL:
                # The *_HI_RES wheel events duplicate the plain ones; skip them.
                if ev.code == e.REL_X:
                    m[0] += ev.value
                elif ev.code == e.REL_Y:
                    m[1] += ev.value
                elif ev.code == e.REL_WHEEL:
                    m[2] += ev.value
                elif ev.code == e.REL_HWHEEL:
                    m[3] += ev.value
            elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT and any(m):
                self.on_motion(*m)
                m[:] = [0, 0, 0, 0]
        return True

    def _drop(self, dev):
        self.watches.pop(dev.path, None)
        self._saved_leds.pop(dev.path, None)
        self.motion.pop(dev.path, None)
        try:
            dev.close()
        except OSError:
            pass
        self.devices = [d for d in self.devices if d is not dev]
        if not self.devices:
            self.active = False
        if self.on_lost:
            self.on_lost(not self.devices)

    @staticmethod
    def _has_leds(dev):
        try:
            return e.EV_LED in dev.capabilities()
        except OSError:
            return False

    def set_leds(self, hid_leds):
        """Mirror the host's LED state (HID bit order: Num, Caps, Scroll)."""
        self.leds = hid_leds
        self._apply_leds()

    def _apply_leds(self, devices=None):
        for dev in self.devices if devices is None else devices:
            if not self._has_leds(dev):
                continue
            try:
                dev.set_led(e.LED_NUML, 1 if self.leds & 0x01 else 0)
                dev.set_led(e.LED_CAPSL, 1 if self.leds & 0x02 else 0)
                dev.set_led(e.LED_SCROLLL, 1 if self.leds & 0x04 else 0)
            except OSError:
                pass
