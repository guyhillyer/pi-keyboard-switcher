# Pi Bluetooth Keyboard

Turns the Raspberry Pi 500+ into a Bluetooth keyboard and mouse for another
computer. While the **Bluetooth Keyboard** window has focus, every key you
type, and optionally the trackball or mouse, goes to the remote computer. The
other computer sees an ordinary Bluetooth keyboard with a built-in pointing
device, so it needs no special software.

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
* **Sets `Class = 0x000540` in `/etc/bluetooth/main.conf`**, so other computers
  see the Pi as a keyboard. A backup is saved as `main.conf.btkbd-backup`.
* **Adds a "Bluetooth Keyboard" entry** to the desktop menu.

To undo all of it, run `sudo ./setup.sh --uninstall`.

## Usage

Start the app with `./bt-keyboard`, or from the menu. Add `-v` for debug
logging.

1. **Pair:** click **Pair new computer…**. The Pi stays discoverable for 3
   minutes under its Bluetooth name. On the Mint computer, open Bluetooth
   settings and pair with it. Confirm the matching 6-digit code on both
   screens.
2. **Type:** once connected, click the app window. The panel turns green and
   all keys go to the remote computer, including media keys and the Caps Lock
   LED state.
3. **Mouse:** with **Also send the mouse / trackball** ticked (the default),
   the trackball moves the remote pointer too: buttons, scroll ring and all.
   Untick it to keep the trackball on the Pi.
4. **Stop:** press and release **Ctrl+Alt** together, with no other key. The
   panel turns yellow and the keyboard and trackball work on the Pi again.
   Click the panel, or re-focus the window, to resume. If the mouse isn't
   being sent, clicking another window also stops capture.

**Upgrading from the keyboard-only version:** the remote computer stores the
device description when it pairs, so it won't know about the mouse until it
pairs again. Remove the Pi in the Mint computer's Bluetooth settings, click
**Forget** next to that computer in this app, then pair again.

The app reconnects to the last computer when it starts. Use **Connect** in the
list to reconnect by hand. Mint can also connect to the Pi by itself while the
app is running.

## How it works

| File | Role |
|---|---|
| `btkbd/hid.py` | HID report descriptor (keyboard, consumer keys, mouse), SDP record, evdev→HID key maps |
| `btkbd/bt.py` | BlueZ D-Bus: `Profile1` (bluetoothd listens on PSM 17/19 and passes the sockets over), pairing `Agent1`, HIDP session protocol, outgoing reconnect |
| `btkbd/capture.py` | Exclusive `evdev` grab of the local keyboards (and mice) while capturing |
| `btkbd/app.py` | GTK3 window and controller |

The app runs as your normal user. That requires membership in the `input`
group, which you already have.

Capture starts only after all keys and buttons are released, so the Pi's
desktop never sees a key go down without seeing it come up. If the app
crashes, the kernel releases the grab automatically.

Trackball motion is merged into at most one Bluetooth report every 8 ms
(125 per second). The trackball itself reports up to 1000 times a second,
which would flood the link.
