"""Watching and exclusive capture of the local keyboard(s) and mice via evdev.

Keyboards are always open so hotkeys can be seen from anywhere. While the Pi
is the target they are only *watched*: the Pi's desktop receives the keys
normally. While a remote host is the target the devices are *grabbed*, so
only this app receives their events. Mice are opened only while grabbing.

Held-key queries use a separate "probe" handle per device: the kernel's
EVIOCGKEY ioctl (python-evdev's active_keys()) discards the key events still
queued on the handle it is called on, so calling it on the handle we read
events from would silently lose key releases.
"""

import logging

import evdev
from evdev import ecodes as e
from gi.repository import GLib

from . import hid

log = logging.getLogger(__name__)

_KEYBOARD_KEYS = {e.KEY_A, e.KEY_Z, e.KEY_SPACE, e.KEY_ENTER}
_LEDS = (e.LED_NUML, e.LED_CAPSL, e.LED_SCROLLL)


def _is_pointer(caps):
    rel = set(caps.get(e.EV_REL, []))
    return {e.REL_X, e.REL_Y} <= rel and e.BTN_LEFT in caps.get(e.EV_KEY, [])


def find_input_devices(include_keyboards=True, include_mice=False, exclude_paths=()):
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
            wanted = include_keyboards and ident in keyboard_ids and (
                _KEYBOARD_KEYS <= keys or bool(keys & set(hid.CONSUMER_USAGE)))
        if wanted:
            devices.append(dev)
        else:
            dev.close()
    return devices


class InputCapture:
    """Watches keyboards and, on request, grabs keyboards and mice.

    on_key(code, pressed, grabbed): key or mouse button press/release.
        `grabbed` is False when the Pi's desktop also received the event; the
        app must then not forward it. Autorepeat is dropped (hosts repeat).
    on_motion(dx, dy, wheel, hwheel): pointer motion from a grabbed mouse.
    on_lost(): a device disappeared; its held keys will never be released.
    """

    def __init__(self, on_key, on_motion, on_lost=None):
        self.on_key = on_key
        self.on_motion = on_motion
        self.on_lost = on_lost
        self.include_mice = False
        self.exclusive = False           # requested state
        self.devices = {}                # path -> InputDevice (events are read here)
        self.probes = {}                 # path -> InputDevice (held-key queries only)
        self.mice = set()                # paths of pointer devices
        self.grabbed = set()             # paths currently grabbed
        self.watches = {}
        self.motion = {}
        self.leds = 0
        self._saved_leds = {}
        self._retry = None
        self._rescan = None
        self._on_done = []

    # ------------------------------------------------------------ public
    def watch(self):
        """Open the keyboards (not grabbed) and start watching for hotplug."""
        for dev in find_input_devices():
            self._open(dev, mouse=False)
        if not self._rescan:
            self._rescan = GLib.timeout_add_seconds(2, self._hotplug)

    def set_exclusive(self, on, on_done=None):
        """Grab (on=True) or release all devices. Grabbing waits, per device,
        until none of its keys or buttons are held, so the Pi's desktop never
        sees a press without its release. on_done() runs once all are grabbed."""
        self.exclusive = on
        if on_done:
            self._on_done.append(on_done)
        self._sync()

    def set_include_mice(self, on):
        self.include_mice = on
        self._sync()

    @property
    def fully_grabbed(self):
        return self.exclusive and bool(self.devices) and self.grabbed == set(self.devices)

    def held_keys(self):
        """Keys and buttons the kernel reports as held, across all open devices."""
        held = set()
        for probe in self.probes.values():
            try:
                held.update(probe.active_keys())
            except OSError:
                pass
        return held

    @property
    def mice_captured(self):
        return bool(self.mice & self.grabbed)

    def set_leds(self, hid_leds):
        """Mirror a host's LED state (HID bit order: Num, Caps, Scroll) onto
        grabbed keyboards."""
        self.leds = hid_leds
        for path in self.grabbed:
            dev = self.devices[path]
            if e.EV_LED in dev.capabilities():
                self._apply_leds(dev)

    def close(self):
        self.exclusive = False
        self._sync()
        for t in (self._retry, self._rescan):
            if t:
                GLib.source_remove(t)
        self._retry = self._rescan = None
        for path in list(self.devices):
            self._forget(path)

    # ---------------------------------------------------------- internals
    def _open(self, dev, mouse):
        try:
            self.probes[dev.path] = evdev.InputDevice(dev.path)
        except OSError as ex:
            log.warning("cannot open %s: %s", dev.path, ex)
            dev.close()
            return
        self.devices[dev.path] = dev
        if mouse:
            self.mice.add(dev.path)
        self.motion[dev.path] = [0, 0, 0, 0]
        self.watches[dev.path] = GLib.io_add_watch(
            dev.fd, GLib.PRIORITY_HIGH, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
            self._on_input, dev)
        log.debug("opened %s (%s)", dev.name, dev.path)

    def _forget(self, path, closed=False):
        dev = self.devices.pop(path, None)
        probe = self.probes.pop(path, None)
        if probe:
            try:
                probe.close()
            except OSError:
                pass
        w = self.watches.pop(path, None)
        if w and not closed:
            GLib.source_remove(w)
        self.mice.discard(path)
        self.grabbed.discard(path)
        self.motion.pop(path, None)
        self._saved_leds.pop(path, None)
        if dev:
            try:
                dev.close()
            except OSError:
                pass

    def _ungrab(self, path):
        dev = self.devices[path]
        try:
            saved = self._saved_leds.pop(path, None)
            if saved is not None:
                for led in _LEDS:
                    dev.set_led(led, 1 if led in saved else 0)
            dev.ungrab()
        except OSError:
            pass
        self.grabbed.discard(path)
        log.info("released %s", dev.name)

    def _try_grab(self, path):
        dev = self.devices[path]
        try:
            if self.probes[path].active_keys():
                return  # wait until everything on it is released
            dev.grab()
        except OSError as ex:
            log.warning("cannot grab %s: %s", path, ex)
            self._forget(path)
            return
        self.grabbed.add(path)
        if e.EV_LED in dev.capabilities():
            try:
                self._saved_leds[path] = dev.leds()
            except OSError:
                pass
            self._apply_leds(dev)
        log.info("captured %s (%s)", dev.name, path)

    def _sync(self):
        """Bring devices in line with the requested state."""
        want_mice = self.exclusive and self.include_mice
        if want_mice:
            for dev in find_input_devices(include_keyboards=False, include_mice=True,
                                          exclude_paths=set(self.devices)):
                self._open(dev, mouse=True)
        else:
            for path in list(self.mice):
                if path in self.grabbed:
                    self._ungrab(path)
                self._forget(path)

        if self.exclusive:
            for path in [p for p in self.devices if p not in self.grabbed]:
                self._try_grab(path)
        else:
            for path in list(self.grabbed):
                self._ungrab(path)

        pending = self.exclusive and bool(set(self.devices) - self.grabbed)
        if pending and not self._retry:
            self._retry = GLib.timeout_add(30, self._on_retry)
        if not pending:
            if self._retry:
                GLib.source_remove(self._retry)
                self._retry = None
            callbacks, self._on_done = self._on_done, []
            if self.exclusive:
                for cb in callbacks:
                    cb()

    def _on_retry(self):
        self._retry = None
        self._sync()
        return False

    def _hotplug(self):
        new = find_input_devices(include_mice=self.exclusive and self.include_mice,
                                 exclude_paths=set(self.devices))
        for dev in new:
            self._open(dev, mouse=_is_pointer(dev.capabilities()))
        if new:
            self._sync()
        return True

    def _on_input(self, fd, cond, dev):
        try:
            events = list(dev.read())
        except BlockingIOError:
            return True
        except OSError as ex:
            log.warning("lost device %s: %s", dev.path, ex)
            self._forget(dev.path, closed=True)
            if self.on_lost:
                self.on_lost()
            return False
        grabbed = dev.path in self.grabbed
        m = self.motion.setdefault(dev.path, [0, 0, 0, 0])
        for ev in events:
            if ev.type == e.EV_KEY and ev.value in (0, 1):
                self.on_key(ev.code, ev.value == 1, grabbed)
            elif ev.type == e.EV_REL and grabbed:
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

    def _apply_leds(self, dev):
        try:
            dev.set_led(e.LED_NUML, 1 if self.leds & 0x01 else 0)
            dev.set_led(e.LED_CAPSL, 1 if self.leds & 0x02 else 0)
            dev.set_led(e.LED_SCROLLL, 1 if self.leds & 0x04 else 0)
        except OSError:
            pass
