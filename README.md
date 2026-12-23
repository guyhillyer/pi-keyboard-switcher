# pi-keyboard-switcher

Use a Raspberry Pi's keyboard with several computers. The Pi becomes a
Bluetooth keyboard that can switch between the Pi itself and several paired
computers or tablets, all connected at the same time. The trackball or mouse
comes along for the ride. Think of a KVM switch without the video, unless
the screen is an LG webOS TV: then the app switches the TV's input as well.
Each remote computer sees an ordinary Bluetooth keyboard with a built-in
pointing device, so it needs no special software.

## Requirements

A Raspberry Pi with Bluetooth running Raspberry Pi OS (tested on a Pi 500+
with Debian 13 "trixie", BlueZ 5.82 and an X11 desktop). Most of the
libraries come preinstalled on Raspberry Pi OS; this installs any that are
missing:

```sh
sudo apt install python3-dbus python3-evdev python3-gi gir1.2-gtk-3.0 gir1.2-keybinder-3.0
```

Switching an LG TV's input is optional and needs
[bscpylgtv](https://github.com/chros73/bscpylgtv), which isn't packaged for
apt. Install it into a virtualenv in this directory. The `--system-site-packages`
flag keeps the system's GTK, D-Bus and evdev bindings visible:

```sh
python3 -m venv --system-site-packages .venv
.venv/bin/pip install bscpylgtv
```

`./bt-keyboard` uses `.venv` automatically when it exists.

## One-time setup

```sh
sudo ./setup.sh
```

This makes three changes:

* **Starts `bluetoothd` with `-P input`.** It adds a systemd drop-in at
  `/etc/systemd/system/bluetooth.service.d/btkbd.conf`. By default the Pi's
  "input" plugin holds the Bluetooth HID channels (L2CAP PSM 17 and 19) for
  connecting to keyboards. A keyboard must own those channels itself. The cost
  is that the Pi can no longer use *classic* Bluetooth keyboards and mice.
  BLE ones, audio and everything else still work.
* **Sets `Class = 0x0005C0` in `/etc/bluetooth/main.conf`**, so other computers
  see the Pi as a keyboard with a pointing device. A backup is saved as
  `main.conf.btkbd-backup`. Re-running the script updates the line written
  by an earlier version (`0x000540`); no re-pairing is needed.
* **Adds a "Bluetooth Keyboard" entry** to the desktop menu.

To undo all of it, run `sudo ./setup.sh --uninstall`.

## Usage

Start the app with `./bt-keyboard`, or from the menu. Add `-v` for debug
logging, or `--minimized` to start with the window minimized. The app must be
running for switching to work, but its window doesn't need focus.

### Pairing

Click **Pair new computer…**. The Pi stays discoverable for 3 minutes under
its Bluetooth name.

* **Mint and other Linux:** open Bluetooth settings and pair with the Pi.
  Confirm the matching 6-digit code on both screens.
* **iPad:** Settings → Bluetooth, tap the Pi. Confirm the code, or type the
  code the iPad shows into the dialog on the Pi.

If the computer doesn't connect by itself after pairing, click Connect for the
Pi in its Bluetooth settings.

**Linux computers must trust the Pi**, or they refuse connections started by
the Pi (their log says "Authentication attempt without agent ... Access
denied"). Switching to a computer that isn't connected, and reconnecting
after the app restarts, both rely on the Pi connecting. Run this once on the
computer, using the Pi's address (shown in the app's message, or by
`bluetoothctl show` on the Pi):

```sh
bluetoothctl trust <Pi address>
```

### Switching

Each computer gets a **slot** (1–9), shown in the list and in the window. The
first computer to connect gets slot 1, the next slot 2, and so on; change it
with the slot selector in the list.

| Keys | Does |
|---|---|
| **Ctrl+Alt+1** … **Ctrl+Alt+9** | Send the keyboard (and mouse) to that slot's computer |
| **Ctrl+Alt+0**, or tap **Ctrl+Alt** alone | Back to the Pi |

The digit is never sent to any computer, and on the Pi's own (X11) desktop
the app claims Ctrl+Alt+0–9 so they don't reach the focused window either.
That needs `gir1.2-keybinder-3.0` (see Requirements); without it, they
also reach the Pi's focused window, where bash shows `(arg: 0)`. Shortcuts
that merely *contain* Ctrl+Alt, such as Ctrl+Alt+T, still reach the computer
in use. A label in
the middle of the Pi's screen confirms each switch. The **Use** buttons in the
list do the same.

* **Mouse:** with **Also send the mouse / trackball** ticked (the default),
  the trackball goes with the keyboard. Untick it to keep the trackball on the
  Pi; then you can still click around on the Pi while typing elsewhere.
* **Keys held while switching** are released on the computer you leave. When
  switching away from the Pi, the switch completes once you let go of all
  keys and buttons.
* **Asleep or disconnected:** if the selected computer isn't connected (iPads
  drop idle keyboards to save power), the first key press reconnects, like a
  real Bluetooth keyboard waking up. That key is lost. If the computer can't
  be reached, the app switches back to the Pi and says why.
* **Pairing prompts** switch back to the Pi automatically, so you can answer
  them.

At startup the app connects to every computer that has a slot.

**Upgrading from the keyboard-only version:** the remote computer stores the
device description when it pairs, so it won't know about the mouse until it
pairs again. Remove the Pi in its Bluetooth settings, click **Forget** next
to it in this app, then pair again.

### Switching the TV's input

If the computers share an LG webOS TV as their screen (tested on a 2021
LG 43UP8000, webOS 6), the app can switch the TV to the right input on each
switch.

1. Enter the TV's IP address under **LG TV address** and press Enter. The TV
   must be on.
2. The first time, the TV asks whether to allow the connection. Accept it with
   the TV's remote. The TV's key is stored in `~/.config/btkbd/lgtv.sqlite`,
   so the TV asks only once.
3. Choose a **TV** input for each row in the list, including **This Pi**.
   Each input is listed with its label on the TV and the maker of the
   graphics chip feeding it (Broadcom is the Pi), to help tell them apart.

The input changes along with the keyboard. The TV takes a couple of seconds
to show the new picture. Pressing the hotkey of the computer already in use
switches the TV again, which is handy after using the TV's remote. Rows set
to **TV: no change** leave the TV alone. If the TV is off or unreachable, the
keyboard switches anyway and the window shows the TV error.

**Waking the TV:** with **Wake it on key press** ticked, pressing a key or
moving the trackball while the TV is in standby turns it on. That happens,
for example, after the computer in use blanks its screen and the TV gives up
waiting for a signal. The app then selects the input of the computer in use,
because the TV wakes on whatever input it showed last. The same key press
wakes the computer's own screen. The TV is off the network in standby, so
the wake goes over HDMI-CEC from the Pi. This needs:

* the Pi's HDMI cable to the TV (any TV input);
* `cec-ctl`, part of `v4l-utils` (preinstalled on Raspberry Pi OS);
* membership of the `video` group (the default user has it);
* LG's CEC feature, **SimpLink** (**HDMI-CEC**), turned on in the TV's
  settings.

A TV that is already on is never sent the wake.

The TV has to allow network control. On webOS this is normally on; if the
connection is refused, look for **LG Connect Apps** or **Mobile TV On** in
the TV's network settings.

**The Pi looks idle while you use another computer:** the Pi's desktop
receives no input then, so anything that reacts to idleness (screensaver,
auto-lock, display sleep) will kick in. That doesn't interrupt typing on the
other computer.

## How it works

| File | Role |
|---|---|
| `btkbd/hid.py` | HID report descriptor (keyboard, consumer keys, mouse), SDP record, evdev→HID key maps |
| `btkbd/bt.py` | BlueZ D-Bus: `Profile1` (bluetoothd listens on PSM 17/19 and passes the sockets over), pairing `Agent1`, HIDP session protocol, outgoing reconnect |
| `btkbd/capture.py` | `evdev` access to the local keyboards: watched while the Pi is in use (for hotkeys), grabbed exclusively, with mice, while another computer is |
| `btkbd/app.py` | GTK3 window, one HID session per connected computer, hotkeys and routing |
| `btkbd/tv.py` | Optional LG TV input switching: bscpylgtv on its own asyncio thread, one connection kept open; wake from standby over HDMI-CEC (`cec-ctl`) |

The app runs as your normal user. That requires membership in the `input`
group, so it can read the keyboards. If `groups` doesn't list `input`, add
yourself and then log out and back in:

```sh
sudo usermod -aG input $USER
```

Each device is grabbed only once none of its keys or buttons are held, so the
Pi's desktop never sees a key go down without seeing it come up. If the app
crashes, the kernel releases the grab automatically.

Trackball motion is merged into at most one Bluetooth report every 8 ms
(125 per second). The trackball itself reports up to 1000 times a second,
which would flood the link.

## Related projects

Two other projects make a Raspberry Pi into a Bluetooth keyboard and mouse
switch. Both turn the Pi into a dedicated box between a USB keyboard and the
other computers, run as root, and are managed headlessly. This project is
for a Pi you also use as a computer: the Pi is one of the targets, its own
desktop keeps working, and nothing runs as root.

* [nutki/bt-keyboard-switcher](https://github.com/nutki/bt-keyboard-switcher):
  a compact script with multiple hosts, hotkeys and mouse support. Tested on
  Pi OS 10 with iOS, Android, Windows 10 and Ubuntu.
* [BLeeEZ/rpi-kvm](https://github.com/BLeeEZ/rpi-kvm): a service with a web
  interface for hosts and hotkeys, an optional status LCD, and a clipboard
  page.

## License

MIT. See [LICENSE](LICENSE).
