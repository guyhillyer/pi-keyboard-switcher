"""BlueZ integration: HID profile registration, pairing agent, adapter/device
management and the HID (HIDP over L2CAP) session with the host computer."""

import logging
import os
import socket
import struct
import threading

import dbus
import dbus.service
from gi.repository import GLib

from . import hid

log = logging.getLogger(__name__)

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"

PROFILE_CTRL_PATH = "/org/btkbd/hid_control"
PROFILE_INTR_PATH = "/org/btkbd/hid_interrupt"
AGENT_PATH = "/org/btkbd/agent"

SOL_BLUETOOTH = 274
BT_SECURITY = 4
BT_SECURITY_MEDIUM = 2

# HIDP message types (high nibble of the header byte)
HIDP_HANDSHAKE = 0x00
HIDP_CONTROL = 0x10
HIDP_GET_REPORT = 0x40
HIDP_SET_REPORT = 0x50
HIDP_GET_PROTOCOL = 0x60
HIDP_SET_PROTOCOL = 0x70
HIDP_GET_IDLE = 0x80
HIDP_SET_IDLE = 0x90
HIDP_DATA = 0xA0

HS_SUCCESSFUL = 0x00
HS_ERR_INVALID_REPORT_ID = 0x02
HS_ERR_UNSUPPORTED = 0x03

DATA_INPUT = 0xA1
DATA_OUTPUT = 0xA2

# A trackball reports up to 1000 times a second; merge motion into at most
# one report per interval so the Bluetooth link isn't flooded.
MOUSE_INTERVAL_MS = 8


def _clamp(v, lim):
    return max(-lim, min(lim, v))


def bluetoothd_input_plugin_disabled():
    """True if bluetoothd runs with the classic 'input' plugin disabled,
    which is required so we can own the HID PSMs (17 and 19)."""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = f.read().decode(errors="replace").split("\0")
        except OSError:
            continue
        if args and args[0].endswith("bluetoothd"):
            for i, a in enumerate(args):
                if a.startswith("--noplugin="):
                    if "input" in a.split("=", 1)[1].split(","):
                        return True
                if a in ("-P", "--noplugin") and i + 1 < len(args):
                    if "input" in args[i + 1].split(","):
                        return True
                if a.startswith("-P") and len(a) > 2 and "input" in a[2:].split(","):
                    return True
            return False
    return False


class Rejected(dbus.DBusException):
    _dbus_error_name = "org.bluez.Error.Rejected"


class Canceled(dbus.DBusException):
    _dbus_error_name = "org.bluez.Error.Canceled"


# ---------------------------------------------------------------------------
# Profile1: bluetoothd listens on the PSM and hands us the connected socket
# ---------------------------------------------------------------------------
class HidProfile(dbus.service.Object):
    def __init__(self, bus, path, kind, on_connection):
        super().__init__(bus, path)
        self.kind = kind
        self.on_connection = on_connection

    @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
    def Release(self):
        log.info("profile %s released", self.kind)

    @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device, fd, properties):
        fd = fd.take()
        log.info("incoming %s connection from %s", self.kind, device)
        sock = socket.socket(fileno=fd)
        GLib.idle_add(self.on_connection, self.kind, str(device), sock)

    @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
    def RequestDisconnection(self, device):
        log.info("disconnection requested for %s (%s)", device, self.kind)


# ---------------------------------------------------------------------------
# Agent1: pairing prompts are forwarded to the UI asynchronously
# ---------------------------------------------------------------------------
class Agent(dbus.service.Object):
    """`ui` must provide:
        confirm_passkey(device_name, passkey, done(bool))
        request_passkey(device_name, done(int|None))
        display_passkey(device_name, passkey, entered)
        cancel_prompt()
        device_name(path) -> str
    """

    def __init__(self, bus, path, ui):
        super().__init__(bus, path)
        self.ui = ui

    def _finish(self, reply, error, device, ok, value=None):
        if ok:
            reply(value) if value is not None else reply()
        else:
            error(Rejected("Rejected by user"))

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="",
                         async_callbacks=("reply", "error"))
    def RequestConfirmation(self, device, passkey, reply, error):
        name = self.ui.device_name(device)
        self.ui.confirm_passkey(
            name, int(passkey),
            lambda ok: self._finish(reply, error, device, ok))

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u",
                         async_callbacks=("reply", "error"))
    def RequestPasskey(self, device, reply, error):
        name = self.ui.device_name(device)
        self.ui.request_passkey(
            name,
            lambda pk: self._finish(reply, error, device, pk is not None,
                                    dbus.UInt32(pk or 0)))

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s",
                         async_callbacks=("reply", "error"))
    def RequestPinCode(self, device, reply, error):
        name = self.ui.device_name(device)
        self.ui.request_passkey(
            name,
            lambda pk: self._finish(reply, error, device, pk is not None,
                                    f"{pk:06d}" if pk is not None else None))

    @dbus.service.method("org.bluez.Agent1", in_signature="oqq", out_signature="")
    def DisplayPasskey(self, device, passkey, entered):
        self.ui.display_passkey(self.ui.device_name(device), int(passkey), int(entered))

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def DisplayPinCode(self, device, pincode):
        self.ui.display_passkey(self.ui.device_name(device), str(pincode), 0)

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="",
                         async_callbacks=("reply", "error"))
    def RequestAuthorization(self, device, reply, error):
        name = self.ui.device_name(device)
        self.ui.confirm_passkey(
            name, None, lambda ok: self._finish(reply, error, device, ok))

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def AuthorizeService(self, device, uuid):
        # Only paired, known hosts get here; accept.
        return

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Cancel(self):
        self.ui.cancel_prompt()


# ---------------------------------------------------------------------------
# HID session with one host
# ---------------------------------------------------------------------------
class HidSession:
    """Control + interrupt L2CAP channels to a host."""

    def __init__(self, device_path, address, on_closed, on_leds):
        self.device_path = device_path
        self.address = address
        self.on_closed = on_closed
        self.on_leds = on_leds
        self.ctrl = None
        self.intr = None
        self.watches = []
        self.report_mode = True          # False = boot protocol
        self.state = hid.KeyboardState()
        self.leds = 0
        self.closed = False
        self.buttons = 0
        self.motion = [0, 0, 0, 0]       # dx, dy, wheel, pan not yet sent
        self.motion_timer = None

    @property
    def ready(self):
        return self.ctrl is not None and self.intr is not None and not self.closed

    def attach(self, kind, sock):
        sock.setblocking(True)
        sock.settimeout(1.0)
        if kind == "control":
            if self.ctrl:
                self.ctrl.close()
            self.ctrl = sock
            handler = self._on_control
        else:
            if self.intr:
                self.intr.close()
            self.intr = sock
            handler = self._on_interrupt
        self.watches.append(GLib.io_add_watch(
            sock.fileno(), GLib.PRIORITY_DEFAULT,
            GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, handler))

    # -- incoming ----------------------------------------------------------
    def _recv(self, sock, cond):
        if cond & (GLib.IO_HUP | GLib.IO_ERR):
            return None
        try:
            data = sock.recv(1024)
        except OSError:
            return None
        return data or None

    def _on_control(self, fd, cond):
        data = self._recv(self.ctrl, cond)
        if data is None:
            self.close()
            return False
        self._handle_control(data)
        return True

    def _on_interrupt(self, fd, cond):
        data = self._recv(self.intr, cond)
        if data is None:
            self.close()
            return False
        if data[0] == DATA_OUTPUT:
            self._handle_output(data[1:])
        return True

    def _handle_output(self, payload):
        # Report mode: [report id, leds]; boot mode: [leds]
        if self.report_mode and len(payload) >= 2 and payload[0] == hid.REPORT_ID_KEYBOARD:
            self.leds = payload[1]
        elif len(payload) == 1:
            self.leds = payload[0]
        else:
            return
        self.on_leds(self.leds)

    def _handle_control(self, data):
        msg = data[0] & 0xF0
        param = data[0] & 0x0F
        log.debug("control msg %s", data.hex())
        if msg == HIDP_CONTROL:
            if param == 0x05:  # VIRTUAL_CABLE_UNPLUG
                log.info("host sent virtual cable unplug")
                self.close()
            return
        if msg == HIDP_SET_PROTOCOL:
            self.report_mode = bool(param & 0x01)
            log.info("host set %s protocol", "report" if self.report_mode else "boot")
            self._send_ctrl(bytes([HIDP_HANDSHAKE | HS_SUCCESSFUL]))
        elif msg == HIDP_GET_PROTOCOL:
            self._send_ctrl(bytes([HIDP_DATA, 1 if self.report_mode else 0]))
        elif msg == HIDP_SET_IDLE:
            self._send_ctrl(bytes([HIDP_HANDSHAKE | HS_SUCCESSFUL]))
        elif msg == HIDP_GET_IDLE:
            self._send_ctrl(bytes([HIDP_DATA, 0]))
        elif msg == HIDP_SET_REPORT:
            if (param & 0x03) == 0x02:  # output report
                self._handle_output(data[1:])
            self._send_ctrl(bytes([HIDP_HANDSHAKE | HS_SUCCESSFUL]))
        elif msg == HIDP_GET_REPORT:
            rtype = param & 0x03
            rid = data[1] if self.report_mode and len(data) > 1 else hid.REPORT_ID_KEYBOARD
            if rtype == 0x01 and rid == hid.REPORT_ID_KEYBOARD:
                body = self.state.keyboard_report()
            elif rtype == 0x01 and rid == hid.REPORT_ID_CONSUMER and self.report_mode:
                body = self.state.consumer_report()
            elif rtype == 0x01 and rid == hid.REPORT_ID_MOUSE and self.report_mode:
                body = hid.mouse_report(self.buttons)
            elif rtype == 0x02 and rid == hid.REPORT_ID_KEYBOARD:
                body = bytes([self.leds])
            else:
                self._send_ctrl(bytes([HIDP_HANDSHAKE | HS_ERR_INVALID_REPORT_ID]))
                return
            prefix = bytes([HIDP_DATA | rtype]) + (bytes([rid]) if self.report_mode else b"")
            self._send_ctrl(prefix + body)
        else:
            self._send_ctrl(bytes([HIDP_HANDSHAKE | HS_ERR_UNSUPPORTED]))

    def _send_ctrl(self, data):
        try:
            self.ctrl.send(data)
        except OSError as ex:
            log.warning("control send failed: %s", ex)
            self.close()

    # -- outgoing ----------------------------------------------------------
    def _send_intr(self, data):
        if not self.ready:
            return
        try:
            self.intr.send(data)
        except OSError as ex:
            log.warning("interrupt send failed: %s", ex)
            self.close()

    def key_event(self, code, pressed):
        if code in hid.MOUSE_BUTTON_BITS:
            bit = hid.MOUSE_BUTTON_BITS[code]
            new = (self.buttons | bit) if pressed else (self.buttons & ~bit)
            if new != self.buttons:
                self._flush_motion()      # motion before the click, in order
                self.buttons = new
                self._send_mouse(0, 0, 0, 0)
            return
        which = self.state.handle(code, pressed)
        if which == "keyboard":
            self.send_keyboard()
        elif which == "consumer" and self.report_mode:
            self._send_intr(bytes([DATA_INPUT, hid.REPORT_ID_CONSUMER])
                            + self.state.consumer_report())

    def send_keyboard(self):
        rid = bytes([hid.REPORT_ID_KEYBOARD]) if self.report_mode else b""
        self._send_intr(bytes([DATA_INPUT]) + rid + self.state.keyboard_report())

    def _send_mouse(self, dx, dy, wheel, pan):
        if self.report_mode:  # boot protocol only covers the keyboard
            self._send_intr(bytes([DATA_INPUT, hid.REPORT_ID_MOUSE])
                            + hid.mouse_report(self.buttons, dx, dy, wheel, pan))

    def mouse_motion(self, dx, dy, wheel, pan):
        m = self.motion
        m[0] += dx
        m[1] += dy
        m[2] += wheel
        m[3] += pan
        if self.motion_timer is None:
            # Idle link: send right away, then rate-limit what follows.
            self._flush_motion()
            self.motion_timer = GLib.timeout_add(MOUSE_INTERVAL_MS, self._on_motion_timer)

    def _on_motion_timer(self):
        if any(self.motion) and self.ready:
            self._flush_motion()
            return True
        self.motion_timer = None
        return False

    def _flush_motion(self):
        m = self.motion
        while any(m) and self.ready:
            parts = [_clamp(m[0], 32767), _clamp(m[1], 32767),
                     _clamp(m[2], 127), _clamp(m[3], 127)]
            for i, p in enumerate(parts):
                m[i] -= p
            self._send_mouse(*parts)

    def release_all(self):
        had_consumer = self.state.consumer != 0
        had_buttons = self.buttons != 0
        self.state.reset()
        self.buttons = 0
        self.motion = [0, 0, 0, 0]
        if self.ready:
            self.send_keyboard()
            if had_consumer and self.report_mode:
                self._send_intr(bytes([DATA_INPUT, hid.REPORT_ID_CONSUMER, 0, 0]))
            if had_buttons:
                self._send_mouse(0, 0, 0, 0)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.motion_timer:
            GLib.source_remove(self.motion_timer)
            self.motion_timer = None
        for w in self.watches:
            GLib.source_remove(w)
        self.watches = []
        # Interrupt channel first, then control (HID spec ordering).
        for s in (self.intr, self.ctrl):
            if s:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()
        self.intr = self.ctrl = None
        self.on_closed(self)


def connect_to_host(address, callback):
    """Open control + interrupt channels to a paired host from a worker thread.
    `callback(ctrl_sock, intr_sock, error)` is invoked on the GLib main loop."""

    def open_channel(psm):
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        s.setsockopt(SOL_BLUETOOTH, BT_SECURITY, struct.pack("BB", BT_SECURITY_MEDIUM, 0))
        s.settimeout(15)
        try:
            s.connect((address, psm))
        except BaseException:
            s.close()
            raise
        return s

    def worker():
        ctrl = intr = None
        try:
            ctrl = open_channel(hid.PSM_CONTROL)
            intr = open_channel(hid.PSM_INTERRUPT)
            GLib.idle_add(callback, ctrl, intr, None)
        except OSError as ex:
            if ctrl:
                ctrl.close()
            GLib.idle_add(callback, None, None, ex)

    threading.Thread(target=worker, daemon=True).start()


# ---------------------------------------------------------------------------
# Adapter / device helpers
# ---------------------------------------------------------------------------
class Bluez:
    def __init__(self, bus):
        self.bus = bus
        self.om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
        self.adapter_path = None
        for path, ifaces in self.om.GetManagedObjects().items():
            if ADAPTER_IFACE in ifaces:
                self.adapter_path = path
                break
        if not self.adapter_path:
            raise RuntimeError("No Bluetooth adapter found")
        self.adapter_obj = bus.get_object(BLUEZ, self.adapter_path)
        self.adapter = dbus.Interface(self.adapter_obj, ADAPTER_IFACE)
        self.adapter_props = dbus.Interface(self.adapter_obj, PROPS_IFACE)

    def adapter_get(self, name):
        return self.adapter_props.Get(ADAPTER_IFACE, name)

    def adapter_set(self, name, value):
        self.adapter_props.Set(ADAPTER_IFACE, name, value)

    def devices(self):
        """List of dicts for devices on our adapter."""
        out = []
        for path, ifaces in self.om.GetManagedObjects().items():
            d = ifaces.get(DEVICE_IFACE)
            if d and str(d.get("Adapter")) == self.adapter_path:
                out.append({
                    "path": str(path),
                    "address": str(d.get("Address", "")),
                    "name": str(d.get("Alias", d.get("Name", d.get("Address", "?")))),
                    "paired": bool(d.get("Paired", False)),
                    "connected": bool(d.get("Connected", False)),
                    "icon": str(d.get("Icon", "")),
                })
        return out

    def device_props(self, path):
        obj = self.bus.get_object(BLUEZ, path)
        return dbus.Interface(obj, PROPS_IFACE).GetAll(DEVICE_IFACE)

    def device_set(self, path, name, value):
        obj = self.bus.get_object(BLUEZ, path)
        dbus.Interface(obj, PROPS_IFACE).Set(DEVICE_IFACE, name, value)

    def remove_device(self, path):
        self.adapter.RemoveDevice(dbus.ObjectPath(path))

    def path_for_address(self, address):
        return f"{self.adapter_path}/dev_{address.replace(':', '_').upper()}"

    def register_profiles(self, ctrl_obj, intr_obj):
        mgr = dbus.Interface(self.bus.get_object(BLUEZ, "/org/bluez"),
                             "org.bluez.ProfileManager1")
        common = {
            "Role": "server",
            "RequireAuthentication": dbus.Boolean(True),
            "RequireAuthorization": dbus.Boolean(False),
            "AutoConnect": dbus.Boolean(False),
        }
        mgr.RegisterProfile(ctrl_obj, hid.HID_UUID, dict(
            common, Name="Pi Bluetooth Keyboard",
            PSM=dbus.UInt16(hid.PSM_CONTROL),
            ServiceRecord=hid.sdp_record_xml()))
        mgr.RegisterProfile(intr_obj, hid.INTERRUPT_UUID, dict(
            common, Name="Pi Bluetooth Keyboard (interrupt)",
            PSM=dbus.UInt16(hid.PSM_INTERRUPT)))

    def register_agent(self, agent_obj):
        mgr = dbus.Interface(self.bus.get_object(BLUEZ, "/org/bluez"),
                             "org.bluez.AgentManager1")
        mgr.RegisterAgent(agent_obj, "KeyboardDisplay")
        mgr.RequestDefaultAgent(agent_obj)
