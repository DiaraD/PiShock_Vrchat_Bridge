"""The hub on a USB cable, with the firmware of PiShock or of OpenShock: no internet between the press and the hub.

The hub answers every command it takes, and publish() returns only then. PiShock repeats it ("Received JSON: ..."),
OpenShock says "Command sent". That means the hub has it, one step further than the reply of the server. Nobody can
say whether the shocker itself heard it.

What a hub prints can also hold the names and PASSWORDS of its Wi-Fi. Only the fields named here are read. A line is
never logged, saved or put into an error.
"""
from __future__ import annotations
import asyncio
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from .pishock import PiShockError
from .settings import Settings, Shocker

PISHOCK_CHIPS = {(0x1A86, 0x7523), (0x1A86, 0x55D4)}     # Next and Lite, but many other gadgets have the same
OTHER_CHIPS = {(0x1A86, 0x55D3), (0x10C4, 0xEA60), (0x0403, 0x6001), (0x0403, 0x6015)}   # boards people build hubs from
ESPRESSIF = 0x303A      # boards with USB in the main chip, like the OpenShock Core
OPS = {"zap": "shock", "vibrate": "vibrate", "beep": "beep", "stop": "end"}
OS_TYPES = {"zap": "shock", "vibrate": "vibrate", "beep": "sound", "stop": "stop"}
OS_SHORTEST = 300       # ms
INFO, TAKEN, SYSTEM = "TERMINALINFO:", "Received JSON:", "$SYS$|"
BOARD = re.compile(r"^\s*Board:\s+\S")
RADIO = re.compile(r"Transmitter loop starting|Transmitter task going|task going sleepy")
START = re.compile(r"(rst|boot|load):0x|entry 0x")      # the first lines of every start; one is enough, letters get lost


def find_ports(openshock: bool = False) -> list[str]:
    """PiShock's chips first. The others only for somebody who has OpenShock shockers."""
    from serial.tools import list_ports
    there = sorted(list_ports.comports(), key=lambda p: p.device)
    first = [p.device for p in there if (p.vid, p.pid) in PISHOCK_CHIPS]
    return first + [p.device for p in there if openshock and ((p.vid, p.pid) in OTHER_CHIPS or p.vid == ESPRESSIF)]


def open_port(name: str):
    import serial
    port = serial.Serial(baudrate=115200, timeout=0.2, write_timeout=1)
    port.rts = port.dtr = False     # otherwise opening the port restarts the hub
    port.port = name
    port.open()
    return port


class Hub:
    TAKEN_WITHIN = 1.0      # the hub needs about 25 ms
    ANSWER = 1.5            # how long it may take to tell about itself
    ASK_EVERY = 10.0        # notices a hub that hangs, and a shocker that was paused on the website
    LOOK_EVERY = 3.0        # for a hub that was just plugged in
    LEAVE_ALONE = 15.0      # something is there, but it is in use
    SETTLE = 10.0           # online, but it does not say that its radio is on: wait this long first
    EXPLAIN = 75.0          # a hub that is still starting by then has a problem

    def __init__(self, settings: Settings, emit, on_info=None, find=find_ports, open_=open_port):
        self.settings, self.emit, self.on_info, self._find, self._open = settings, emit, on_info, find, open_
        self.firmware = ""                      # pishock or openshock, once it has said so
        self.client_id = 0
        self.shockers: dict[int, bool] = {}     # ID: paused
        self.radio = False                      # sending before its radio is on makes the hub restart
        self.known = False
        self._port, self._text = None, ""
        self._online_since = self._starting_since = None
        self._silent: set[str] = set()          # other gadgets with the same chip, left alone until they are plugged in again
        self._told: set[str] = set()            # the same trouble is told once, not every few seconds
        self._state = None
        self._last_order = -1e9
        self._news, self._wake = asyncio.Event(), asyncio.Event()
        self._gone = False
        self._waiting: tuple[tuple, asyncio.Future] | None = None
        self._one = asyncio.Lock()              # the hub gets one command at a time
        self._pool = ThreadPoolExecutor(1, "usb")

    @property
    def connected(self) -> bool:
        return self._port is not None and self.known and self.radio

    def has(self, s: Shocker) -> bool:
        if not self.connected or s.service != self.firmware:
            return False
        if self.firmware == "openshock":        # it sends to any number it is told and does not know its shockers
            return bool(s.model) and s.rf_id is not None and s.client_id == self.settings.openshock_hub
        return s.shocker_id in self.shockers and s.client_id == self.client_id

    # ---- what it says
    def _heard(self, port, data: bytes) -> None:
        if port is not self._port:
            return
        *lines, self._text = (self._text + data.decode("utf-8", "replace")).replace("\r", "\n").split("\n")
        self._text = self._text[-16384:]
        for line in lines:
            self._line(line)

    def _line(self, line: str) -> None:
        if INFO in line:
            self._read_info(line.split(INFO, 1)[1])
        elif TAKEN in line:
            self._read_taken(line.split(TAKEN, 1)[1])
        elif SYSTEM in line:
            self._read_system(line.split(SYSTEM, 1)[1])
        elif self.firmware == "openshock" and BOARD.search(line):
            self.known = self.radio = True      # its radio does not wait for the Wi-Fi
            self._news.set()
        elif START.search(line):
            self._forget("the hub has restarted")
        elif RADIO.search(line) and not self.radio:
            self.radio = True
            self._wake.set()
        self._show()

    def _read_info(self, text: str) -> None:
        try:
            data = json.loads(text)
            shockers = {int(s["id"]): bool(s.get("paused")) for s in data["shockers"]}
            client = int(data["clientId"])
        except (ValueError, KeyError, TypeError, AttributeError):
            return      # letters got lost, it is asked again
        self.firmware, self.client_id, self.shockers, self.known = "pishock", client, shockers, True
        now = time.monotonic()
        self._starting_since = self._starting_since or now
        if data.get("connected") is True:
            self.radio = True       # it gets there only after its radio is on
        elif data.get("subscriber") is True or (data.get("polled") is True and data.get("internet") is True):
            # some firmware says connected = no all the time, although it is online and works
            self._online_since = self._online_since or now
            self.radio = self.radio or now - self._online_since >= self.SETTLE
        else:
            self._online_since = None
        if not self.radio and now - self._starting_since >= self.EXPLAIN:
            says = ", ".join(f"{k} {'yes' if data.get(k) is True else 'no'}" for k in ("internet", "polled", "subscriber", "connected"))
            version = re.sub(r"[^0-9A-Za-z.\-]", "", str(data.get("version", "")))[:24]
            self._say(f"WARNING: the hub on USB is still not online. It says: {says}, firmware {version}. Check its Wi-Fi")
        self._news.set()
        if self.on_info and self.connected:
            self.on_info(client, shockers)

    def _read_taken(self, text: str) -> None:
        if self._waiting is None or '"operate"' not in text:
            return
        who, reply = self._waiting
        try:
            v = json.loads(text)["value"]
            if (int(v["id"]), str(v["op"]), int(v["duration"]), int(v.get("intensity") or 0)) != who:
                return      # a late answer to an earlier command
        except (ValueError, KeyError, TypeError, AttributeError):
            pass            # a letter got lost on the way back; only one command is out, so it is this one
        if not reply.done():
            reply.set_result(True)

    def _read_system(self, text: str) -> None:
        """OpenShock answers every command with Success, Error or Response."""
        if not self.firmware:
            self.firmware = "openshock"     # it does not know PiShock's question, and by that it is known
            self._news.set()
        if self._waiting is None or self._waiting[1].done():
            return
        if text.startswith("Success|Command sent"):
            self._waiting[1].set_result(True)
        elif text.startswith("Error|") and '|Command "{' not in text:       # not the answer to PiShock's question
            self._waiting[1].set_exception(PiShockError("the hub refused it. Is its emergency stop pressed?"))

    def _forget(self, why: str) -> None:
        """It has to say again who it is and that its radio is on before it gets anything."""
        self.known = self.radio = False
        self._online_since = self._starting_since = None
        if self._waiting and not self._waiting[1].done():
            self._waiting[1].set_exception(PiShockError(why))
        self._wake.set()        # ask it now, not at the next round

    def _show(self) -> None:
        state = "connected" if self.connected else "starting" if self.known else "not found"
        if state == self._state:
            return
        before, self._state = self._state, state
        self.emit("usb", state)
        if state == "connected":
            self._told.clear()
            self._say(self._ready())
        elif state == "starting":
            self._say("The hub on USB is starting. It needs Wi-Fi for that and takes up to a minute")
        elif before == "connected":
            self._told.clear()
            self._say("The hub on USB is gone or restarting")

    def _ready(self) -> str:
        if self.firmware == "pishock":
            return f"PiShock hub on USB ready, {len(self.shockers)} shocker(s)"
        hubs = {s.client_id for s in self.settings.shockers if s.rf_id is not None}
        if not hubs:
            return "OpenShock hub on USB ready. Connect with your token once, so that the bridge learns your shockers"
        if self.settings.openshock_hub not in hubs:
            return ("OpenShock hub on USB found, but you have several hubs and it does not say which one it is. "
                    "The internet is used. See the readme: usb_openshock_hub")
        return "OpenShock hub on USB ready"

    def _say(self, line: str) -> None:
        if line not in self._told:
            self._told.add(line)
            self.emit("log", line)

    # ---- the cable
    async def _write(self, line: str) -> None:
        port = self._port
        if port is None:
            raise PiShockError("the hub is not on USB")
        try:
            await asyncio.get_running_loop().run_in_executor(self._pool, port.write, (line + "\n").encode())
        except Exception:
            self._lost(port)
            raise PiShockError("the USB connection to the hub was lost") from None

    def _listen(self, port, loop) -> None:
        """Runs in its own thread until the port is closed."""
        try:
            while port is self._port:
                data = port.read(port.in_waiting or 1)
                if data:
                    loop.call_soon_threadsafe(self._heard, port, data)
        except Exception:       # unplugged, or closed by us
            try:
                loop.call_soon_threadsafe(self._lost, port)
            except RuntimeError:
                pass

    def _lost(self, port) -> None:
        if port is self._port:
            self._gone = True
            self._news.set()
            self._wake.set()

    async def _ask(self) -> bool:
        """Who are you? The first question is the one for PiShock, which does nothing in an OpenShock hub."""
        self._news.clear()
        await self._write("$version" if self.firmware == "openshock" else '{"cmd":"info"}')
        try:
            await asyncio.wait_for(self._news.wait(), self.ANSWER)
            return True
        except asyncio.TimeoutError:
            return False

    async def _session(self, name: str) -> bool:
        """One open port. False: that was no PiShock hub."""
        loop = asyncio.get_running_loop()
        try:
            port = await loop.run_in_executor(self._pool, self._open, name)
        except Exception:
            self._say(f"{name} can't be opened. Is another program using the hub, like VRCOSC or MultiShock?")
            return False
        self._port, self._text, self.firmware = port, "", ""
        self._gone = False
        thread = threading.Thread(target=self._listen, args=(port, loop), daemon=True)
        thread.start()
        was_hub, missed = False, 0
        try:
            while not self._gone:
                self._wake.clear()
                if time.monotonic() - self._last_order > 3 or not self.connected:
                    missed = 0 if await self._ask() else missed + 1
                was_hub = was_hub or self.known
                if missed >= 3:
                    if was_hub:
                        self._forget("the hub on USB does not answer")
                        self._show()
                    else:
                        self._silent.add(name)
                    return was_hub
                try:
                    await asyncio.wait_for(self._wake.wait(), .2 if missed or not self.known else
                                           self.ASK_EVERY if self.connected else 2)
                except asyncio.TimeoutError:
                    pass
            return was_hub
        except PiShockError:
            return was_hub
        finally:
            self._port = None
            self._forget("the USB connection to the hub was lost")
            self._show()
            await asyncio.shield(loop.run_in_executor(self._pool, self._close, port, thread))

    @staticmethod
    def _close(port, thread) -> None:
        thread.join(1)
        try:
            port.close()
        except Exception:
            pass

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                self._show()
                wide = any(s.rf_id is not None for s in self.settings.shockers)
                wanted = self.settings.usb_port
                names = [wanted] if wanted else await loop.run_in_executor(self._pool, self._find, wide)
                self._silent &= set(names)
                names = [n for n in names if n == wanted or n not in self._silent]
                if not names:
                    self._say("No hub found on USB. It needs a cable that carries data, not only power")
                wait = self.LEAVE_ALONE if names else self.LOOK_EVERY
                for name in names:
                    if await self._session(name):
                        wait = self.LOOK_EVERY
                        break
                await asyncio.sleep(wait)
        finally:
            self._pool.shutdown(wait=False)

    # ---- commands
    async def _order(self, shocker: Shocker, action: str, strength: int, ms: int) -> None:
        if self.firmware == "openshock":
            value = {"model": shocker.model, "id": shocker.rf_id, "type": OS_TYPES[action], "intensity": int(strength),
                     "durationMs": max(OS_SHORTEST, int(ms))}
            line, who = "$rftransmit " + json.dumps(value, separators=(",", ":")), ()
        else:
            value = {"id": shocker.shocker_id, "op": OPS[action], "duration": int(ms)}
            if action in ("zap", "vibrate"):
                value["intensity"] = int(strength)
            line = json.dumps({"cmd": "operate", "value": value}, separators=(",", ":"))
            who = value["id"], value["op"], value["duration"], value.get("intensity", 0)
        reply = asyncio.get_running_loop().create_future()
        self._waiting = who, reply
        self._last_order = time.monotonic()
        try:
            await self._write(line)
            await asyncio.wait_for(reply, self.TAKEN_WITHIN)
        except asyncio.TimeoutError:
            self._forget("")        # it may have restarted
            self._show()
            raise PiShockError("the hub on USB did not answer") from None
        finally:
            self._waiting = None
            if reply.done() and not reply.cancelled():
                reply.exception()       # seen, even if the write failed first

    async def publish(self, shocker: Shocker, action: str, strength: int, ms: int) -> None:
        """Sends once, never again by itself. Raises unless the hub says that it took this command."""
        async with self._one:
            if not self.has(shocker):
                raise PiShockError("the hub is not on USB any more")
            if self.firmware == "pishock" and self.shockers[shocker.shocker_id]:
                raise PiShockError("the shocker is paused on the PiShock website")
            await self._order(shocker, action, strength, ms)

    async def stop(self, shocker: Shocker) -> bool:
        async with self._one:
            for _ in range(2):      # a second stop does no harm
                if not self.has(shocker):
                    return False
                try:
                    await self._order(shocker, "stop", 0, 0)
                    return True
                except PiShockError:
                    pass
        return False


class Ways:
    """What the rules see as PiShock or as OpenShock: the hub on USB if it is there, otherwise the internet.

    The way is chosen before sending. A command that got no reply on one way is NOT sent again on the other one,
    because nobody knows whether the shocker already got it.
    """
    def __init__(self):
        self.net = self.hub = None

    @property
    def connected(self) -> bool:
        return any(w is not None and w.connected for w in (self.hub, self.net))

    async def publish(self, shocker: Shocker, action: str, strength: int, ms: int) -> str:
        if self.hub is not None and self.hub.has(shocker):
            await self.hub.publish(shocker, action, strength, ms)
            return " over USB"
        if self.net is None or not self.net.connected:
            raise PiShockError("this shocker can't be reached over USB, and there is no connection over the internet")
        await self.net.publish(shocker, action, strength, ms)
        return ""

    async def stop(self, shocker: Shocker) -> bool:
        ways = [w for w in (self.hub, self.net) if w is not None]
        return any(await asyncio.gather(*(w.stop(shocker) for w in ways)))


def take_over(settings: Settings, client_id: int, shockers: dict[int, bool]) -> bool:
    """The paused states, and shockers that are not in the list yet. Names stay. True if something changed."""
    have = {s.uid: s for s in settings.shockers}
    found = [Shocker(client_id, i, f"Shocker {i}", p) for i, p in shockers.items()]
    changed = False
    for s in found:
        if s.uid in have and have[s.uid].paused != s.paused:
            have[s.uid].paused, changed = s.paused, True
    new = [s for s in found if s.uid not in have]
    if new:
        settings.merge(new)
    return changed or bool(new)
