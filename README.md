# Pi Bluetooth Keyboard

Turns the Raspberry Pi 500+ into a Bluetooth keyboard for another computer.
While the **Bluetooth Keyboard** window has focus, every key you type goes to
the remote computer. The other computer sees an ordinary Bluetooth keyboard,
so it needs no special software.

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
3. **Stop typing remotely:** do either of these:
   * Click another window.
   * Press and release **Ctrl+Alt** together, with no other key. The panel
     turns yellow. Click it, or re-focus the window, to resume.

The app reconnects to the last computer when it starts. Use **Connect** in the
list to reconnect by hand. Mint can also connect to the Pi by itself while the
app is running.

## How it works

| File | Role |
|---|---|
| `btkbd/hid.py` | HID report descriptor (keyboard and consumer keys), SDP record, evdev→HID key maps |
| `btkbd/bt.py` | BlueZ D-Bus: `Profile1` (bluetoothd listens on PSM 17/19 and passes the sockets over), pairing `Agent1`, HIDP session protocol, outgoing reconnect |
| `btkbd/capture.py` | Exclusive `evdev` grab of the local keyboards while capturing |
| `btkbd/app.py` | GTK3 window and controller |

The app runs as your normal user. That requires membership in the `input`
group, which you already have.

Capture starts only after all keys are released, so the Pi's desktop never
sees a key go down without seeing it come up. If the app crashes, the kernel
releases the keyboard grab automatically.
