"""GTK front end: a Bluetooth keyboard switcher. The Pi's keyboard (and optionally
its mouse/trackball) can be switched between the Pi itself and any number of
paired computers with Ctrl+Alt+<digit>."""

import json
import logging
import os
import signal
import sys

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402
try:
    gi.require_version("Keybinder", "3.0")
    from gi.repository import Keybinder  # noqa: E402
except (ValueError, ImportError):
    Keybinder = None

import dbus  # noqa: E402
from dbus.mainloop.glib import DBusGMainLoop  # noqa: E402
from evdev import ecodes as e  # noqa: E402

from . import bt, tv  # noqa: E402
from .capture import InputCapture  # noqa: E402

log = logging.getLogger("btkbd")

CONFIG_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "btkbd", "config.json")

CTRL_KEYS = {e.KEY_LEFTCTRL, e.KEY_RIGHTCTRL}
ALT_KEYS = {e.KEY_LEFTALT, e.KEY_RIGHTALT}
DIGIT_KEYS = {getattr(e, f"KEY_{d}"): d for d in range(10)}
SLOTS = [str(n) for n in range(1, 10)]

CSS = b"""
.capture-panel { background-color: #e0e0e0; border-radius: 10px; }
.capture-panel.capturing { background-color: #2e7d32; }
.capture-panel.capturing label { color: #ffffff; }
.capture-panel.waiting { background-color: #90caf9; }
.osd { background-color: rgba(20, 20, 20, 0.85); }
.osd label { color: #ffffff; }
"""


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


class App:
    def __init__(self):
        self.cfg = load_config()
        if "slots" not in self.cfg:  # migrate from the single-host version
            last = self.cfg.pop("last_host", None)
            self.cfg["slots"] = {"1": last} if last else {}
            save_config(self.cfg)

        self.sessions = {}          # device path -> HidSession
        self.connecting = set()     # device paths with an outgoing connect running
        self.target = None          # None = the Pi; else a device path
        self.down = set()           # keys/buttons held, as seen through events
        self.chord_armed = False
        self.chord_spoiled = False
        self.prompt_dialog = None
        self.discover_timer = None
        self.osd = None
        self.osd_timer = None

        self.cfg.setdefault("tv", {"host": "", "inputs": {}})
        self.cfg["tv"].setdefault("wake", True)
        self.tv = tv.TvControl(self.on_tv_changed)

        self.capture = InputCapture(self.on_local_key, self.on_local_motion,
                                    on_lost=self.on_device_lost)
        self.capture.include_mice = bool(self.cfg.get("mouse", True))

        self.bus = dbus.SystemBus()
        self.bluez = bt.Bluez(self.bus)
        self.plugin_ok = bt.bluetoothd_input_plugin_disabled()

        self.build_ui()

        self.ctrl_profile = bt.HidProfile(self.bus, bt.PROFILE_CTRL_PATH, "control",
                                          self.on_profile_connection)
        self.intr_profile = bt.HidProfile(self.bus, bt.PROFILE_INTR_PATH, "interrupt",
                                          self.on_profile_connection)
        self.agent = bt.Agent(self.bus, bt.AGENT_PATH, self)
        try:
            self.bluez.register_profiles(bt.PROFILE_CTRL_PATH, bt.PROFILE_INTR_PATH)
        except dbus.DBusException as ex:
            if self.plugin_ok:  # otherwise the setup warning already explains it
                self.show_error(
                    f"Could not register the keyboard profile: {ex.get_dbus_message()}")
        try:
            self.bluez.register_agent(bt.AGENT_PATH)
        except dbus.DBusException as ex:
            log.warning("agent registration failed: %s", ex)

        try:
            if not self.bluez.adapter_get("Powered"):
                self.bluez.adapter_set("Powered", dbus.Boolean(True))
        except dbus.DBusException as ex:
            log.warning("could not power adapter: %s", ex)

        self.bus.add_signal_receiver(
            self.on_props_changed, dbus_interface=bt.PROPS_IFACE,
            signal_name="PropertiesChanged", bus_name=bt.BLUEZ, path_keyword="path")
        self.bus.add_signal_receiver(
            lambda *a: self.refresh_devices(), dbus_interface=bt.OM_IFACE,
            signal_name="InterfacesAdded", bus_name=bt.BLUEZ)
        self.bus.add_signal_receiver(
            lambda *a: self.refresh_devices(), dbus_interface=bt.OM_IFACE,
            signal_name="InterfacesRemoved", bus_name=bt.BLUEZ)

        self.capture.watch()
        self.claim_hotkeys_from_x()
        self.tv.configure(self.cfg["tv"].get("host"))
        self.refresh_all()
        self.refresh_discoverable()
        GLib.timeout_add(1500, self.auto_reconnect)

    def claim_hotkeys_from_x(self):
        """While the Pi is in use the keyboards aren't grabbed, so Ctrl+Alt+digit
        would also reach the focused window (bash shows "(arg: 0)"). Claim
        those combinations from the X server so it keeps them to itself; the
        switch itself is still done by the evdev watch in on_local_key()."""
        if Keybinder is None:
            log.info("Keybinder (gir1.2-keybinder-3.0) not available: Ctrl+Alt+digit "
                     "will also reach the Pi's focused window")
            return
        Keybinder.init()
        for d in range(10):
            if not Keybinder.bind(f"<Ctrl><Alt>{d}", lambda *_: None):
                log.warning("could not claim Ctrl+Alt+%d from X (another program "
                            "has it); it will also reach the focused window", d)

    # --------------------------------------------------------------- slots
    @property
    def slots(self):
        return self.cfg["slots"]

    def slot_of(self, address):
        return next((s for s, a in self.slots.items() if a == address), None)

    def assign_slot(self, address, slot):
        for s in [s for s, a in self.slots.items() if a == address or s == slot]:
            del self.slots[s]
        if slot:
            self.slots[slot] = address
        save_config(self.cfg)

    def ensure_slot(self, address):
        if not self.slot_of(address):
            free = next((s for s in SLOTS if s not in self.slots), None)
            if free:
                self.assign_slot(address, free)

    def paired_path(self, address):
        path = self.bluez.path_for_address(address)
        if any(d["path"] == path and d["paired"] for d in self.bluez.devices()):
            return path
        return None

    def target_name(self, target="current"):
        target = self.target if target == "current" else target
        return "Pi" if target is None else self.device_name(target)

    def address_of(self, path):
        s = self.sessions.get(path)
        if s:
            return s.address
        try:
            return str(self.bluez.device_props(path)["Address"])
        except (dbus.DBusException, KeyError):
            return None

    # ------------------------------------------------------------------ TV
    # cfg["tv"] = {"host": "192.168.x.y", "wake": true,
    #             "inputs": {"pi": "HDMI_1", "<bt addr>": "HDMI_2"}}
    def tv_key(self, target):
        return "pi" if target is None else self.address_of(target)

    def tv_input(self):
        """The TV input for the computer in use, or None (no TV, or "no change")."""
        tvcfg = self.cfg.get("tv") or {}
        if not tvcfg.get("host"):
            return None
        return tvcfg.get("inputs", {}).get(self.tv_key(self.target))

    def switch_tv(self):
        input_id = self.tv_input()
        if input_id:
            self.tv.switch(input_id)
        self.tv_activity()

    def tv_activity(self):
        """Keyboard/mouse activity: wake the TV if it is in standby."""
        tvcfg = self.cfg.get("tv") or {}
        if tvcfg.get("host") and tvcfg.get("wake", True):
            self.tv.nudge(self.tv_input())

    def on_tv_wake_toggled(self, check):
        self.cfg["tv"]["wake"] = check.get_active()
        save_config(self.cfg)

    def on_tv_host_set(self, *_):
        host = self.tv_entry.get_text().strip()
        if host != self.cfg["tv"].get("host", ""):
            self.cfg["tv"]["host"] = host
            save_config(self.cfg)
            self.tv.configure(host)
            self.refresh_devices()
        return False

    def on_tv_input_changed(self, combo, key):
        input_id = combo.get_active_id() or None
        inputs = self.cfg["tv"]["inputs"]
        if input_id:
            inputs[key] = input_id
        else:
            inputs.pop(key, None)
        save_config(self.cfg)

    def on_tv_changed(self):
        t = self.tv
        if not tv.AVAILABLE:
            text = ("TV switching needs bscpylgtv. Install it into .venv "
                    "(see README) and restart.")
        elif t.status == "off":
            text = "Enter the TV's network address to switch its input along with the keyboard."
        elif t.status == "connected":
            text = "Connected."
        elif t.status in ("connecting",):
            text = "Connecting…"
        else:
            text = t.message
        self.tv_status.set_text(text)
        self.tv_retry.set_visible(t.status == "error")
        if t.status == "connected" and t.inputs != getattr(self, "_shown_inputs", None):
            self._shown_inputs = list(t.inputs)
            self.refresh_devices()

    def tv_combo(self, key):
        """The per-computer "which TV input" chooser, or None if no TV is set up."""
        if not (tv.AVAILABLE and self.cfg["tv"].get("host")):
            return None
        combo = Gtk.ComboBoxText(tooltip_text="TV input to show when this computer is in use")
        combo.append("", "TV: no change")
        known = set()
        for i in self.tv.inputs:
            label = i["id"].replace("_", " ")
            extra = [x for x in (i["label"], i.get("source")) if x and x != label]
            if not i["connected"]:
                extra.append("nothing plugged in")
            if extra:
                label += f" ({', '.join(extra)})"
            combo.append(i["id"], f"TV: {label}")
            known.add(i["id"])
        current = self.cfg["tv"]["inputs"].get(key)
        if current and current not in known:  # TV not reachable yet: keep the setting
            combo.append(current, f"TV: {current.replace('_', ' ')}")
        combo.set_active_id(current or "")
        combo.connect("changed", self.on_tv_input_changed, key)
        return combo

    # ------------------------------------------------------------------ UI
    def build_ui(self):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.win = Gtk.Window(title="Bluetooth Keyboard")
        self.win.set_default_size(820, 600)
        self.win.set_icon_name("input-keyboard")
        self.win.connect("destroy", lambda *_: self.quit())

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)
        self.win.add(outer)

        self.warning = Gtk.InfoBar(message_type=Gtk.MessageType.WARNING)
        self.warning_label = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.warning.get_content_area().add(self.warning_label)
        self.warning.set_no_show_all(True)
        outer.pack_start(self.warning, False, False, 0)
        if not self.plugin_ok:
            self.show_error(
                "bluetoothd is running with its 'input' plugin enabled, so the "
                "keyboard service cannot listen for connections. Run "
                "'sudo ./setup.sh' once (see README).")

        # Target panel
        self.panel = Gtk.EventBox()
        self.panel.get_style_context().add_class("capture-panel")
        pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=24)
        self.panel_title = Gtk.Label()
        self.panel_sub = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self.led_label = Gtk.Label()
        self.legend = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        for w in (self.panel_title, self.panel_sub, self.led_label, self.legend):
            pbox.pack_start(w, False, False, 0)
        self.panel.add(pbox)
        outer.pack_start(self.panel, False, False, 0)

        self.mouse_check = Gtk.CheckButton(
            label="Also send the mouse / trackball to the other computers")
        self.mouse_check.set_active(self.capture.include_mice)
        self.mouse_check.connect("toggled", self.on_mouse_toggled)
        outer.pack_start(self.mouse_check, False, False, 0)

        tvbox = Gtk.Box(spacing=8)
        tvbox.pack_start(Gtk.Label(label="LG TV address:"), False, False, 0)
        self.tv_entry = Gtk.Entry(placeholder_text="none", width_chars=16,
                                  text=self.cfg["tv"].get("host", ""),
                                  sensitive=tv.AVAILABLE)
        self.tv_entry.connect("activate", self.on_tv_host_set)
        self.tv_entry.connect("focus-out-event", self.on_tv_host_set)
        tvbox.pack_start(self.tv_entry, False, False, 0)
        self.tv_retry = Gtk.Button(label="Retry")
        self.tv_retry.connect("clicked", lambda _b: self.tv.refresh())
        self.tv_retry.set_no_show_all(True)
        tvbox.pack_start(self.tv_retry, False, False, 0)
        self.tv_wake = Gtk.CheckButton(
            label="Wake it on key press", active=self.cfg["tv"]["wake"],
            sensitive=tv.AVAILABLE,
            tooltip_text="If the TV is in standby, turn it on (over HDMI-CEC) when "
                         "a key is pressed or the mouse moves")
        self.tv_wake.connect("toggled", self.on_tv_wake_toggled)
        tvbox.pack_start(self.tv_wake, False, False, 0)
        self.tv_status = Gtk.Label(xalign=0, wrap=True)
        self.tv_status.get_style_context().add_class("dim-label")
        tvbox.pack_start(self.tv_status, True, True, 0)
        outer.pack_start(tvbox, False, False, 0)

        hdr = Gtk.Label(xalign=0)
        hdr.set_markup("<b>Computers</b>   <small>(slot = the digit in Ctrl+Alt+digit)</small>")
        outer.pack_start(hdr, False, False, 4)
        self.device_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        sw = Gtk.ScrolledWindow(vexpand=True)
        sw.add(self.device_list)
        outer.pack_start(sw, True, True, 0)

        bar = Gtk.Box(spacing=8)
        self.pair_button = Gtk.Button(label="Pair new computer…")
        self.pair_button.connect("clicked", self.on_pair_clicked)
        self.pair_status = Gtk.Label(xalign=0, wrap=True)
        bar.pack_start(self.pair_button, False, False, 0)
        bar.pack_start(self.pair_status, True, True, 0)
        outer.pack_start(bar, False, False, 0)

        self.status = Gtk.Label(xalign=0, wrap=True)
        self.status.get_style_context().add_class("dim-label")
        outer.pack_start(self.status, False, False, 0)

        self.win.show_all()
        self.on_tv_changed()

    def show_error(self, text):
        self.warning_label.set_text(text)
        self.warning.show()
        self.warning_label.show()

    def set_status(self, text):
        log.info(text)
        self.status.set_text(text)

    def refresh_all(self):
        self.refresh_devices()
        self.refresh_capture_panel()
        return False

    def refresh_capture_panel(self):
        ctx = self.panel.get_style_context()
        for c in ("capturing", "waiting"):
            ctx.remove_class(c)
        name = self.target_name()
        session = self.sessions.get(self.target)
        back = "Ctrl+Alt+0 (or tap Ctrl+Alt) returns to the Pi."
        if self.target is None:
            title = "Pi"
            sub = "The keyboard and mouse work on this Pi."
        elif not (session and session.ready):
            ctx.add_class("waiting")
            title = f"→ {name}"
            sub = (f"Connecting to {name}…" if self.target in self.connecting else
                   f"{name} is not connected. Press any key to connect.") + "\n" + back
        elif not self.capture.fully_grabbed:
            ctx.add_class("waiting")
            title = f"→ {name}"
            sub = "Release all keys and buttons…\n" + back
        else:
            ctx.add_class("capturing")
            title = f"→ {name}"
            what = ("Keyboard and mouse go" if self.capture.mice_captured
                    else "The keyboard goes")
            sub = f"{what} to {name}.\n{back}"
        self.panel_title.set_markup(f"<span size='xx-large' weight='bold'>"
                                    f"{GLib.markup_escape_text(title)}</span>")
        self.panel_sub.set_text(sub)
        if session and session.ready:
            leds = session.leds
            self.led_label.set_text(
                "    ".join(f"{'●' if leds & b else '○'} {n}"
                          for n, b in (("Num Lock", 1), ("Caps Lock", 2), ("Scroll Lock", 4))))
        else:
            self.led_label.set_text("")
        keys = ["Ctrl+Alt+0  Pi"]
        for slot in SLOTS:
            addr = self.slots.get(slot)
            path = addr and self.bluez.path_for_address(addr)
            if path:
                keys.append(f"Ctrl+Alt+{slot}  {self.device_name(path)}")
        self.legend.set_markup(f"<small>{GLib.markup_escape_text('     '.join(keys))}</small>")

    def refresh_devices(self):
        for child in self.device_list.get_children():
            self.device_list.remove(child)

        # The Pi itself.
        box = Gtk.Box(spacing=8, margin=6)
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup("<b>This Pi</b>\n<small>slot 0</small>")
        box.pack_start(lbl, True, True, 0)
        tvc = self.tv_combo("pi")
        if tvc:
            box.pack_start(tvc, False, False, 0)
        b = Gtk.Button(label="Use")
        b.set_sensitive(self.target is not None)
        b.connect("clicked", lambda _b: self.switch_to(None))
        box.pack_start(b, False, False, 0)
        self.device_list.add(box)

        devices = [d for d in self.bluez.devices() if d["paired"]]
        devices.sort(key=lambda d: (self.slot_of(d["address"]) or "z", d["name"].lower()))
        for d in devices:
            path = d["path"]
            session = self.sessions.get(path)
            box = Gtk.Box(spacing=8, margin=6)
            if session and session.ready:
                state = "keyboard connected"
            elif path in self.connecting:
                state = "connecting…"
            else:
                state = "connected" if d["connected"] else "not connected"
            if path == self.target:
                state += " · in use"
            name = Gtk.Label(xalign=0)
            name.set_markup(f"<b>{GLib.markup_escape_text(d['name'])}</b>\n"
                            f"<small>{d['address']}  {state}</small>")
            box.pack_start(name, True, True, 0)

            combo = Gtk.ComboBoxText()
            combo.append("", "no slot")
            for s in SLOTS:
                combo.append(s, f"slot {s}")
            combo.set_active_id(self.slot_of(d["address"]) or "")
            combo.connect("changed", self.on_slot_changed, d["address"])
            box.pack_start(combo, False, False, 0)

            tvc = self.tv_combo(d["address"])
            if tvc:
                box.pack_start(tvc, False, False, 0)

            use = Gtk.Button(label="Use")
            use.set_sensitive(path != self.target)
            use.connect("clicked", lambda _b, p=path: self.switch_to(p))
            box.pack_start(use, False, False, 0)

            if session:
                c = Gtk.Button(label="Disconnect")
                c.connect("clicked", lambda _b, p=path: self.disconnect(p))
            else:
                c = Gtk.Button(label="Connect")
                c.set_sensitive(path not in self.connecting)
                c.connect("clicked", lambda _b, d=d: self.connect(d["address"], d["path"]))
            box.pack_start(c, False, False, 0)

            f = Gtk.Button(label="Forget")
            f.connect("clicked", lambda _b, d=d: self.forget(d))
            box.pack_start(f, False, False, 0)
            self.device_list.add(box)
        self.device_list.show_all()
        return False

    def on_slot_changed(self, combo, address):
        self.assign_slot(address, combo.get_active_id() or None)
        GLib.idle_add(self.refresh_all)  # don't destroy the combo inside its own signal

    def show_osd(self, text):
        """Briefly show the new target in the middle of the Pi's screen."""
        if self.osd is None:
            self.osd = Gtk.Window(type=Gtk.WindowType.POPUP)
            self.osd.get_style_context().add_class("osd")
            self.osd_label = Gtk.Label(margin=24)
            self.osd.add(self.osd_label)
        self.osd_label.set_markup(f"<span size='xx-large' weight='bold'>"
                                  f"{GLib.markup_escape_text(text)}</span>")
        self.osd.resize(1, 1)
        self.osd.show_all()
        display = Gdk.Display.get_default()
        _, px, py = display.get_default_seat().get_pointer().get_position()
        geo = display.get_monitor_at_point(px, py).get_geometry()
        w, h = self.osd.get_size()
        self.osd.move(geo.x + (geo.width - w) // 2, geo.y + (geo.height - h) // 2)
        if self.osd_timer:
            GLib.source_remove(self.osd_timer)
        self.osd_timer = GLib.timeout_add(1200, self._hide_osd)

    def _hide_osd(self):
        self.osd.hide()
        self.osd_timer = None
        return False

    def refresh_discoverable(self):
        try:
            disc = bool(self.bluez.adapter_get("Discoverable"))
            alias = str(self.bluez.adapter_get("Alias"))
        except dbus.DBusException:
            disc, alias = False, "?"
        if disc:
            self.pair_button.set_label("Stop pairing")
            self.pair_status.set_markup(
                f"Visible as <b>{GLib.markup_escape_text(alias)}</b>. On the other computer, "
                "open Bluetooth settings and pair with it.")
            if not self.discover_timer:
                self.discover_timer = GLib.timeout_add_seconds(1, self.refresh_discoverable)
        else:
            self.pair_button.set_label("Pair new computer…")
            self.pair_status.set_text("")
            if self.discover_timer:
                GLib.source_remove(self.discover_timer)
                self.discover_timer = None
            return False
        return True

    # ------------------------------------------------------------ pairing
    def on_pair_clicked(self, _btn):
        try:
            if self.bluez.adapter_get("Discoverable"):
                self.bluez.adapter_set("Discoverable", dbus.Boolean(False))
            else:
                self.bluez.adapter_set("Pairable", dbus.Boolean(True))
                self.bluez.adapter_set("DiscoverableTimeout", dbus.UInt32(180))
                self.bluez.adapter_set("Discoverable", dbus.Boolean(True))
        except dbus.DBusException as ex:
            self.set_status(f"Could not change discoverable mode: {ex.get_dbus_message()}")
        self.refresh_discoverable()

    # Agent UI callbacks -------------------------------------------------
    def device_name(self, path):
        try:
            p = self.bluez.device_props(path)
            return str(p.get("Alias", p.get("Address", path)))
        except dbus.DBusException:
            return str(path)

    def _prompt(self, dialog, on_response):
        # The local keyboard and mouse are needed to answer the dialog.
        self.switch_to(None)
        self.cancel_prompt()
        self.prompt_dialog = dialog

        def handler(dlg, resp):
            if self.prompt_dialog is dlg:
                self.prompt_dialog = None
            on_response(dlg, resp)
            dlg.destroy()
        dialog.connect("response", handler)
        dialog.show_all()
        dialog.present()

    def confirm_passkey(self, name, passkey, done):
        if passkey is None:
            text, sec = f"Allow {name} to pair?", ""
        else:
            text = f"Pair with {name}?"
            sec = (f"Check that {name} shows this code:\n\n"
                   f"<span size='xx-large' weight='bold'>{passkey:06d}</span>")
        d = Gtk.MessageDialog(transient_for=self.win, modal=True,
                              message_type=Gtk.MessageType.QUESTION,
                              buttons=Gtk.ButtonsType.YES_NO, text=text)
        if sec:
            d.format_secondary_markup(sec)
        self._prompt(d, lambda _d, r: done(r == Gtk.ResponseType.YES))

    def request_passkey(self, name, done):
        d = Gtk.MessageDialog(transient_for=self.win, modal=True,
                              message_type=Gtk.MessageType.QUESTION,
                              buttons=Gtk.ButtonsType.OK_CANCEL,
                              text=f"Enter the code shown on {name}")
        entry = Gtk.Entry(activates_default=True, max_length=6)
        d.get_message_area().pack_start(entry, False, False, 0)
        d.set_default_response(Gtk.ResponseType.OK)

        def resp(_d, r):
            txt = entry.get_text().strip()
            done(int(txt) if r == Gtk.ResponseType.OK and txt.isdigit() else None)
        self._prompt(d, resp)

    def display_passkey(self, name, passkey, entered):
        if isinstance(self.prompt_dialog, Gtk.MessageDialog) and \
                getattr(self.prompt_dialog, "is_display", False):
            self.prompt_dialog.format_secondary_markup(self._passkey_markup(passkey, entered))
            return
        d = Gtk.MessageDialog(transient_for=self.win, modal=False,
                              message_type=Gtk.MessageType.INFO,
                              buttons=Gtk.ButtonsType.CLOSE,
                              text=f"Type this code on {name}, then press Enter")
        d.is_display = True
        d.format_secondary_markup(self._passkey_markup(passkey, entered))
        self._prompt(d, lambda *_: None)

    @staticmethod
    def _passkey_markup(passkey, entered):
        code = f"{passkey:06d}" if isinstance(passkey, int) else str(passkey)
        return f"<span size='xx-large' weight='bold'>{code}</span>\n{entered} typed"

    def cancel_prompt(self):
        if self.prompt_dialog:
            d, self.prompt_dialog = self.prompt_dialog, None
            d.response(Gtk.ResponseType.CANCEL)

    # --------------------------------------------------------- BlueZ events
    def on_props_changed(self, iface, changed, invalidated, path=None):
        if iface == bt.DEVICE_IFACE:
            if changed.get("Paired"):
                self.on_newly_paired(path)
            if "Connected" in changed and not changed["Connected"] and path in self.sessions:
                self.sessions[path].close()
            if {"Paired", "Connected", "Alias", "Name"} & set(changed):
                self.refresh_all()
        elif iface == bt.ADAPTER_IFACE and "Discoverable" in changed:
            self.refresh_discoverable()

    def on_newly_paired(self, path):
        try:
            self.bluez.device_set(path, "Trusted", dbus.Boolean(True))
        except dbus.DBusException as ex:
            log.warning("could not trust %s: %s", path, ex)
        self.cancel_prompt()
        name = self.device_name(path)
        self.set_status(f"Paired with {name}. Waiting for {name} to connect — if it "
                        "doesn't within a few seconds, click Connect for this Pi in "
                        f"{name}'s Bluetooth settings.")
        try:
            self.bluez.adapter_set("Discoverable", dbus.Boolean(False))
        except dbus.DBusException:
            pass

    # ------------------------------------------------------------ sessions
    def new_session(self, path, address):
        s = bt.HidSession(path, address, self.on_session_closed,
                          lambda leds, p=path: self.on_leds(p, leds))
        self.sessions[path] = s
        return s

    def on_profile_connection(self, kind, device_path, sock):
        try:
            address = str(self.bluez.device_props(device_path)["Address"])
        except (dbus.DBusException, KeyError):
            address = "?"
        s = self.sessions.get(device_path)
        if s and (s.closed or (kind == "control" and s.ready)):
            s.close()  # stale; the host is reconnecting
            s = None
        if s is None:
            s = self.new_session(device_path, address)
        s.attach(kind, sock)
        if s.ready:
            self.on_session_ready(s)
        return False

    def connect(self, address, path):
        if path in self.connecting:
            return
        self.connecting.add(path)
        name = self.device_name(path)
        self.set_status(f"Connecting to {name}…")
        self.refresh_all()

        def done(ctrl, intr, err):
            self.connecting.discard(path)
            if err:
                if getattr(err, "errno", None) == 111:
                    try:
                        me = str(self.bluez.adapter_get("Address"))
                    except dbus.DBusException:
                        me = "<this Pi's address>"
                    msg = (f"{name} refused the connection. It only accepts connections "
                           "started by this Pi if it trusts the Pi. On a Linux computer, "
                           f"run 'bluetoothctl trust {me}' there once. Until then, connect "
                           f"from {name}'s Bluetooth settings.")
                elif getattr(err, "errno", None) in (112, 113, 110) or \
                        isinstance(err, TimeoutError):
                    msg = f"{name} is not reachable (off, asleep or Bluetooth off)."
                else:
                    msg = f"Could not connect to {name}: {err}"
                if self.target == path:
                    self.switch_to(None)
                    msg += " Switched back to the Pi."
                self.set_status(msg)
            else:
                s = self.sessions.get(path)
                if s and s.ready:
                    ctrl.close()  # the host connected to us meanwhile
                    intr.close()
                else:
                    if s:
                        s.close()
                    s = self.new_session(path, address)
                    s.attach("control", ctrl)
                    s.attach("interrupt", intr)
                    self.on_session_ready(s)
            self.refresh_all()
            return False

        bt.connect_to_host(address, done)

    def wake(self, path):
        """Connect to a target whose link is down, like a keyboard waking up."""
        if path in self.connecting or (path in self.sessions and self.sessions[path].ready):
            return
        try:
            address = str(self.bluez.device_props(path)["Address"])
        except (dbus.DBusException, KeyError):
            return
        self.connect(address, path)

    def disconnect(self, path):
        if self.target == path:
            self.switch_to(None)
        if path in self.sessions:
            self.sessions[path].close()

    def forget(self, d):
        dlg = Gtk.MessageDialog(transient_for=self.win, modal=True,
                                message_type=Gtk.MessageType.QUESTION,
                                buttons=Gtk.ButtonsType.YES_NO,
                                text=f"Forget {d['name']}?")
        dlg.format_secondary_text("You will need to pair again to use it.")
        resp = dlg.run()
        dlg.destroy()
        if resp != Gtk.ResponseType.YES:
            return
        self.disconnect(d["path"])
        try:
            self.bluez.remove_device(d["path"])
        except dbus.DBusException as ex:
            self.set_status(f"Could not remove device: {ex.get_dbus_message()}")
        self.assign_slot(d["address"], None)
        self.refresh_all()

    def on_session_ready(self, s):
        self.ensure_slot(s.address)
        name = self.device_name(s.device_path)
        slot = self.slot_of(s.address)
        self.set_status(f"Keyboard connected to {name}"
                        + (f" (Ctrl+Alt+{slot})." if slot else "."))
        if s.device_path == self.target:
            self.capture.set_leds(s.leds)
        self.refresh_all()

    def on_session_closed(self, s):
        if self.sessions.get(s.device_path) is not s:
            return
        del self.sessions[s.device_path]
        name = self.device_name(s.device_path)
        if s.device_path == self.target:
            self.capture.set_leds(0)
            self.set_status(f"{name} disconnected. Press any key to reconnect, "
                            "or Ctrl+Alt+0 to return to the Pi.")
        else:
            self.set_status(f"{name} disconnected.")
        self.refresh_all()

    def on_leds(self, path, leds):
        if path == self.target:
            self.capture.set_leds(leds)
            self.refresh_capture_panel()

    def auto_reconnect(self):
        for address in self.slots.values():
            path = self.paired_path(address)
            if path and path not in self.sessions:
                self.connect(address, path)
        return False

    # ----------------------------------------------------------- switching
    def switch_to(self, target):
        if target == self.target:
            if target is not None:
                self.wake(target)
            self.switch_tv()  # re-sync, e.g. after the TV remote was used
            return
        old = self.sessions.get(self.target)
        if old:
            old.release_all()
        self.target = target
        log.info("switched to %s", self.target_name())
        if target is None:
            self.capture.set_exclusive(False)
        else:
            self.capture.set_exclusive(True, on_done=self.refresh_capture_panel)
            s = self.sessions.get(target)
            self.capture.set_leds(s.leds if s else 0)
            self.wake(target)
        self.switch_tv()
        self.show_osd(f"→ {self.target_name()}")
        self.refresh_all()

    def hotkey(self, digit):
        if digit == 0:
            self.switch_to(None)
            return
        address = self.slots.get(str(digit))
        path = address and self.paired_path(address)
        if path:
            self.switch_to(path)
        else:
            self.show_osd(f"Slot {digit} is empty")
            self.set_status(f"No computer is assigned to Ctrl+Alt+{digit}.")

    # ------------------------------------------------------------- input
    def on_device_lost(self):
        # Key-ups from a vanished device will never arrive: release everything.
        self.down.clear()
        self.chord_armed = self.chord_spoiled = False
        s = self.sessions.get(self.target)
        if s:
            s.release_all()
        self.refresh_capture_panel()

    def on_mouse_toggled(self, check):
        self.cfg["mouse"] = check.get_active()
        save_config(self.cfg)
        s = self.sessions.get(self.target)
        if s:
            s.release_all()
        self.capture.set_include_mice(check.get_active())
        self.refresh_capture_panel()

    def forward(self, send):
        """Run send(session) for the current remote target, connecting first
        if its link is down (the input that woke it is dropped)."""
        if self.target is None:
            return
        s = self.sessions.get(self.target)
        if s and s.ready:
            send(s)
        else:
            self.wake(self.target)

    def on_local_motion(self, dx, dy, wheel, hwheel):
        self.tv_activity()
        self.forward(lambda s: s.mouse_motion(dx, dy, wheel, hwheel))

    def on_local_key(self, code, pressed, grabbed):
        """Every key event from every keyboard arrives here, grabbed or not:
        hotkeys work whichever computer is in use. Only grabbed events are
        forwarded; ungrabbed ones were already delivered to the Pi's desktop.

        The hotkey digit's press is never forwarded. Its release is: the host
        never saw the press, so the release does nothing there, and there is
        no "swallow the next release" state that could go stale."""
        if pressed:
            self.tv_activity()
            # Self-heal: forget keys the kernel no longer reports as held, in
            # case a release event was ever missed.
            self.down &= self.capture.held_keys() | {code}
            ctrl_alt = bool(self.down & CTRL_KEYS) and bool(self.down & ALT_KEYS)
            only_ctrl_alt = not (self.down - CTRL_KEYS - ALT_KEYS)
            self.down.add(code)
            if code in DIGIT_KEYS and ctrl_alt and only_ctrl_alt:
                self.chord_spoiled = True
                self.hotkey(DIGIT_KEYS[code])
                return
            if code not in CTRL_KEYS | ALT_KEYS:
                self.chord_spoiled = True
            elif self.down & CTRL_KEYS and self.down & ALT_KEYS:
                self.chord_armed = True
        else:
            self.down.discard(code)
        if grabbed:
            if pressed:
                self.forward(lambda s: s.key_event(code, True))
            else:  # never wake a host just to tell it about a release
                s = self.sessions.get(self.target)
                if s and s.ready:
                    s.key_event(code, False)
        if not self.down:
            if self.chord_armed and not self.chord_spoiled and self.target is not None:
                log.info("Ctrl+Alt tapped: back to the Pi")
                self.switch_to(None)
            self.chord_armed = self.chord_spoiled = False

    # ---------------------------------------------------------------- exit
    def quit(self):
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        self.capture.close()
        for s in list(self.sessions.values()):
            s.release_all()
            s.close()
        try:
            if self.bluez.adapter_get("Discoverable"):
                self.bluez.adapter_set("Discoverable", dbus.Boolean(False))
        except dbus.DBusException:
            pass
        Gtk.main_quit()


def main():
    logging.basicConfig(
        level=logging.DEBUG if "-v" in sys.argv else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s: %(message)s")
    # -v is for this app's own detail. The TV libraries are chatty at debug
    # level (websockets logs every keep-alive PING/PONG, twice a second).
    for name in ("websockets", "bscpylgtv", "sqlitedict"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.INFO)
    DBusGMainLoop(set_as_default=True)
    try:
        app = App()
    except (RuntimeError, dbus.DBusException) as ex:
        dlg = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR,
                                buttons=Gtk.ButtonsType.CLOSE,
                                text="Bluetooth Keyboard could not start")
        dlg.format_secondary_text(str(ex))
        dlg.run()
        return 1
    if "--minimized" in sys.argv:
        app.win.iconify()
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: app.quit() or False)
    Gtk.main()
    return 0
