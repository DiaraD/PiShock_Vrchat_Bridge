"""The rules: one press on the avatar = one command = Success only if the server or the hub on USB confirmed it."""
from __future__ import annotations
import asyncio
import time
from .pishock import reason
from .settings import Settings

P = "VRCOSC/PiShock/"       # the names that V5 and V6 of the collar already use
BUTTONS = {P + "Shock": "zap", P + "Vibrate": "vibrate", P + "Beep": "beep"}
STRENGTH, SUCCESS = P + "Intensity", P + "Success"
AVATAR_ON, AVATAR_LOCK = "SHOCK/PiShockRemoteActivated", "SHOCK/ManualLock"
PREFIX = "/avatar/parameters/"
NAMES = {"pishock": "PiShock", "openshock": "OpenShock"}


class Core:
    MIN_GAP = 0.8           # seconds between two commands, so that the hub is not flooded
    TOO_LATE = 4.0          # the avatar gives up after 5 s; a later Success would start the next particles

    def __init__(self, settings: Settings, send, read, emit):
        self.settings, self.send, self.read, self.emit = settings, send, read, emit
        self.services: dict = {}        # "pishock" and "openshock", the ones that are set up
        self.stopped = False
        self.strength: float | None = None
        self.last_heard = -1e9
        self._down: dict[str, bool] = {}
        self._busy_until = self._runs_until = self._own_success = self._warned = -1e9
        self._round = 0     # goes up with every stop
        self._tasks: set[asyncio.Task] = set()

    def _start(self, job) -> None:
        task = asyncio.ensure_future(job)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_message(self, address: str, value) -> None:
        now = time.monotonic()
        self.last_heard = now
        if address == "/avatar/change":
            self.strength = None    # ask VRChat again if the new avatar does not tell it
            self._down.clear()
            return
        name = address[len(PREFIX):] if address.startswith(PREFIX) else ""
        if name in BUTTONS:
            down, self._down[name] = self._down.get(name, False), bool(value)
            if value and not down:
                self._start(self.fire(BUTTONS[name]))
        elif name == STRENGTH and isinstance(value, (int, float)):
            self.strength = float(value)
        elif name == SUCCESS and value and now > self._own_success + 2 and now > self._warned + 60:
            self._warned = now
            self.emit("log", "WARNING: another program also answers the avatar. Switch off the PiShock module in "
                             "VRCOSC, or every press fires twice")
        elif ((name == AVATAR_ON and not value) or (name == AVATAR_LOCK and value)) and now < self._runs_until:
            self._start(self.stop("switched off on the avatar"))

    async def _percent(self, action: str) -> int:
        if action == "beep":
            return 0
        value = self.strength
        if value is None:
            value = await asyncio.get_running_loop().run_in_executor(None, self.read, STRENGTH)
            if isinstance(value, (int, float)):
                self.strength = float(value)
        if not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ValueError("the strength is not known yet. Press up or down once")
        percent = min(round(value * 100), self.settings.zap_max if action == "zap" else self.settings.vibrate_max)
        if percent < 1:
            raise ValueError("the strength or the maximum is 0 %")
        return percent

    async def fire(self, action: str, only=None) -> bool:
        """only: a single shocker, for the test beep of the window (does not tell the avatar)."""
        begin, current = time.monotonic(), self._round
        targets = [only] if only else self.settings.ticked
        try:
            if self.stopped:
                raise ValueError("the bridge is stopped")
            if begin < self._busy_until:
                raise ValueError("the last one is still running")
            if not targets:
                raise ValueError("no shocker is ticked")
            away = {s.service for s in targets if not getattr(self.services.get(s.service), "connected", False)}
            targets = [s for s in targets if s.service not in away]
            missing = " and ".join(NAMES[x] for x in sorted(away, reverse=True))
            if away and not targets:
                raise ValueError(f"{missing} is not connected")
            if away:
                self.emit("log", f"{missing} is not connected, NOT sent there")
            targets, paused = [s for s in targets if not s.paused], [s for s in targets if s.paused]
            for s in paused:
                self.emit("log", f"{s.name} is paused. Press Refresh after unpausing it")
            if not targets:
                raise ValueError("nothing to send to")
            seconds = getattr(self.settings, action + "_s")
            if any(s.service == "openshock" for s in targets):
                seconds = max(seconds, 0.3)     # OpenShock takes nothing shorter
            self._busy_until = begin + max(seconds, self.MIN_GAP)       # before the first await: no double fire
            try:
                percent = await self._percent(action)
            except ValueError:
                self._busy_until = -1e9
                raise
            if current != self._round:
                raise ValueError("stopped")
        except ValueError as exc:
            self.emit("log", f"{action.capitalize()} not sent: {exc}")
            return False
        self._runs_until = time.monotonic() + seconds + 1
        what = f"{action.capitalize()} {seconds:g} s" + (f" at {percent} %" if action != "beep" else "")

        async def one(s):
            way = await self.services[s.service].publish(s, action, percent, round(seconds * 1000))
            return f"{round((time.monotonic() - begin) * 1000)} ms{way or ''}"   # from the press reaching the bridge to the reply
        results = await asyncio.gather(*map(one, targets), return_exceptions=True)
        for s, r in zip(targets, results):
            self.emit("log", f"{what} on {s.name}: " + (f"NOT confirmed, {reason(r)}" if isinstance(r, Exception) else f"confirmed in {r}"))
        good = any(not isinstance(r, BaseException) for r in results)
        if good and only is None and current == self._round and time.monotonic() - begin < self.TOO_LATE:
            await self._success(seconds, current)
        return good

    async def _success(self, seconds: float, current: int) -> None:
        """Success stays on as long as the command runs, so that the avatar's effect can end with it."""
        end = time.monotonic() + max(seconds, 0.4)      # 0.4: long enough for the animator to see it
        self._busy_until = max(self._busy_until, end + 0.3)     # never on when the next press starts
        self._own_success = end
        self.send(SUCCESS, True)
        while time.monotonic() < end and current == self._round:
            await asyncio.sleep(0.05)
        self._own_success = time.monotonic()
        self.send(SUCCESS, False)

    async def stop(self, why: str) -> None:
        self._round += 1
        self._runs_until = -1e9
        targets = self.settings.shockers     # all of them, also one that was just unticked
        sent = await asyncio.gather(*(self.services[s.service].stop(s) for s in targets if s.service in self.services))
        failed = sorted({NAMES[s.service] for s, ok in zip([s for s in targets if s.service in self.services], sent) if not ok})
        self.emit("log", f"STOP ({why}): " + (f"NOT sent, {' and '.join(failed)} is not reachable" if failed else
                                              "sent" if sent else "no shocker connected"))
