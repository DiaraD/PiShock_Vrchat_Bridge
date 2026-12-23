"""PiShock cloud connection (V2 broker), taken from the PiShock-DGLAB-Intiface-Bridge and cut down.

publish() returns only when the server has confirmed exactly this command.
"""
from __future__ import annotations
import asyncio
import json
import ssl
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import websockets
from . import __version__
from .settings import Shocker

BROKER = "wss://broker.pishock.com/v2"
USER_URLS = [("https://auth.pishock.com/Auth/GetUserIfAPIKeyValid", True), ("https://api.pishock.com/Account", False)]
DEVICE_URLS = ["https://api.pishock.com/PiShock/GetUserDevices", "https://ps.pishock.com/PiShock/GetUserDevices"]
CODES = {"zap": "s", "vibrate": "v", "beep": "b", "stop": "e"}


class PiShockError(RuntimeError):
    """The text is safe to show: no key and no address in it."""


def reason(exc: BaseException) -> str:
    """Never use str(exc) of a network error: it can hold the address with the API key."""
    if isinstance(exc, PiShockError):
        return str(exc)
    status = getattr(exc, "code", None) if isinstance(exc, HTTPError) else \
        getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return f"HTTP {status}" + (" (check username and API key)" if status in (401, 403) else "")
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "no reply in time"
    if isinstance(exc, (OSError, ConnectionError)):
        return "no connection"
    return type(exc).__name__


def _get(url: str, query: dict, username: str, key: str):
    request = Request(url + ("?" + urlencode(query) if query else ""), headers={
        "Accept": "application/json", "User-Agent": f"PiShock-VRChat-Bridge/{__version__}",
        "X-PiShock-Username": username, "X-PiShock-Api-Key": key})
    with urlopen(request, timeout=8, context=ssl.create_default_context()) as r:
        return json.loads(r.read(1_000_000).decode("utf-8"))


def find_user(username: str, key: str) -> int:
    why = []
    for url, with_name in USER_URLS:
        try:
            data = _get(url, {"username": username} if with_name else {}, username, key)
            uid = int(data.get("UserID") or data.get("UserId") or data.get("userId") or 0)
            if uid > 0:
                return uid
            why.append("no user ID in the reply")
        except Exception as exc:
            why.append(reason(exc))
    raise PiShockError("Login failed: " + "; ".join(why))


def find_shockers(user_id: int, username: str, key: str) -> list[Shocker]:
    why = []
    for url in DEVICE_URLS:
        try:
            return [Shocker(int(hub["clientId"]), int(s["shockerId"]), str(s.get("name") or "Shocker"),
                            bool(s.get("isPaused")))
                    for hub in _get(url, {"UserId": user_id, "api": "true"}, username, key)
                    for s in hub.get("shockers", [])]
        except Exception as exc:
            why.append(reason(exc))
    raise PiShockError("Could not read the shocker list: " + "; ".join(why))


class Broker:
    ACK_TIMEOUT = 3.0       # the avatar waits 5 s

    def __init__(self, username: str, key: str, user_id: int, emit, url: str = BROKER):
        self.username, self._key, self.user_id, self.emit, self.url = username, key, user_id, emit, url
        self.connected, self.ws = False, None
        self._pending: dict[tuple, asyncio.Future] = {}
        self._pong: asyncio.Future | None = None

    def command(self, shocker: Shocker, action: str, strength: int, ms: int) -> dict:
        return {"Operation": "PUBLISH", "PublishCommands": [{
            "Target": f"c{shocker.client_id}-ops",
            "Body": {"id": shocker.shocker_id, "m": CODES[action], "i": int(strength), "d": int(ms), "r": True,
                     "l": {"u": self.user_id, "ty": "api", "w": False, "h": False, "o": "PiShock-VRChat-Bridge"}}}]}

    @staticmethod
    def identity(command) -> tuple | None:
        """Shocker, action, strength and duration, so that a reply is never credited to another command."""
        try:
            if isinstance(command, str):
                command = json.loads(command)
            one, = command["PublishCommands"]
            b = one["Body"]
            return str(one["Target"]), str(b["id"]), str(b["m"]), int(b["i"]), int(b["d"])
        except (KeyError, IndexError, TypeError, ValueError):
            return None

    async def run(self) -> None:
        delay = 4
        while True:
            try:
                query = urlencode({"Username": self.username, "ApiKey": self._key})
                async with websockets.connect(f"{self.url}?{query}", open_timeout=8, ping_interval=20,
                                              ping_timeout=10, max_size=1_000_000) as ws:
                    self.ws, self._pong = ws, asyncio.get_running_loop().create_future()
                    await ws.send(json.dumps({"Operation": "PING"}))
                    reader = asyncio.create_task(self._read(ws))
                    try:
                        await asyncio.wait_for(self._pong, 8)
                        self.connected, delay = True, 4
                        self.emit("pishock", "connected")
                        self.emit("log", "PiShock connected")
                        await reader
                    finally:
                        reader.cancel()
                        await asyncio.gather(reader, return_exceptions=True)
                self.emit("log", "PiShock closed the connection")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.emit("log", f"PiShock: {reason(exc)}. Next try in {delay} s")
            finally:
                self.connected, self.ws = False, None
                for f in self._pending.values():
                    if not f.done():
                        f.set_exception(PiShockError("the connection was lost"))
                self.emit("pishock", "not connected")
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

    async def _read(self, ws) -> None:
        async for raw in ws:
            try:
                data = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("Message") == "PONG" and not self._pong.done():
                self._pong.set_result(True)
            who = self.identity(data.get("OriginalCommand"))
            waiting = self._pending.get(who)
            if data.get("IsError") is True:
                self.emit("log", "PiShock reported an error")   # its text can hold account data
                if waiting and not waiting.done():
                    waiting.set_exception(PiShockError("PiShock refused it (paused, no permission or wrong ID)"))
            elif data.get("Message") == "Publish successful.":
                if waiting and not waiting.done():
                    waiting.set_result(True)
                elif who is None:
                    self.emit("log", "PiShock confirmed something without saying what; not counted")

    async def publish(self, shocker: Shocker, action: str, strength: int, ms: int) -> None:
        """Sends once, never again by itself. Raises unless the server confirms this command."""
        if not self.connected or self.ws is None:
            raise PiShockError("PiShock is not connected")
        payload = self.command(shocker, action, strength, ms)
        who = self.identity(payload)
        self._pending[who] = reply = asyncio.get_running_loop().create_future()
        try:
            await self.ws.send(json.dumps(payload, separators=(",", ":")))
            await asyncio.wait_for(reply, self.ACK_TIMEOUT)
        finally:
            self._pending.pop(who, None)

    async def stop(self, shocker: Shocker) -> bool:
        if not self.connected or self.ws is None:
            return False
        try:
            await asyncio.wait_for(self.ws.send(json.dumps(self.command(shocker, "stop", 0, 0))), 1)
            return True
        except Exception:
            return False
