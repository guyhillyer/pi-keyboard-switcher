"""GTK front end: turns the Pi into a Bluetooth keyboard while the window has focus."""

import json
import logging
import os
import signal
import sys

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

import dbus  # noqa: E402
from dbus.mainloop.glib import DBusGMainLoop  # noqa: E402
from evdev import ecodes as e  # noqa: E402

from . import bt  # noqa: E402
from .capture import InputCapture  # noqa: E402

log = logging.getLogger("btkbd")

CONFIG_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "btkbd", "config.json")

CTRL_KEYS = {e.KEY_LEFTCTRL, e.KEY_RIGHTCTRL}
ALT_KEYS = {e.KEY_LEFTALT, e.KEY_RIGHTALT}

CSS = b"""
.capture-panel { background-color: #e0e0e0; border-radius: 10px; }
.capture-panel.capturing { background-color: #2e7d32; }
.capture-panel.capturing label { color: #ffffff; }
.capture-panel.paused { background-color: #f9a825; }
.capture-panel.waiting { background-color: #90caf9; }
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
        self.session = None
        self.connecting = False
        self.paused = False
        self.down = set()
        self.chord_armed = False
        self.chord_spoiled = False
        self.prompt_dialog = None
        self.discover_timer = None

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

        self.refresh_devices()
        self.refresh_capture_panel()
        self.refresh_discoverable()
        GLib.timeout_add(1500, self.auto_reconnect)

    # ------------------------------------------------------------------ UI
    def build_ui(self):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.win = Gtk.Window(title="Bluetooth Keyboard")
        self.win.set_default_size(620, 520)
        self.win.set_icon_name("input-keyboard")
        self.win.connect("destroy", lambda *_: self.quit())
        self.win.connect("notify::is-active", lambda *_: self.on_focus_changed())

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

        # Capture panel
        self.panel = Gtk.EventBox()
        self.panel.get_style_context().add_class("capture-panel")
        self.panel.connect("button-press-event", self.on_panel_click)
        pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=28)
        self.panel_title = Gtk.Label()
        self.panel_sub = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self.led_label = Gtk.Label()
        for w in (self.panel_title, self.panel_sub, self.led_label):
            pbox.pack_start(w, False, False, 0)
        self.panel.add(pbox)
        outer.pack_start(self.panel, False, False, 0)

        self.mouse_check = Gtk.CheckButton(
            label="Also send the mouse / trackball (press and release Ctrl+Alt to get it back)")
        self.mouse_check.set_active(self.capture.include_mice)
        self.mouse_check.connect("toggled", self.on_mouse_toggled)
        outer.pack_start(self.mouse_check, False, False, 0)

        # Paired computers
        hdr = Gtk.Label(xalign=0)
        hdr.set_markup("<b>Paired devices</b>")
        outer.pack_start(hdr, False, False, 4)
        self.device_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        sw = Gtk.ScrolledWindow(vexpand=True)
        sw.add(self.device_list)
        outer.pack_start(sw, True, True, 0)

        # Pairing controls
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

    def show_error(self, text):
        self.warning_label.set_text(text)
        self.warning.show()
        self.warning_label.show()

    def set_status(self, text):
        log.info(text)
        self.status.set_text(text)

    def host_name(self):
        if not self.session:
            return None
        try:
            p = self.bluez.device_props(self.session.device_path)
            return str(p.get("Alias", self.session.address))
        except dbus.DBusException:
            return self.session.address

    def refresh_capture_panel(self):
        ctx = self.panel.get_style_context()
        for c in ("capturing", "paused", "waiting"):
            ctx.remove_class(c)
        name = self.host_name()
        if not (self.session and self.session.ready):
            title = "Not connected"
            sub = ("Connecting…" if self.connecting else
                   "Pair a computer, or press Connect next to a paired one.")
        elif self.capture.active:
            ctx.add_class("capturing")
            if self.capture.mice_captured:
                title = f"Controlling {name}"
                sub = ("Keyboard and mouse go to the remote computer.\n"
                       "Press and release Ctrl+Alt to get them back.")
            else:
                title = f"Typing on {name}"
                sub = ("All keyboard input goes to the remote computer.\n"
                       "Click outside this window, or press and release Ctrl+Alt, to stop.")
        elif self.paused:
            ctx.add_class("paused")
            title = "Paused"
            sub = f"Click here to resume typing on {name}."
        elif self.win.is_active():
            ctx.add_class("waiting")
            title = "Release all keys…"
            sub = "Capture starts as soon as no keys or buttons are held."
        else:
            title = f"Connected to {name}"
            sub = "Click this window to type on it."
        self.panel_title.set_markup(f"<span size='xx-large' weight='bold'>"
                                    f"{GLib.markup_escape_text(title)}</span>")
        self.panel_sub.set_text(sub)
        if self.session and self.session.ready:
            leds = self.session.leds
            self.led_label.set_text(
                "    ".join(f"{'●' if leds & b else '○'} {n}"
                          for n, b in (("Num Lock", 1), ("Caps Lock", 2), ("Scroll Lock", 4))))
        else:
            self.led_label.set_text("")

    def refresh_devices(self):
        for child in self.device_list.get_children():
            self.device_list.remove(child)
        devices = [d for d in self.bluez.devices() if d["paired"]]
        # Computers first.
        devices.sort(key=lambda d: (not d["icon"].startswith("computer"), d["name"].lower()))
        if not devices:
            row = Gtk.Label(label="No paired devices yet.", margin=10)
            self.device_list.add(row)
        for d in devices:
            box = Gtk.Box(spacing=8, margin=6)
            is_session = self.session and self.session.device_path == d["path"]
            name = Gtk.Label(xalign=0)
            state = "keyboard connected" if is_session and self.session.ready else (
                "connected" if d["connected"] else "")
            name.set_markup(f"<b>{GLib.markup_escape_text(d['name'])}</b>\n"
                            f"<small>{d['address']}  {state}</small>")
            box.pack_start(name, True, True, 0)
            if is_session:
                b = Gtk.Button(label="Disconnect")
                b.connect("clicked", lambda _b: self.disconnect())
            else:
                b = Gtk.Button(label="Connect")
                b.set_sensitive(not self.connecting)
                b.connect("clicked", lambda _b, d=d: self.connect(d["address"], d["path"]))
            box.pack_start(b, False, False, 0)
            f = Gtk.Button(label="Forget")
            f.connect("clicked", lambda _b, d=d: self.forget(d))
            box.pack_start(f, False, False, 0)
            self.device_list.add(box)
        self.device_list.show_all()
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
            if "Connected" in changed and not changed["Connected"] \
                    and self.session and self.session.device_path == path:
                self.session.close()
            if {"Paired", "Connected", "Alias", "Name"} & set(changed):
                self.refresh_devices()
                self.refresh_capture_panel()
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
    def on_profile_connection(self, kind, device_path, sock):
        try:
            address = str(self.bluez.device_props(device_path)["Address"])
        except (dbus.DBusException, KeyError):
            address = "?"
        if self.session and (self.session.device_path != device_path or self.session.closed
                             or (kind == "control" and self.session.ready)):
            self.session.close()
        if not self.session:
            self.session = bt.HidSession(device_path, address,
                                         self.on_session_closed, self.on_leds)
        self.session.attach(kind, sock)
        if self.session.ready:
            self.on_session_ready()
        return False

    def connect(self, address, path):
        if self.session:
            self.session.close()
        self.connecting = True
        self.set_status(f"Connecting to {self.device_name(path)}…")
        self.refresh_devices()
        self.refresh_capture_panel()

        def done(ctrl, intr, err):
            self.connecting = False
            if err:
                name = self.device_name(path)
                if getattr(err, "errno", None) == 111:
                    self.set_status(
                        f"{name} refused the connection. It only accepts one once it has "
                        f"connected to this Pi itself: use {name}'s Bluetooth settings to "
                        "connect the first time (afterwards Connect works from here).")
                elif getattr(err, "errno", None) in (112, 113, 110) or \
                        isinstance(err, TimeoutError):
                    self.set_status(f"{name} is not reachable (off, asleep or Bluetooth off).")
                else:
                    self.set_status(f"Could not connect to {name}: {err}")
            elif self.session and self.session.ready:
                ctrl.close()  # host connected to us meanwhile
                intr.close()
            else:
                self.session = bt.HidSession(path, address, self.on_session_closed,
                                             self.on_leds)
                self.session.attach("control", ctrl)
                self.session.attach("interrupt", intr)
                self.on_session_ready()
            self.refresh_devices()
            self.refresh_capture_panel()
            return False

        bt.connect_to_host(address, done)

    def disconnect(self):
        if self.session:
            self.session.close()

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
        if self.session and self.session.device_path == d["path"]:
            self.session.close()
        try:
            self.bluez.remove_device(d["path"])
        except dbus.DBusException as ex:
            self.set_status(f"Could not remove device: {ex.get_dbus_message()}")
        if self.cfg.get("last_host") == d["address"]:
            self.cfg.pop("last_host")
            save_config(self.cfg)

    def on_session_ready(self):
        name = self.host_name()
        self.set_status(f"Keyboard connected to {name}.")
        self.cfg["last_host"] = self.session.address
        save_config(self.cfg)
        self.paused = False
        self.refresh_devices()
        self.update_capture()

    def on_session_closed(self, session):
        if session is self.session:
            self.session = None
            self.set_status("Keyboard disconnected.")
            self.update_capture()
            self.refresh_devices()

    def on_leds(self, leds):
        self.capture.set_leds(leds)
        self.refresh_capture_panel()

    def auto_reconnect(self):
        addr = self.cfg.get("last_host")
        if addr and not self.session and not self.connecting:
            path = self.bluez.path_for_address(addr)
            if any(d["path"] == path and d["paired"] for d in self.bluez.devices()):
                self.connect(addr, path)
        return False

    # ------------------------------------------------------------- capture
    def on_device_lost(self, all_gone):
        # Key-ups from a vanished device will never arrive: release everything.
        self.down.clear()
        self.chord_armed = self.chord_spoiled = False
        if self.session:
            self.session.release_all()
        if all_gone:
            self.update_capture()

    def on_mouse_toggled(self, check):
        self.capture.include_mice = check.get_active()
        self.cfg["mouse"] = self.capture.include_mice
        save_config(self.cfg)
        # Re-grab (or restart a pending grab) with the new device set.
        self.capture.stop()
        self.down.clear()
        if self.session:
            self.session.release_all()
        self.update_capture()

    def on_local_motion(self, dx, dy, wheel, hwheel):
        if self.session:
            self.session.mouse_motion(dx, dy, wheel, hwheel)

    def on_focus_changed(self):
        log.debug("window %s", "focused" if self.win.is_active() else "unfocused")
        if not self.win.is_active():
            self.paused = False  # re-focusing the window resumes capture
        self.update_capture()

    def on_panel_click(self, *_):
        if self.paused:
            log.info("resuming capture")
            self.paused = False
            self.update_capture()

    def update_capture(self):
        want = (self.win.is_active() and not self.paused
                and self.session is not None and self.session.ready)
        if want and not self.capture.active:
            self.down.clear()
            self.chord_armed = self.chord_spoiled = False
            if self.session:
                self.capture.set_leds(self.session.leds)
            self.capture.start(on_started=self.refresh_capture_panel)
        elif not want:
            self.capture.stop()
            self.down.clear()
            if self.session:
                self.session.release_all()
        self.refresh_capture_panel()

    def on_local_key(self, code, pressed):
        if pressed:
            self.down.add(code)
            if code not in CTRL_KEYS | ALT_KEYS:
                self.chord_spoiled = True
            elif self.down & CTRL_KEYS and self.down & ALT_KEYS:
                self.chord_armed = True
        else:
            self.down.discard(code)
        if self.session:
            self.session.key_event(code, pressed)
        if not self.down:
            if self.chord_armed and not self.chord_spoiled:
                log.info("Ctrl+Alt pressed: pausing capture")
                self.paused = True
                self.update_capture()
            self.chord_armed = self.chord_spoiled = False

    # ---------------------------------------------------------------- exit
    def quit(self):
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        self.capture.stop()
        if self.session:
            self.session.release_all()
            self.session.close()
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
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda: app.quit() or False)
    Gtk.main()
    return 0
