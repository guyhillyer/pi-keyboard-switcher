"""Switch an LG webOS TV's input over the network, using bscpylgtv.

bscpylgtv is asyncio-based; the GTK app is not. TvControl runs its own
asyncio loop on a background thread, keeps one connection to the TV open
(so a switch is a single quick request), and reports state changes back on
the GLib main loop. bscpylgtv is optional: without it, AVAILABLE is False.
"""

import asyncio
import logging
import os
import threading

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


class TvControl:
    """status is one of: "off" (no TV configured), "connecting", "pairing",
    "connected", "error". on_change() is called on the GLib main loop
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
        client, self._client = self._client, None
        if client:
            try:
                await asyncio.wait_for(client.disconnect(), 3)
            except Exception as ex:  # noqa: BLE001 - best effort
                log.debug("TV disconnect: %s", ex)

    async def _ensure(self):
        """Return a connected client, connecting (and pairing) if needed."""
        if self._client and self._client.is_connected():
            return self._client
        await self._drop()
        if not self.host:
            raise RuntimeError("no TV address set")
        client = await WebOsClient.create(
            self.host, key_file_path=KEY_PATH,
            # power/current_app keep the connection pinged while the TV is on
            states=["power", "current_app"],
            timeout_connect=2, connect_retry_attempts=2)
        pairing = not client.is_registered()
        self._set("pairing" if pairing else "connecting",
                  "Connecting… if the TV asks whether to allow this device, accept "
                  "with the TV's remote."
                  if pairing else "")
        try:
            await asyncio.wait_for(client.connect(),
                                   PAIR_TIMEOUT if pairing else CONNECT_TIMEOUT)
        except BaseException:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            raise
        self._client = client
        return client

    async def _refresh(self):
        async with self._lock:
            try:
                client = await self._ensure()
                devices = await asyncio.wait_for(client.get_inputs(), REQUEST_TIMEOUT)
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

    async def _work(self):
        while self._wanted:
            input_id = self._wanted
            async with self._lock:
                err = None
                for attempt in (1, 2):  # a stale connection gets one retry
                    try:
                        client = await self._ensure()
                        await asyncio.wait_for(client.set_input(input_id), REQUEST_TIMEOUT)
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
