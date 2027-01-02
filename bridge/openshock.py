"""OpenShock connection over its public API (https://github.com/OpenShock/API).

publish() returns only when the server has accepted exactly this command. Connections are kept open,
so a press does not have to wait for a new handshake.
"""
from __future__ import annotations
import asyncio
import json
import re
import select
import ssl
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit
from . import __version__
from .pishock import PiShockError, reason
from .settings import Shocker

URL = "https://api.openshock.app"
TYPES = {"zap": "Shock", "vibrate": "Vibrate", "beep": "Sound", "stop": "Stop"}
SHORTEST = 300      # ms, OpenShock takes nothing shorter
REFUSED = {401: "the token is wrong or has expired", 403: "not allowed for this token, shocker or action",
           404: "this shocker is not known", 412: "the shocker is paused", 429: "too many commands in one minute"}


def _radio(s: dict) -> dict:
    """The number and model of an own shocker as its hub calls them. Shared ones come without."""
    model = str(s.get("model") or "").lower().replace("pettrainer", "petrainer")
    number = s.get("rfId")
    if isinstance(number, int) and 0 <= number <= 65535 and re.fullmatch(r"[a-z0-9]{1,32}", model):
        return {"rf_id": number, "model": model}
    return {}


class OpenShock:
    ACK_TIMEOUT = 3.0       # the avatar waits 5 s
    CHECK_EVERY = 20.0      # keeps a connection warm and notices changes of the token

    def __init__(self, token: str, emit, url: str = URL):
        part = urlsplit(url)
        if part.scheme != "https" and part.hostname not in ("127.0.0.1", "localhost"):
            raise PiShockError("OpenShock: the address must start with https")
        self._token, self.emit, self._part = token, emit, part
        self.connected = False
        self.lowest_percent, self.lowest_ms = 0, SHORTEST
        self.on_shockers, self.watch = None, lambda: False      # USB does not ask the server, so a pause has to be fetched
        self._idle: list[HTTPConnection] = []
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(6, "openshock")

    # ---- one request, runs in a worker thread
    def _open(self) -> HTTPConnection:
        with self._lock:
            while self._idle:
                c = self._idle.pop()
                if c.sock is not None and not select.select([c.sock], [], [], 0)[0]:
                    return c
                c.close()       # the server has closed it meanwhile
        make = {"timeout": self.ACK_TIMEOUT}
        if self._part.scheme == "https":
            return HTTPSConnection(self._part.hostname, self._part.port, context=ssl.create_default_context(), **make)
        return HTTPConnection(self._part.hostname, self._part.port, **make)

    def request(self, method: str, path: str, body=None):
        """Sends once. No second try here: after a lost reply nobody knows whether the shocker got it."""
        c = self._open()
        try:
            c.request(method, path, json.dumps(body) if body is not None else None, {
                "OpenShockToken": self._token, "User-Agent": f"PiShock-VRChat-Bridge/{__version__}",
                "Accept": "application/json", **({"Content-Type": "application/json"} if body is not None else {})})
            answer = c.getresponse()
            data = answer.read(4_000_000)
        except HTTPException:
            c.close()
            raise PiShockError("the connection was lost") from None
        except BaseException:
            c.close()
            raise
        with self._lock:
            self._idle.append(c)
        if answer.status != 200:
            raise PiShockError(f"OpenShock: {REFUSED.get(answer.status, f'HTTP {answer.status}')}")
        try:
            return json.loads(data) if data else {}
        except ValueError:
            raise PiShockError("OpenShock: the reply can't be read") from None

    async def _ask(self, *args):
        return await asyncio.get_running_loop().run_in_executor(self._pool, self.request, *args)

    # ---- account
    async def check(self) -> None:
        """What the token may do. A token can have a minimum: the server then RAISES everything to it."""
        info = await self._ask("GET", "/2/tokens/self")
        try:
            control = info.get("shockerControl") or {}
            if "shockers.use" not in info["permissions"]:
                raise PiShockError("OpenShock: the token is missing the permission shockers.use")
            if control.get("paused"):
                raise PiShockError("OpenShock: the token is paused")
            self.lowest_percent = int((control.get("intensity") or {}).get("min") or 0)
            self.lowest_ms = int((control.get("duration") or {}).get("min") or SHORTEST)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise PiShockError("OpenShock: the reply about the token can't be read") from None

    async def shockers(self) -> list[Shocker]:
        found = []
        for path, inner in (("/1/shockers/own", None), ("/1/shockers/shared", "devices")):
            try:
                groups = (await self._ask("GET", path))["data"]
                hubs = groups if inner is None else [h for g in groups for h in g[inner]]
                found += [Shocker(str(uuid.UUID(h["id"])), str(uuid.UUID(s["id"])), str(s.get("name") or "Shocker"),
                                  bool(s.get("isPaused")), service="openshock", **_radio(s)) for h in hubs for s in h["shockers"]]
            except (KeyError, TypeError, ValueError):
                raise PiShockError("OpenShock: the shocker list can't be read") from None
        return found

    async def run(self) -> None:
        delay, last = 4, None
        try:
            while True:
                try:
                    await self.check()
                    delay, last = 4, None
                    if not self.connected:
                        self.connected = True
                        self.emit("openshock", "connected")
                        self.emit("log", "OpenShock connected")
                        if self.lowest_percent:
                            self.emit("log", f"WARNING: your OpenShock token has a minimum of {self.lowest_percent} %. "
                                             "Weaker commands are not sent, because OpenShock would raise them")
                    if self.on_shockers and self.watch():
                        self.on_shockers(await self.shockers())
                    await asyncio.sleep(self.CHECK_EVERY)
                except Exception as exc:
                    why = reason(exc)
                    if self.connected or why != last:
                        self.emit("log", f"{why if why.startswith('OpenShock') else 'OpenShock: ' + why}. Trying again")
                    last, self.connected = why, False
                    self.emit("openshock", "not connected")
                    await asyncio.sleep(delay)
                    delay = min(30, delay * 2)
        finally:
            self.connected = False
            self.emit("openshock", "not connected")
            self.close()

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for c in idle:
            c.close()
        self._pool.shutdown(wait=False)

    # ---- commands
    def command(self, shocker: Shocker, action: str, strength: int, ms: int) -> dict:
        return {"shocks": [{"id": shocker.shocker_id, "type": TYPES[action], "intensity": int(strength),
                            "duration": max(SHORTEST, int(ms)), "exclusive": True}], "customName": "VRChat"}

    async def publish(self, shocker: Shocker, action: str, strength: int, ms: int) -> None:
        if not self.connected:
            raise PiShockError("OpenShock is not connected")
        if action in ("zap", "vibrate") and strength < self.lowest_percent:
            raise PiShockError(f"your OpenShock token would raise it to {self.lowest_percent} %. Set its minimum to 0")
        if max(SHORTEST, ms) < self.lowest_ms:
            raise PiShockError(f"your OpenShock token would stretch it to {self.lowest_ms / 1000:g} s. Set its minimum to 0.3")
        await asyncio.wait_for(self._ask("POST", "/2/shockers/control", self.command(shocker, action, strength, ms)),
                               self.ACK_TIMEOUT)

    async def stop(self, shocker: Shocker) -> bool:
        try:
            await asyncio.wait_for(self._ask("POST", "/2/shockers/control", self.command(shocker, "stop", 0, SHORTEST)), 2)
            return True
        except Exception:
            return False
