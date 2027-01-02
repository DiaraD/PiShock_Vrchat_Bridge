"""The hub on USB, against a stand-in that behaves like the firmware of PiShock on a Next, or like OpenShock."""
import asyncio
import json
import os
import queue
import threading
import time
import pytest
from bridge import usb
from bridge.core import PREFIX, Core, P
from bridge.pishock import PiShockError
from bridge.settings import Settings, Shocker

SECRET = "my-wifi-password"


class FakePort:
    """reply: ok, silent, garbled, late, other."""
    def __init__(self, online=True, foreign=False, client=11):
        self.reply, self.online, self.foreign, self.client = "ok", online, foreign, client
        self.says = {}          # more fields of info
        self.estop, self.mute = False, False
        self.paused, self.restarts, self.orders, self.out, self.dead = False, 0, [], queue.Queue(), False

    in_waiting = 0

    def read(self, n):
        try:
            data = self.out.get(timeout=.05)
        except queue.Empty:
            data = b""
        if self.dead:
            raise OSError("gone")
        return data

    def say(self, line):
        raw = (line + "\r\n").encode()
        for i in range(0, len(raw), 32):        # it comes in pieces
            self.out.put(raw[i:i + 32])

    def write(self, raw):
        if self.dead:
            raise OSError("gone")
        assert raw.endswith(b"\n")
        if self.mute:
            return
        if self.foreign:
            return self.openshock(raw.decode().strip())
        m = json.loads(raw)
        if m["cmd"] == "info":
            return self.say("TERMINALINFO: " + json.dumps({
                "version": "1.0.5", "type": 3, "connected": self.online, "clientId": self.client,
                "shockers": [{"id": 101, "type": 1, "paused": self.paused}, {"id": 103, "type": 1, "paused": False}],
                "networks": [{"ssid": "home", "password": SECRET}], **self.says}))
        if not self.online:
            return self.restart()
        self.orders.append(m["value"])
        if self.reply == "ok":
            self.say("Received JSON: " + raw.decode().strip())
        elif self.reply == "garbled":
            self.say('Received JSON: {"cmd":"operate","vlue":{"id":101')
        elif self.reply == "other":
            self.say('Received JSON: {"cmd":"operate","value":{"id":101,"op":"end","duration":0}}')
        elif self.reply == "late":
            threading.Timer(.6, self.say, ["Received JSON: " + raw.decode().strip()]).start()

    def openshock(self, line):
        if line == "$version":
            return self.say("\r\n  Version:  1.6.0\r\n    Board:  Pishock-2023\r\n     Chip:  ESP32")
        if not line.startswith("$rftransmit "):
            return self.say('$SYS$|Error|Command "' + line.split(" ")[0] + '" not found')
        value = json.loads(line.split(" ", 1)[1])
        assert set(value) == {"model", "id", "type", "intensity", "durationMs"} and value["durationMs"] >= 300
        self.orders.append(value)
        if self.reply == "ok":
            self.say("$SYS$|Error|Failed to send command" if self.estop else "$SYS$|Success|Command sent")

    def restart(self):
        self.restarts, self.online = self.restarts + 1, False
        self.say("rst:0x1 (POWERON_RESET),boot:0x13")

    def close(self):
        pass


class FakeBroker:
    def __init__(self, connected=True):
        self.connected, self.got = connected, []

    async def publish(self, s, action, strength, ms):
        self.got.append((s.shocker_id, action, strength, ms))

    async def stop(self, s):
        self.got.append((s.shocker_id, "stop", 0, 0))
        return True


class Rig:
    def __init__(self, port, broker):
        self.port, self.there = port, True
        self.log, self.sent, self.infos = [], [], []
        self.settings = Settings(shockers=[Shocker(11, 101, "Leg", on=True), Shocker(99, 500, "Friend's")], zap_s=.1, vibrate_s=.1, beep_s=.1)
        self.core = Core(self.settings, lambda n, v: self.sent.append((n, v)), lambda n: None, lambda k, d: self.log.append(f"{k}: {d}"))
        self.core.MIN_GAP = 0
        self.opened = []
        self.hub = usb.Hub(self.settings, lambda k, d: self.log.append(f"{k}: {d}"), on_info=lambda *x: self.infos.append(x),
                           find=lambda wide: ["COM5"] if self.there else [], open_=self.open)
        self.hub.TAKEN_WITHIN, self.hub.ANSWER, self.hub.ASK_EVERY, self.hub.LOOK_EVERY = .3, .3, .2, .1
        self.hub.SETTLE = .5
        self.ways = self.core.services["pishock"] = self.core.services["openshock"] = usb.Ways()
        self.ways.hub, self.ways.net = self.hub, broker

    def open(self, name):
        self.opened.append(name)
        return self.port

    async def until(self, what, seconds=4):
        end = time.monotonic() + seconds
        while not what():
            assert time.monotonic() < end, self.log
            await asyncio.sleep(.01)

    async def press(self, button="Shock", strength=.15, wait=.7):
        self.core.on_message(PREFIX + P + "Intensity", strength)
        self.core.on_message(PREFIX + P + button, True)
        await asyncio.sleep(.02)
        self.core.on_message(PREFIX + P + button, False)
        await asyncio.sleep(wait)


def run(test, port=None, broker=None, ready=True):
    async def go():
        r = Rig(port or FakePort(), broker)
        task = asyncio.create_task(r.hub.run())
        try:
            if ready:
                await r.until(lambda: r.hub.connected)
            await test(r)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert SECRET not in "\n".join(r.log)
        assert r.port.restarts == 0 or not r.port.orders
    asyncio.run(go())


@pytest.mark.parametrize("button,want", [
    ("Shock", {"id": 101, "op": "shock", "duration": 100, "intensity": 15}),
    ("Vibrate", {"id": 101, "op": "vibrate", "duration": 100, "intensity": 15}),
    ("Beep", {"id": 101, "op": "beep", "duration": 100})])
def test_a_press_goes_over_the_cable_once_and_not_over_the_internet(button, want):
    b = FakeBroker()

    async def t(r):
        await r.press(button)
        assert r.port.orders == [want] and b.got == []
        assert r.sent == [(P + "Success", True), (P + "Success", False)]
        assert any("confirmed in " in x and x.endswith("ms over USB") for x in r.log)
    run(t, broker=b)


@pytest.mark.parametrize("reply", ["silent", "late", "other"])
def test_no_reply_is_no_success_and_is_never_sent_again_over_the_internet(reply):
    b = FakeBroker()

    async def t(r):
        r.port.reply = reply
        await r.press(wait=1)
        assert len(r.port.orders) == 1 and b.got == [] and r.sent == []
        assert any("NOT confirmed" in x for x in r.log)
        r.port.reply = "ok"
        await r.until(lambda: r.hub.connected)
        await r.press()
        assert len(r.port.orders) == 2 and len(r.sent) == 2
    run(t, broker=b)


def test_an_answer_with_lost_letters_counts():
    async def t(r):
        r.port.reply = "garbled"
        await r.press()
        assert len(r.sent) == 2
    run(t)


def test_nothing_is_sent_while_the_hub_starts():
    async def t(r):
        await r.until(lambda: r.hub.known)
        assert not r.hub.connected
        await r.press()
        assert r.port.orders == [] and r.port.restarts == 0 and r.sent == []
        r.port.online = True
        await r.until(lambda: r.hub.connected)
        await r.press()
        assert len(r.port.orders) == 1
    run(t, port=FakePort(online=False), ready=False)


def test_radio_line_is_enough_without_the_server():
    async def t(r):
        await r.until(lambda: r.hub.known)
        r.port.say("Transmitter task going sleepy sleep")
        await r.until(lambda: r.hub.connected)
    run(t, port=FakePort(online=False), ready=False)


def test_restart_is_noticed():
    async def t(r):
        r.port.restart()
        await r.until(lambda: not r.hub.connected)
        await r.press()
        assert r.port.orders == []
    run(t)


def test_the_internet_takes_over_when_the_cable_is_pulled_and_back():
    b = FakeBroker()

    async def t(r):
        r.there, r.port.dead = False, True
        await r.until(lambda: not r.hub.connected)
        await r.press()
        assert b.got == [(101, "zap", 15, 100)] and len(r.sent) == 2
        r.port, r.there = FakePort(), True
        await r.until(lambda: r.hub.connected)
        await r.press()
        assert len(r.port.orders) == 1 and len(b.got) == 1
    run(t, broker=b)


def test_shockers_of_other_hubs_use_the_internet():
    b = FakeBroker()

    async def t(r):
        r.settings.shockers[1].on = True
        await r.press()
        assert [o["id"] for o in r.port.orders] == [101] and [g[0] for g in b.got] == [500]
    run(t, broker=b)


def test_another_hub_with_the_same_shocker_number_is_not_used():
    async def t(r):
        await r.press()
        assert r.port.orders == [] and r.sent == []
    run(t, port=FakePort(client=12))


def test_paused_on_the_website():
    b = FakeBroker()

    async def t(r):
        r.port.paused = True
        await r.until(lambda: r.hub.shockers.get(101))
        await r.press()
        assert r.port.orders == [] and b.got == [] and r.sent == []
    run(t, broker=b)


def test_stop_goes_both_ways_and_is_tried_twice():
    b = FakeBroker()

    async def t(r):
        r.settings.zap_s = 2
        await r.press(wait=.2)
        assert r.sent == [(P + "Success", True)]
        await r.core.stop("test")
        await asyncio.sleep(.2)
        assert r.port.orders[-1] == {"id": 101, "op": "end", "duration": 0}
        assert (101, "stop", 0, 0) in b.got and r.sent[-1] == (P + "Success", False)
    run(t, broker=b)


def test_two_shockers_one_after_the_other():
    async def t(r):
        r.settings.shockers.append(Shocker(11, 103, "Arm", on=True))
        await r.press()
        assert sorted(o["id"] for o in r.port.orders) == [101, 103] and len(r.sent) == 2
    run(t)


@pytest.mark.parametrize("says", [{"subscriber": True}, {"polled": True, "internet": True}])
def test_a_hub_that_never_says_connected_although_it_is_online(says):
    """Seen with firmware 3.1.1: connected = false all the time. 1.2.0 waited forever."""
    port = FakePort(online=False)
    port.says = {"internet": False, "polled": False, "subscriber": False}

    async def t(r):
        await r.until(lambda: r.hub.known)
        await asyncio.sleep(.8)
        assert not r.hub.connected          # really starting
        port.says.update(says)
        begin = time.monotonic()
        await r.until(lambda: r.hub.connected, 6)
        assert time.monotonic() - begin > .5
        port.restart = lambda: None
        port.online = True
        port.says["connected"] = False
        await r.press()
        assert len(port.orders) == 1 and len(r.sent) == 2
    run(t, port=port, ready=False)


def test_a_hub_that_stays_offline_says_why_without_secrets():
    port = FakePort(online=False)
    port.says = {"internet": False, "version": "3.1.1.231119.1556"}

    async def t(r):
        r.hub.EXPLAIN = .5
        await r.until(lambda: any("still not online" in x for x in r.log), 6)
        line = next(x for x in r.log if "still not online" in x)
        assert "internet no" in line and "3.1.1.231119.1556" in line and not r.hub.connected
    run(t, port=port, ready=False)


def test_a_gadget_that_says_nothing_is_asked_only_once():
    port = FakePort()
    port.mute = True

    async def t(r):
        r.hub.ANSWER, r.hub.LEAVE_ALONE = .05, .05
        await asyncio.sleep(1.5)
        assert r.opened == ["COM5"]
        r.there = False
        await asyncio.sleep(.4)
        port.mute, r.there = False, True        # plugged in again, and now it is a hub
        await r.until(lambda: r.hub.connected)
    run(t, port=port, ready=False)


OS_HUB, OS_LEG, OS_ARM, OS_HUB2 = ("0190a000-0000-7000-8000-00000000000%d" % n for n in (1, 2, 3, 4))


def os_shocker(**k):
    return Shocker(**{"client_id": OS_HUB, "shocker_id": OS_LEG, "name": "Leg", "on": True, "service": "openshock",
                      "rf_id": 12345, "model": "caixianlin", **k})


def run_os(test, shockers, broker=None, **port):
    async def t(r):
        r.settings.shockers[:] = shockers
        await r.until(lambda: r.hub.connected)
        await test(r)
    run(t, port=FakePort(foreign=True, **port), broker=broker, ready=False)


@pytest.mark.parametrize("button,kind,strength", [("Shock", "shock", 15), ("Vibrate", "vibrate", 15), ("Beep", "sound", 0)])
def test_openshock_over_the_cable_without_wifi(button, kind, strength):
    b = FakeBroker()

    async def t(r):
        await r.press(button)
        assert r.port.orders == [{"model": "caixianlin", "id": 12345, "type": kind, "intensity": strength, "durationMs": 300}]
        assert b.got == [] and len(r.sent) == 2 and any("over USB" in x for x in r.log)
    run_os(t, [os_shocker()], b, online=False)


def test_openshock_emergency_stop_is_no_success():
    async def t(r):
        r.port.estop = True
        await r.press()
        assert len(r.port.orders) == 1 and r.sent == [] and any("refused" in x for x in r.log)
        assert r.hub.connected
    run_os(t, [os_shocker()])


def test_openshock_stop_and_silence():
    async def t(r):
        r.settings.zap_s = 2
        await r.press(wait=.2)
        await r.core.stop("test")
        assert r.port.orders[-1] == {"model": "caixianlin", "id": 12345, "type": "stop", "intensity": 0, "durationMs": 300}
        await asyncio.sleep(.2)
        assert r.sent == [(P + "Success", True), (P + "Success", False)]
        r.port.reply = "silent"
        r.sent.clear()
        r.settings.zap_s, r.core._busy_until = .1, -1e9
        await r.press(wait=.6)
        assert r.sent == [] and any("did not answer" in x for x in r.log)
        r.port.reply = "ok"
        await r.until(lambda: r.hub.connected)
    run_os(t, [os_shocker()])


def test_openshock_shared_shockers_and_unclear_hubs_use_the_internet():
    b = FakeBroker()

    async def t(r):
        await r.press()
        assert r.port.orders == [] and [g[0] for g in b.got] == [OS_ARM]
        r.settings.shockers[:] = [os_shocker(), os_shocker(client_id=OS_HUB2, shocker_id=OS_ARM, rf_id=7, on=False)]
        await r.press()
        assert r.port.orders == [] and len(b.got) == 2
        r.settings.usb_openshock_hub = OS_HUB
        await r.press()
        assert len(r.port.orders) == 1 and len(b.got) == 2
    run_os(t, [os_shocker(shocker_id=OS_ARM, rf_id=None, model="")], b)


def test_a_pishock_shocker_is_not_sent_to_an_openshock_hub():
    async def t(r):
        await r.press()
        assert r.port.orders == [] and r.sent == []
    run_os(t, [Shocker(11, 101, "Leg", on=True)])


def test_port_in_use_is_told_once():
    async def t(r):
        def busy(name):
            raise OSError("access denied")
        r.hub._open, r.hub.LEAVE_ALONE = busy, .05
        await r.until(lambda: any("can't be opened" in x for x in r.log))
        await asyncio.sleep(.4)
        assert sum("can't be opened" in x for x in r.log) == 1
        with pytest.raises(PiShockError):
            await r.ways.publish(r.settings.shockers[0], "zap", 1, 100)
    run(t, ready=False)


def test_shockers_of_the_hub_appear_without_an_account_and_names_stay():
    s = Settings()
    assert usb.take_over(s, 11, {101: False}) and s.shockers[0].uid == "11:101" and s.shockers[0].on
    s.shockers[0].name = "Leg"
    assert not usb.take_over(s, 11, {101: False})
    assert usb.take_over(s, 11, {101: True, 102: False})
    assert [(x.name, x.paused, x.on) for x in s.shockers] == [("Leg", True, True), ("Shocker 102", False, False)]


def test_settings_keep_the_switch():
    s = Settings(usb=True, usb_port="COM7", shockers=[os_shocker()])
    s.save()
    assert Settings.load().shockers == [os_shocker()] and Settings.load().openshock_hub == OS_HUB
    assert (Settings.load().usb, Settings.load().usb_port) == (True, "COM7")
    assert Settings().usb is False


@pytest.mark.skipif(os.name == "nt", reason="needs a pseudo terminal")
def test_through_a_real_serial_port():
    import pty
    import tty
    master, slave = pty.openpty()
    tty.setraw(slave)
    fake, text = FakePort(), b""

    def pump():
        nonlocal text
        while True:
            try:
                text += os.read(master, 256)
            except OSError:
                return
            while b"\n" in text:
                line, text = text.split(b"\n", 1)
                fake.write(line + b"\n")
            while not fake.out.empty():
                os.write(master, fake.out.get())
    threading.Thread(target=pump, daemon=True).start()

    async def go():
        log = []
        hub = usb.Hub(Settings(usb_port=os.ttyname(slave)), lambda k, d: log.append(d))
        task = asyncio.create_task(hub.run())
        for _ in range(300):
            if hub.connected:
                break
            await asyncio.sleep(.01)
        assert hub.connected, log
        begin = time.perf_counter()
        await hub.publish(Shocker(11, 101), "vibrate", 5, 300)
        assert time.perf_counter() - begin < .2 and fake.orders[0]["op"] == "vibrate"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(go())
