"""HID definitions: report descriptor, SDP record, evdev -> HID usage maps,
and the keyboard state machine that turns key events into HID reports."""

from evdev import ecodes as e

# ---------------------------------------------------------------------------
# Report descriptor
#   Report ID 1: standard keyboard (modifiers, reserved, 6 keys) + LED output
#   Report ID 2: consumer control (one 16-bit usage: volume, media, ...)
# ---------------------------------------------------------------------------
REPORT_ID_KEYBOARD = 1
REPORT_ID_CONSUMER = 2
REPORT_ID_MOUSE = 3

REPORT_DESCRIPTOR = bytes([
    0x05, 0x01,        # Usage Page (Generic Desktop)
    0x09, 0x06,        # Usage (Keyboard)
    0xA1, 0x01,        # Collection (Application)
    0x85, 0x01,        #   Report ID (1)
    0x05, 0x07,        #   Usage Page (Keyboard/Keypad)
    0x19, 0xE0,        #   Usage Minimum (Left Control)
    0x29, 0xE7,        #   Usage Maximum (Right GUI)
    0x15, 0x00,        #   Logical Minimum (0)
    0x25, 0x01,        #   Logical Maximum (1)
    0x75, 0x01,        #   Report Size (1)
    0x95, 0x08,        #   Report Count (8)
    0x81, 0x02,        #   Input (Data, Variable, Absolute)  ; modifiers
    0x95, 0x01,        #   Report Count (1)
    0x75, 0x08,        #   Report Size (8)
    0x81, 0x01,        #   Input (Constant)                  ; reserved
    0x95, 0x05,        #   Report Count (5)
    0x75, 0x01,        #   Report Size (1)
    0x05, 0x08,        #   Usage Page (LEDs)
    0x19, 0x01,        #   Usage Minimum (Num Lock)
    0x29, 0x05,        #   Usage Maximum (Kana)
    0x91, 0x02,        #   Output (Data, Variable, Absolute) ; LEDs
    0x95, 0x01,        #   Report Count (1)
    0x75, 0x03,        #   Report Size (3)
    0x91, 0x01,        #   Output (Constant)                 ; LED padding
    0x95, 0x06,        #   Report Count (6)
    0x75, 0x08,        #   Report Size (8)
    0x15, 0x00,        #   Logical Minimum (0)
    0x26, 0xFF, 0x00,  #   Logical Maximum (255)
    0x05, 0x07,        #   Usage Page (Keyboard/Keypad)
    0x19, 0x00,        #   Usage Minimum (0)
    0x2A, 0xFF, 0x00,  #   Usage Maximum (255)
    0x81, 0x00,        #   Input (Data, Array)               ; 6 key slots
    0xC0,              # End Collection

    0x05, 0x0C,        # Usage Page (Consumer)
    0x09, 0x01,        # Usage (Consumer Control)
    0xA1, 0x01,        # Collection (Application)
    0x85, 0x02,        #   Report ID (2)
    0x15, 0x00,        #   Logical Minimum (0)
    0x26, 0xFF, 0x03,  #   Logical Maximum (0x3FF)
    0x19, 0x00,        #   Usage Minimum (0)
    0x2A, 0xFF, 0x03,  #   Usage Maximum (0x3FF)
    0x75, 0x10,        #   Report Size (16)
    0x95, 0x01,        #   Report Count (1)
    0x81, 0x00,        #   Input (Data, Array)
    0xC0,              # End Collection

    0x05, 0x01,        # Usage Page (Generic Desktop)
    0x09, 0x02,        # Usage (Mouse)
    0xA1, 0x01,        # Collection (Application)
    0x85, 0x03,        #   Report ID (3)
    0x09, 0x01,        #   Usage (Pointer)
    0xA1, 0x00,        #   Collection (Physical)
    0x05, 0x09,        #     Usage Page (Button)
    0x19, 0x01,        #     Usage Minimum (1)
    0x29, 0x05,        #     Usage Maximum (5)
    0x15, 0x00,        #     Logical Minimum (0)
    0x25, 0x01,        #     Logical Maximum (1)
    0x95, 0x05,        #     Report Count (5)
    0x75, 0x01,        #     Report Size (1)
    0x81, 0x02,        #     Input (Data, Variable, Absolute)  ; buttons
    0x95, 0x01,        #     Report Count (1)
    0x75, 0x03,        #     Report Size (3)
    0x81, 0x01,        #     Input (Constant)                  ; padding
    0x05, 0x01,        #     Usage Page (Generic Desktop)
    0x09, 0x30,        #     Usage (X)
    0x09, 0x31,        #     Usage (Y)
    0x16, 0x01, 0x80,  #     Logical Minimum (-32767)
    0x26, 0xFF, 0x7F,  #     Logical Maximum (32767)
    0x75, 0x10,        #     Report Size (16)
    0x95, 0x02,        #     Report Count (2)
    0x81, 0x06,        #     Input (Data, Variable, Relative)  ; X, Y
    0x09, 0x38,        #     Usage (Wheel)
    0x15, 0x81,        #     Logical Minimum (-127)
    0x25, 0x7F,        #     Logical Maximum (127)
    0x75, 0x08,        #     Report Size (8)
    0x95, 0x01,        #     Report Count (1)
    0x81, 0x06,        #     Input (Data, Variable, Relative)  ; wheel
    0x05, 0x0C,        #     Usage Page (Consumer)
    0x0A, 0x38, 0x02,  #     Usage (AC Pan)
    0x95, 0x01,        #     Report Count (1)
    0x81, 0x06,        #     Input (Data, Variable, Relative)  ; horizontal wheel
    0xC0,              #   End Collection
    0xC0,              # End Collection
])

PSM_CONTROL = 0x11
PSM_INTERRUPT = 0x13

HID_UUID = "00001124-0000-1000-8000-00805f9b34fb"
# Private UUID used only so bluetoothd will listen on the interrupt PSM for us.
INTERRUPT_UUID = "5a2e6c1e-7b0d-4f43-9a51-2c8b1f4e9d13"


def sdp_record_xml(name="Pi Bluetooth Keyboard"):
    desc = REPORT_DESCRIPTOR.hex()
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<record>
  <attribute id="0x0001">
    <sequence><uuid value="0x1124" /></sequence>
  </attribute>
  <attribute id="0x0004">
    <sequence>
      <sequence><uuid value="0x0100" /><uint16 value="0x{PSM_CONTROL:04x}" /></sequence>
      <sequence><uuid value="0x0011" /></sequence>
    </sequence>
  </attribute>
  <attribute id="0x0005">
    <sequence><uuid value="0x1002" /></sequence>
  </attribute>
  <attribute id="0x0006">
    <sequence>
      <uint16 value="0x656e" /><uint16 value="0x006a" /><uint16 value="0x0100" />
    </sequence>
  </attribute>
  <attribute id="0x0009">
    <sequence>
      <sequence><uuid value="0x1124" /><uint16 value="0x0101" /></sequence>
    </sequence>
  </attribute>
  <attribute id="0x000d">
    <sequence>
      <sequence>
        <sequence><uuid value="0x0100" /><uint16 value="0x{PSM_INTERRUPT:04x}" /></sequence>
        <sequence><uuid value="0x0011" /></sequence>
      </sequence>
    </sequence>
  </attribute>
  <attribute id="0x0100"><text value="{name}" /></attribute>
  <attribute id="0x0101"><text value="Keyboard" /></attribute>
  <attribute id="0x0102"><text value="Raspberry Pi" /></attribute>
  <attribute id="0x0201"><uint16 value="0x0111" /></attribute>
  <attribute id="0x0202"><uint8 value="0xc0" /></attribute>
  <attribute id="0x0203"><uint8 value="0x00" /></attribute>
  <attribute id="0x0204"><boolean value="true" /></attribute>
  <attribute id="0x0205"><boolean value="true" /></attribute>
  <attribute id="0x0206">
    <sequence>
      <sequence>
        <uint8 value="0x22" />
        <text encoding="hex" value="{desc}" />
      </sequence>
    </sequence>
  </attribute>
  <attribute id="0x0207">
    <sequence>
      <sequence><uint16 value="0x0409" /><uint16 value="0x0100" /></sequence>
    </sequence>
  </attribute>
  <attribute id="0x0209"><boolean value="true" /></attribute>
  <attribute id="0x020a"><boolean value="true" /></attribute>
  <attribute id="0x020b"><uint16 value="0x0100" /></attribute>
  <attribute id="0x020c"><uint16 value="0x0c80" /></attribute>
  <attribute id="0x020d"><boolean value="false" /></attribute>
  <attribute id="0x020e"><boolean value="true" /></attribute>
</record>
"""


# ---------------------------------------------------------------------------
# evdev keycode -> HID usage maps
# ---------------------------------------------------------------------------
MODIFIER_BITS = {
    e.KEY_LEFTCTRL: 0x01, e.KEY_LEFTSHIFT: 0x02, e.KEY_LEFTALT: 0x04,
    e.KEY_LEFTMETA: 0x08, e.KEY_RIGHTCTRL: 0x10, e.KEY_RIGHTSHIFT: 0x20,
    e.KEY_RIGHTALT: 0x40, e.KEY_RIGHTMETA: 0x80,
}

KEYBOARD_USAGE = {}
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    KEYBOARD_USAGE[getattr(e, "KEY_" + _c)] = 0x04 + _i
for _i, _c in enumerate("1234567890"):
    KEYBOARD_USAGE[getattr(e, "KEY_" + _c)] = 0x1E + _i
for _i in range(12):
    KEYBOARD_USAGE[getattr(e, f"KEY_F{_i + 1}")] = 0x3A + _i
for _i in range(12):
    KEYBOARD_USAGE[getattr(e, f"KEY_F{_i + 13}")] = 0x68 + _i
for _i, _c in enumerate("123456789"):
    KEYBOARD_USAGE[getattr(e, "KEY_KP" + _c)] = 0x59 + _i
KEYBOARD_USAGE.update({
    e.KEY_ENTER: 0x28, e.KEY_ESC: 0x29, e.KEY_BACKSPACE: 0x2A, e.KEY_TAB: 0x2B,
    e.KEY_SPACE: 0x2C, e.KEY_MINUS: 0x2D, e.KEY_EQUAL: 0x2E,
    e.KEY_LEFTBRACE: 0x2F, e.KEY_RIGHTBRACE: 0x30, e.KEY_BACKSLASH: 0x31,
    e.KEY_SEMICOLON: 0x33, e.KEY_APOSTROPHE: 0x34, e.KEY_GRAVE: 0x35,
    e.KEY_COMMA: 0x36, e.KEY_DOT: 0x37, e.KEY_SLASH: 0x38, e.KEY_CAPSLOCK: 0x39,
    e.KEY_SYSRQ: 0x46, e.KEY_SCROLLLOCK: 0x47, e.KEY_PAUSE: 0x48,
    e.KEY_INSERT: 0x49, e.KEY_HOME: 0x4A, e.KEY_PAGEUP: 0x4B,
    e.KEY_DELETE: 0x4C, e.KEY_END: 0x4D, e.KEY_PAGEDOWN: 0x4E,
    e.KEY_RIGHT: 0x4F, e.KEY_LEFT: 0x50, e.KEY_DOWN: 0x51, e.KEY_UP: 0x52,
    e.KEY_NUMLOCK: 0x53, e.KEY_KPSLASH: 0x54, e.KEY_KPASTERISK: 0x55,
    e.KEY_KPMINUS: 0x56, e.KEY_KPPLUS: 0x57, e.KEY_KPENTER: 0x58,
    e.KEY_KP0: 0x62, e.KEY_KPDOT: 0x63, e.KEY_102ND: 0x64,
    e.KEY_COMPOSE: 0x65, e.KEY_KPEQUAL: 0x67, e.KEY_OPEN: 0x74,
    e.KEY_HELP: 0x75, e.KEY_MENU: 0x76, e.KEY_FRONT: 0x77, e.KEY_STOP: 0x78,
    e.KEY_AGAIN: 0x79, e.KEY_UNDO: 0x7A, e.KEY_CUT: 0x7B, e.KEY_COPY: 0x7C,
    e.KEY_PASTE: 0x7D, e.KEY_FIND: 0x7E, e.KEY_KPCOMMA: 0x85, e.KEY_RO: 0x87,
    e.KEY_KATAKANAHIRAGANA: 0x88, e.KEY_YEN: 0x89, e.KEY_HENKAN: 0x8A,
    e.KEY_MUHENKAN: 0x8B, e.KEY_KPJPCOMMA: 0x8C, e.KEY_HANGEUL: 0x90,
    e.KEY_HANJA: 0x91, e.KEY_KATAKANA: 0x92, e.KEY_HIRAGANA: 0x93,
    e.KEY_ZENKAKUHANKAKU: 0x94,
})

CONSUMER_USAGE = {
    e.KEY_MUTE: 0xE2, e.KEY_VOLUMEUP: 0xE9, e.KEY_VOLUMEDOWN: 0xEA,
    e.KEY_PLAYPAUSE: 0xCD, e.KEY_PLAYCD: 0xB0, e.KEY_PAUSECD: 0xB1,
    e.KEY_NEXTSONG: 0xB5, e.KEY_PREVIOUSSONG: 0xB6, e.KEY_STOPCD: 0xB7,
    e.KEY_EJECTCD: 0xB8, e.KEY_FASTFORWARD: 0xB3, e.KEY_REWIND: 0xB4,
    e.KEY_BRIGHTNESSUP: 0x6F, e.KEY_BRIGHTNESSDOWN: 0x70,
    e.KEY_CONFIG: 0x183, e.KEY_MAIL: 0x18A, e.KEY_CALC: 0x192,
    e.KEY_FILE: 0x194, e.KEY_WWW: 0x196, e.KEY_SCREENLOCK: 0x19E,
    e.KEY_SEARCH: 0x221, e.KEY_HOMEPAGE: 0x223, e.KEY_BACK: 0x224,
    e.KEY_FORWARD: 0x225, e.KEY_REFRESH: 0x227, e.KEY_BOOKMARKS: 0x22A,
}


MOUSE_BUTTON_BITS = {
    e.BTN_LEFT: 0x01, e.BTN_RIGHT: 0x02, e.BTN_MIDDLE: 0x04,
    e.BTN_SIDE: 0x08, e.BTN_EXTRA: 0x10,
}


def mouse_report(buttons, dx=0, dy=0, wheel=0, pan=0):
    """Payload for REPORT_ID_MOUSE (without report ID). Values must already
    be within range: dx/dy +-32767, wheel/pan +-127."""
    return (bytes([buttons]) + dx.to_bytes(2, "little", signed=True)
            + dy.to_bytes(2, "little", signed=True)
            + wheel.to_bytes(1, "little", signed=True)
            + pan.to_bytes(1, "little", signed=True))


class KeyboardState:
    """Tracks pressed keys and produces HID report payloads (without report ID)."""

    def __init__(self):
        self.modifiers = 0
        self.keys = []          # HID usages in press order, max 6 reported
        self.consumer = 0

    def reset(self):
        self.__init__()

    def keyboard_report(self):
        keys = self.keys[:6] if len(self.keys) <= 6 else [0x01] * 6  # rollover error
        return bytes([self.modifiers, 0] + keys + [0] * (6 - len(keys)))

    def consumer_report(self):
        return self.consumer.to_bytes(2, "little")

    def handle(self, code, pressed):
        """Apply an evdev key event. Returns 'keyboard', 'consumer' or None
        depending on which report changed."""
        if code in MODIFIER_BITS:
            bit = MODIFIER_BITS[code]
            new = (self.modifiers | bit) if pressed else (self.modifiers & ~bit)
            if new == self.modifiers:
                return None
            self.modifiers = new
            return "keyboard"
        if code in KEYBOARD_USAGE:
            usage = KEYBOARD_USAGE[code]
            if pressed and usage not in self.keys:
                self.keys.append(usage)
            elif not pressed and usage in self.keys:
                self.keys.remove(usage)
            else:
                return None
            return "keyboard"
        if code in CONSUMER_USAGE:
            usage = CONSUMER_USAGE[code]
            if pressed:
                self.consumer = usage
            elif self.consumer == usage:
                self.consumer = 0
            else:
                return None
            return "consumer"
        return None
