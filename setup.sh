#!/bin/bash
# One-time system setup for the Pi Bluetooth Keyboard.
#
#   sudo ./setup.sh             install
#   sudo ./setup.sh --uninstall revert everything
#
# What it changes:
#  1. bluetoothd is started with its classic 'input' plugin disabled (-P input),
#     so this app can serve the HID PSMs 17/19. (The Pi can then no longer use
#     *classic* Bluetooth keyboards/mice itself; BLE ones still work.)
#  2. /etc/bluetooth/main.conf gets "Class = 0x0005C0" so other computers see
#     the Pi as a keyboard with a pointing device. Safe to re-run: an older
#     class line written by this script is updated in place.
#  3. A "Bluetooth Keyboard" entry is added to the desktop menu.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Please run with sudo: sudo $0 $*" >&2
    exit 1
fi

HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
DROPIN_DIR=/etc/systemd/system/bluetooth.service.d
DROPIN="$DROPIN_DIR/btkbd.conf"
MAINCONF=/etc/bluetooth/main.conf
MARK="# added by btkbd setup.sh"
CLASS=0x0005C0   # peripheral: keyboard + pointing device
TARGET_USER="${SUDO_USER:-}"
if [ -n "$TARGET_USER" ]; then
    USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
    DESKTOP="$USER_HOME/.local/share/applications/bt-keyboard.desktop"
fi
BLUETOOTHD="$(systemctl show -p ExecStart --value bluetooth.service \
              | sed -n 's/.*path=\([^ ;]*\).*/\1/p')"
BLUETOOTHD="${BLUETOOTHD:-/usr/libexec/bluetooth/bluetoothd}"

if [ "${1:-}" = "--uninstall" ]; then
    rm -f "$DROPIN"
    rmdir "$DROPIN_DIR" 2>/dev/null || true
    sed -i "/$MARK/{N;d}" "$MAINCONF"
    [ -n "${DESKTOP:-}" ] && rm -f "$DESKTOP"
    systemctl daemon-reload
    systemctl restart bluetooth
    echo "Reverted. bluetoothd restarted with its default configuration."
    exit 0
fi

mkdir -p "$DROPIN_DIR"
cat > "$DROPIN" <<EOF
# Installed by $HERE/setup.sh: free the HID PSMs for the Bluetooth keyboard app.
[Service]
ExecStart=
ExecStart=$BLUETOOTHD -P input
EOF

if grep -q "$MARK" "$MAINCONF"; then
    sed -i "/$MARK/{n;s/^Class = .*/Class = $CLASS/}" "$MAINCONF"
else
    cp -n "$MAINCONF" "$MAINCONF.btkbd-backup" || true
    sed -i "/^\[General\]/a $MARK\nClass = $CLASS" "$MAINCONF"
fi

if [ -n "${DESKTOP:-}" ]; then
    install -d -o "$TARGET_USER" -g "$(id -gn "$TARGET_USER")" "$(dirname "$DESKTOP")"
    cat > "$DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Name=Bluetooth Keyboard
Comment=Use this Pi's keyboard as a Bluetooth keyboard for another computer
Exec=$HERE/bt-keyboard
Icon=input-keyboard
Terminal=false
Categories=Utility;
EOF
    chown "$TARGET_USER:" "$DESKTOP"
fi

systemctl daemon-reload
systemctl restart bluetooth
sleep 1
echo "bluetoothd now running as: $(tr '\0' ' ' < /proc/$(pidof bluetoothd)/cmdline)"
echo "Done. Start 'Bluetooth Keyboard' from the menu (Accessories) or run $HERE/bt-keyboard"
