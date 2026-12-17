"""Switch an LG webOS TV's input over the network, using bscpylgtv.

bscpylgtv is asyncio-based; the GTK app is not. TvControl runs its own
asyncio loop on a background thread, keeps one connection to the TV open
(so a switch is a single quick request), and reports state changes back on
the GLib main loop. bscpylgtv is optional: without it, AVAILABLE is False.

Waking: a TV in standby is not on the network, so it is woken over HDMI-CEC
instead (cec-ctl, from v4l-utils), through whichever of the Pi's HDMI ports
is connected to it. CEC works whichever input the TV last showed.
"""

import asyncio
import glob
import logging
import os
import re
import shutil
import subprocess
import threading
import time

from gi.repository import GLib

try:
    from bscpylgtv import WebOsClient
    AVAILABLE = True
except ImportError:
    WebOsClient = None
    AVAILABLE = False

log = logging.getLogger("btkbd.tv")

KEY_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "btkbd", "lgtv.sqlite")

REQUEST_TIMEOUT = 6      # seconds for one request on an open connection
CONNECT_TIMEOUT = 10     # connecting to a TV that is already paired
PAIR_TIMEOUT = 60        # waiting for someone to accept the prompt on the TV
WAKE_TIMEOUT = 60        # waiting for a woken TV to come back on the network
NUDGE_INTERVAL = 3       # seconds between "is the TV awake?" checks on activity
CEC_TIMEOUT = 5
DISCONNECT_TIMEOUT = 3


async def bounded(coro, timeout):
    """Await coro for at most timeout seconds, then give up on it *without*
    waiting for it to finish cancelling. asyncio.wait_for() waits for that,
    and bscpylgtv's internal tasks can swallow cancellation and never end,
    which would wedge the caller forever."""
    task = asyncio.ensure_future(coro)
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        task.cancel()
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        raise asyncio.TimeoutError()
    return task.result()


def find_cec_device():
    """The /dev/cec* of the HDMI port with a display connected (a real
    physical address, not f.f.f.f), or None."""
    if not shutil.which("cec-ctl"):
        return None
    for dev in sorted(glob.glob("/dev/cec*")):
        try:
            out = subprocess.run(["cec-ctl", "-d", dev], capture_output=True,
                                 text=True, timeout=CEC_TIMEOUT).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        m = re.search(r"Physical Address\s*:\s*(\S+)", out)
        if m and m.group(1) != "f.f.f.f":
            return dev
    return None


class TvControl:
    """status is one of: "off" (no TV configured), "connecting", "pairing",
    "waking", "connected", "error". on_change() is called on the GLib main loop
    whenever status, message or inputs change."""

    def __init__(self, on_change):
        self.on_change = on_change
        self.host = None
        self.status = "off"
        self.message = ""
        self.inputs = []          # [{"id": "HDMI_1", "label": "PC", "connected": True}, ...]
        self._client = None
        self._wanted = None       # input id still to be sent
        self._worker = None
        self._lock = None         # asyncio.Lock, made on the loop
        self._waking = None       # task waking the TV over CEC
        self._cec_dev = None
        self._cec_ready = False   # the Pi has a CEC logical address
        self._last_nudge = 0.0
        if AVAILABLE:
            self._loop = asyncio.new_event_loop()
            threading.Thread(target=self._loop.run_forever, name="tv", daemon=True).start()
            self._call(self._init_lock())

    # ------------------------------------------------- called from GTK thread
    def configure(self, host):
        """Set (or clear, with None/"") the TV address and connect to it."""
        if AVAILABLE:
            self._call(self._configure(host or None))

    def switch(self, input_id):
        """Switch the TV to input_id (e.g. "HDMI_2"). Only the latest request
        counts: switching quickly A→B→C may never show B."""
        if AVAILABLE and input_id:
            self._loop.call_soon_threadsafe(self._want, input_id)

    def nudge(self, input_id):
        """Someone is using the keyboard or mouse: if the TV is in standby,
        wake it and show input_id (or, if None, whatever it shows on waking).
        Cheap to call on every event; it checks at most every few seconds."""
        if not (AVAILABLE and self.host):
            return
        now = time.monotonic()
        if now - self._last_nudge < NUDGE_INTERVAL:
            return
        self._last_nudge = now
        self._loop.call_soon_threadsafe(self._nudge, input_id)

    def refresh(self):
        """Reconnect (if needed) and re-read the input list."""
        if AVAILABLE:
            self._call(self._refresh())

    def _call(self, coro):
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    # -------------------------------------------------- on the asyncio thread
    async def _init_lock(self):
        self._lock = asyncio.Lock()

    def _set(self, status, message=""):
        if (status, message) != (self.status, self.message):
            log.info("TV %s%s", status, f": {message}" if message else "")
        self.status, self.message = status, message
        GLib.idle_add(self._notify)

    def _notify(self):
        self.on_change()
        return False

    async def _configure(self, host):
        async with self._lock:
            if host == self.host and self._client:
                return
            await self._drop()
            self.host = host
            self.inputs = []
        if host:
            await self._refresh()
        else:
            self._set("off")

    async def _drop(self):
        """Forget the current connection. Closing it is best effort: if
        bscpylgtv is stuck, the old client is simply abandoned."""
        client, self._client = self._client, None
        if client:
            await self._close(client)

    @staticmethod
    async def _close(client):
        try:
            await bounded(client.disconnect(), DISCONNECT_TIMEOUT)
        except asyncio.TimeoutError:
            log.info("TV connection did not close cleanly; abandoned it")
        except Exception as ex:  # noqa: BLE001 - best effort
            log.debug("TV disconnect: %r", ex)

    async def _ensure(self):
        """Return a connected client, connecting (and pairing) if needed."""
        if self._client and self._client.is_connected():
            return self._client
        await self._drop()
        if not self.host:
            raise RuntimeError("no TV address set")
        client = await WebOsClient.create(
            self.host, key_file_path=KEY_PATH,
            # current_app keeps the connection pinged, so a dead one is noticed.
            # Not "power": on a power-off notification bscpylgtv disconnects
            # from inside its own callback and deadlocks (bscpylgtv 0.5.5).
            # Standby is detected over CEC instead.
            states=["current_app"],
            timeout_connect=2, connect_retry_attempts=2)
        pairing = not client.is_registered()
        self._set("pairing" if pairing else "connecting",
                  "Connecting… if the TV asks whether to allow this device, accept "
                  "with the TV's remote."
                  if pairing else "")
        try:
            await bounded(client.connect(), PAIR_TIMEOUT if pairing else CONNECT_TIMEOUT)
        except BaseException:
            await self._close(client)
            raise
        self._client = client
        return client

    async def _refresh(self):
        async with self._lock:
            try:
                client = await self._ensure()
                devices = await bounded(client.get_inputs(), REQUEST_TIMEOUT)
                self.inputs = [{"id": d["id"], "label": d.get("label", d["id"]),
                                "source": d.get("spdVendorName", ""),
                                "connected": bool(d.get("connected"))} for d in devices]
                self._set("connected")
            except Exception as ex:  # noqa: BLE001
                await self._drop()
                self._set("error", self._explain(ex))

    def _want(self, input_id):
        self._wanted = input_id
        if not (self._worker and not self._worker.done()):
            self._worker = self._loop.create_task(self._work())

    def _nudge(self, input_id):
        # The network connection can't be trusted to tell: a TV in standby
        # may keep it open. CEC asks the TV itself (~40 ms, rate-limited).
        if self._waking:
            return
        self._waking = self._loop.create_task(self._wake(input_id))

    async def _cec(self, *args):
        proc = await asyncio.create_subprocess_exec(
            "cec-ctl", "-d", self._cec_dev, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), CEC_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            raise
        return out.decode(errors="replace")

    async def _cec_power(self):
        """The TV's power state over CEC ("on", "standby", "to-on",
        "to-standby"), or None if CEC is unavailable or the TV doesn't answer."""
        if self._cec_dev is None:
            self._cec_dev = await asyncio.to_thread(find_cec_device)
            if self._cec_dev is None:
                log.info("no CEC-connected display found; cannot wake the TV")
                return None
            log.info("CEC: using %s", self._cec_dev)
        for _attempt in (1, 2):
            if not self._cec_ready:
                await self._cec("--playback", "--osd-name", "Pi")
                self._cec_ready = True
            out = await self._cec("--to", "0", "--give-device-power-status")
            m = re.search(r"pwr-state:\s*(\S+)", out)
            if m:
                return m.group(1)
            self._cec_ready = False  # e.g. HDMI replugged: claim an address again
        log.info("CEC: TV did not report its power state")
        return None

    async def _wake(self, input_id):
        try:
            state = await self._cec_power()
            log.debug("CEC: TV power state %s", state)
            if state in (None, "on", "to-on"):
                return
            log.info("CEC: TV is %s; waking it", state)
            self._set("waking", "Waking the TV…")
            await self._cec("--to", "0", "--image-view-on")
            deadline = time.monotonic() + WAKE_TIMEOUT
            # A connection from before standby is suspect: start afresh.
            async with self._lock:
                await self._drop()
            while True:
                try:
                    async with self._lock:
                        await self._ensure()
                    break
                except Exception as ex:  # noqa: BLE001
                    if time.monotonic() > deadline:
                        self._set("error", "The TV was woken but did not come back "
                                  f"on the network: {self._explain(ex)}")
                        return
                    self._set("waking", "Waking the TV…")
                    await asyncio.sleep(1)
            log.info("TV awake")
            self._set("connected")
            # It wakes on its last input, which may not be the computer in use.
            target = self._wanted or input_id
            if target:
                self._want(target)
        except Exception as ex:  # noqa: BLE001
            log.warning("waking the TV failed: %r", ex)
        finally:
            self._waking = None
            if self._wanted:
                self._want(self._wanted)  # a switch requested while waking

    async def _work(self):
        while self._wanted:
            if self._waking:
                return  # _wake() restarts the worker when done
            input_id = self._wanted
            async with self._lock:
                err = None
                for attempt in (1, 2, 3):  # a stale connection gets retries
                    if attempt > 1:
                        await asyncio.sleep(1)
                    try:
                        client = await self._ensure()
                        await bounded(client.set_input(input_id), REQUEST_TIMEOUT)
                        log.info("TV switched to %s", input_id)
                        if self.status != "connected":
                            self._set("connected")
                        err = None
                        break
                    except Exception as ex:  # noqa: BLE001
                        err = ex
                        log.info("TV switch to %s failed (attempt %d): %r",
                                 input_id, attempt, ex)
                        await self._drop()
                if err:
                    self._set("error", self._explain(err))
            if self._wanted == input_id:
                self._wanted = None

    def _explain(self, ex):
        if isinstance(ex, (asyncio.TimeoutError, TimeoutError)):
            if self.status == "pairing":
                return "The TV's connection prompt was not accepted in time."
            return f"The TV at {self.host} did not respond (is it on?)."
        if isinstance(ex, OSError):
            return f"Cannot reach the TV at {self.host} (is it on?): {ex.strerror or ex}"
        return f"TV error: {ex}"
