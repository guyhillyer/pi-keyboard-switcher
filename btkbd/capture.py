"""Exclusive capture of the local keyboard(s) via evdev."""

import logging

import evdev
from evdev import ecodes as e
from gi.repository import GLib

from . import hid

log = logging.getLogger(__name__)

def find_keyboards(exclude_paths=()):
    """Return InputDevices to capture: real keyboards, plus sibling nodes of
    those same keyboards that carry media keys (their 'Consumer Control'
    interface). Nodes that only have power/sleep keys, pointers, HDMI-CEC and
    virtual devices such as bluetoothd's AVRCP remote are left alone."""
    candidates = []
    for path in evdev.list_devices():
        if path in exclude_paths:
            continue
        try:
            dev = evdev.InputDevice(path)
            keys = set(dev.capabilities().get(e.EV_KEY, []))
        except OSError:
            continue
        candidates.append((dev, keys))

    keyboard_ids = set()
    for dev, keys in candidates:
        if {e.KEY_A, e.KEY_Z, e.KEY_SPACE, e.KEY_ENTER} <= keys \
                and e.BTN_LEFT not in keys and not dev.name.startswith("vc4-hdmi"):
            keyboard_ids.add((dev.info.bustype, dev.info.vendor, dev.info.product))

    devices = []
    for dev, keys in candidates:
        ident = (dev.info.bustype, dev.info.vendor, dev.info.product)
        is_keyboard = {e.KEY_A, e.KEY_Z, e.KEY_SPACE, e.KEY_ENTER} <= keys
        is_pointer = e.BTN_LEFT in keys or e.BTN_TOUCH in keys
        forwardable = keys & (set(hid.KEYBOARD_USAGE) | set(hid.CONSUMER_USAGE))
        if ident in keyboard_ids and forwardable and not is_pointer \
                and (is_keyboard or keys & set(hid.CONSUMER_USAGE)):
            devices.append(dev)
        else:
            dev.close()
    return devices


class KeyboardCapture:
    """Grabs keyboards exclusively and reports key events via callback.

    on_key(code, pressed) is called for press (value 1) and release (value 0);
    autorepeat events are dropped because the host generates its own repeat.
    on_lost(all_gone) is called when a captured device disappears; held keys
    should then be released on the host since their key-ups will never come.
    Keyboards plugged in while capturing are grabbed too.
    """

    def __init__(self, on_key, on_lost=None):
        self.on_key = on_key
        self.on_lost = on_lost
        self.devices = []
        self.watches = {}
        self.active = False
        self._pending = None
        self.leds = 0
        self._saved_leds = {}
        self._rescan = None

    # A key that is held when we grab would have its release swallowed and
    # stay "stuck" in X; so wait until everything is released first.
    def start(self, on_started=None):
        if self.active or self._pending:
            return
        self.devices = find_keyboards()
        if not self.devices:
            log.warning("no keyboards found to capture")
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
        try:
            self._saved_leds[dev.path] = dev.leds()
        except OSError:
            pass
        self.devices.append(dev)
        self.watches[dev.path] = GLib.io_add_watch(
            dev.fd, GLib.PRIORITY_HIGH, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
            self._on_input, dev)
        self._apply_leds([dev])
        log.info("captured %s (%s)", dev.name, dev.path)

    def _hotplug(self):
        if not self.active:
            self._rescan = None
            return False
        for dev in find_keyboards(exclude_paths={d.path for d in self.devices}):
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
            log.info("released keyboards")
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
                saved = self._saved_leds.get(dev.path, [])
                for led in (e.LED_NUML, e.LED_CAPSL, e.LED_SCROLLL):
                    dev.set_led(led, 1 if led in saved else 0)
                dev.ungrab()
            except OSError:
                pass
            dev.close()
        self._saved_leds.clear()
        self.devices = []
        self.active = False

    def _on_input(self, fd, cond, dev):
        try:
            events = list(dev.read())
        except (OSError, BlockingIOError) as ex:
            if isinstance(ex, BlockingIOError):
                return True
            log.warning("lost device %s: %s", dev.path, ex)
            self._drop(dev)
            return False
        for ev in events:
            if ev.type == e.EV_KEY and ev.value in (0, 1):
                self.on_key(ev.code, ev.value == 1)
        return True

    def _drop(self, dev):
        self.watches.pop(dev.path, None)
        self._saved_leds.pop(dev.path, None)
        try:
            dev.close()
        except OSError:
            pass
        self.devices = [d for d in self.devices if d is not dev]
        if not self.devices:
            self.active = False
        if self.on_lost:
            self.on_lost(not self.devices)

    def set_leds(self, hid_leds):
        """Mirror the host's LED state (HID bit order: Num, Caps, Scroll)."""
        self.leds = hid_leds
        self._apply_leds()

    def _apply_leds(self, devices=None):
        for dev in self.devices if devices is None else devices:
            try:
                dev.set_led(e.LED_NUML, 1 if self.leds & 0x01 else 0)
                dev.set_led(e.LED_CAPSL, 1 if self.leds & 0x02 else 0)
                dev.set_led(e.LED_SCROLLL, 1 if self.leds & 0x04 else 0)
            except OSError:
                pass
