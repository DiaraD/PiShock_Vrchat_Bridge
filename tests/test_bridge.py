"""Everything over real local sockets, with a fake PiShock server and a fake VRChat."""
import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import urlopen
import pytest
import websockets
from bridge import osc
from bridge.core import PREFIX, Core, P
from bridge.pishock import Broker
from bridge.settings import Settings, Shocker, folder
from bridge.vrchat import VRChat


class Rig:
    """reply: ok, error, silent, late, other (confirms a different command), bare (says not what)."""
    async def __aenter__(self):
        self.reply, self.got, self.log, self.sent = "ok", [], [], []
        self.server = await websockets.serve(self.serve, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.settings = Settings(shockers=[Shocker(11, 101, "Leg", on=True), Shocker(11, 102, "Arm")],
                                 zap_s=.1, vibrate_s=.1, beep_s=.1)
        self.core = Core(self.settings, lambda n, v: self.sent.append((n, v)), lambda n: self.vrchat_value, self.emit)
        self.core.MIN_GAP = 0
        self.vrchat_value = None
        self.broker = self.core.services["pishock"] = Broker("diara", "secret-key", 7, self.emit, f"ws://127.0.0.1:{port}")
        self.broker.ACK_TIMEOUT = .5
        self.task = asyncio.create_task(self.broker.run())
        while not self.broker.connected:
            await asyncio.sleep(.01)
        return self

    async def __aexit__(self, *_):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.server.close()

    def emit(self, kind, data):
        self.log.append(str(data))

    async def serve(self, ws):
        async for raw in ws:
            m = json.loads(raw)
            if m["Operation"] == "PING":
                await ws.send(json.dumps({"Message": "PONG", "IsError": False}))
                continue
            self.got.append(m["PublishCommands"][0]["Body"])
            ok = {"Message": "Publish successful.", "IsError": False, "OriginalCommand": raw}
            if self.reply == "ok":
                await ws.send(json.dumps(ok))
            elif self.reply == "error":
                await ws.send(json.dumps({"Message": "no", "IsError": True, "OriginalCommand": raw}))
            elif self.reply == "late":
                await asyncio.sleep(.8)
                await ws.send(json.dumps(ok))
            elif self.reply == "other":
                m["PublishCommands"][0]["Body"]["m"] = "e"
                await ws.send(json.dumps({**ok, "OriginalCommand": json.dumps(m)}))
            elif self.reply == "bare":
                await ws.send(json.dumps({"Message": "Publish successful.", "IsError": False}))
            elif self.reply == "drop":
                await ws.close()

    def param(self, name, value):
        self.core.on_message(PREFIX + name, value)

    async def press(self, button, strength=.15, wait=.9):
        if strength is not None:
            self.param(P + "Intensity", strength)
        self.param(P + button, True)
        await asyncio.sleep(.02)
        self.param(P + button, False)
        await asyncio.sleep(wait)


def run(test):
    async def go():
        async with Rig() as rig:
            await test(rig)
    asyncio.run(go())


@pytest.mark.parametrize("button,code,strength", [("Shock", "s", 15), ("Vibrate", "v", 15), ("Beep", "b", 0)])
def test_press_sends_one_command_and_then_success(button, code, strength):
    async def t(r):
        await r.press(button)
        assert [(b["id"], b["m"], b["i"], b["d"]) for b in r.got] == [(101, code, strength, 100)]
        assert r.sent == [(P + "Success", True), (P + "Success", False)]
    run(t)


@pytest.mark.parametrize("reply", ["error", "silent", "late", "other", "bare", "drop"])
def test_no_success_without_the_right_reply(reply):
    async def t(r):
        r.reply = reply
        await r.press("Shock", wait=1.1)
        assert len(r.got) == 1 and r.sent == []
        assert any("NOT confirmed" in x for x in r.log)
    run(t)


def test_works_again_after_a_missing_reply():
    async def t(r):
        r.reply = "silent"
        await r.press("Shock")
        r.reply = "ok"
        await r.press("Shock")
        assert len(r.got) == 2 and len(r.sent) == 2
    run(t)


def test_strength_is_the_number_on_the_remote_up_to_the_maximum():
    async def t(r):
        r.settings.zap_max = 50
        for value, real in ((.4, 40), (.01, 1), (.29, 29), (.9, 50)):
            await r.press("Shock", value, .8)
            assert r.got[-1]["i"] == real
        await r.press("Vibrate", .9, .8)
        assert r.got[-1]["i"] == 90
    run(t)


@pytest.mark.parametrize("value", [None, float("nan"), 1.5, -1.0, "x"])
def test_unknown_or_impossible_strength_never_zaps(value):
    async def t(r):
        r.core.strength = None
        r.vrchat_value = value
        await r.press("Shock", None)
        assert r.got == [] and r.sent == []
    run(t)


def test_strength_is_asked_from_vrchat_when_started_late():
    async def t(r):
        r.vrchat_value = .12
        await r.press("Shock", None)
        assert r.got[0]["i"] == 12
    run(t)


def test_maximum_zero_sends_nothing():
    async def t(r):
        r.settings.zap_max = 0
        await r.press("Shock")
        assert r.got == []
    run(t)


def test_only_ticked_shockers_and_none_ticked_is_said():
    async def t(r):
        r.settings.shockers[1].on = True
        await r.press("Beep")
        assert sorted(b["id"] for b in r.got) == [101, 102] and len(r.sent) == 2
        r.got.clear()
        for s in r.settings.shockers:
            s.on = False
        await r.press("Beep")
        assert r.got == [] and any("no shocker is ticked" in x for x in r.log)
    run(t)


def test_holding_and_repeated_messages_fire_once_and_busy_is_ignored():
    async def t(r):
        r.settings.zap_s = .6
        r.param(P + "Intensity", .1)
        for _ in range(5):
            r.param(P + "Shock", True)
        await asyncio.sleep(.05)
        r.param(P + "Vibrate", True)
        await asyncio.sleep(.5)
        assert len(r.got) == 1
    run(t)


def test_stop_cuts_and_blocks():
    async def t(r):
        r.reply = "late"
        r.broker.ACK_TIMEOUT = 2
        r.param(P + "Intensity", .1)
        r.param(P + "Shock", True)
        await asyncio.sleep(.1)
        r.core.stopped = True
        await r.core.stop("test")
        r.reply = "ok"
        await asyncio.sleep(1.2)
        assert [b["m"] for b in r.got] == ["s", "e", "e"] and r.sent == []
        await r.press("Shock")
        assert len(r.got) == 3
    run(t)


@pytest.mark.parametrize("name,value", [("SHOCK/PiShockRemoteActivated", False), ("SHOCK/ManualLock", True)])
def test_switching_off_on_the_avatar_cuts_a_running_zap(name, value):
    async def t(r):
        r.param(name, value)
        await asyncio.sleep(.05)
        assert r.got == []          # nothing runs, nothing to stop
        r.settings.zap_s = 5
        await r.press("Shock", wait=.1)
        r.param(name, value)
        await asyncio.sleep(.1)
        assert [b["m"] for b in r.got] == ["s", "e", "e"]
    run(t)


def test_other_program_answering_is_noticed_and_own_echo_is_not():
    async def t(r):
        await r.press("Beep", wait=.05)
        r.param(P + "Success", True)
        assert not any("WARNING" in x for x in r.log)
        r.core._own_success = -1e9
        r.param(P + "Success", True)
        assert any("WARNING" in x for x in r.log)
    run(t)


def test_key_is_never_logged():
    async def t(r):
        r.reply = "drop"
        await r.press("Shock")
        assert not any("secret-key" in x for x in r.log)
    run(t)


def test_success_lasts_as_long_as_the_command_and_ends_with_a_stop():
    async def t(r):
        r.settings.zap_s = 1.2
        await r.press("Shock", wait=.9)
        assert r.sent == [(P + "Success", True)]
        await asyncio.sleep(.6)
        assert r.sent == [(P + "Success", True), (P + "Success", False)]
        await asyncio.sleep(.3)
        r.sent.clear()
        r.settings.zap_s = 5
        await r.press("Shock", wait=.2)
        await r.core.stop("test")
        await asyncio.sleep(.2)
        assert r.sent == [(P + "Success", True), (P + "Success", False)]
    run(t)


def test_success_is_off_before_the_next_command_can_start():
    async def t(r):
        await r.press("Beep", wait=.45)
        assert r.sent[-1] == (P + "Success", False)
        await r.press("Beep", wait=.1)
        assert len(r.got) == 1
        await asyncio.sleep(.2)
        await r.press("Beep", wait=.1)
        assert len(r.got) == 2
    run(t)


def test_test_beep_does_not_start_particles():
    async def t(r):
        assert await r.core.fire("beep", r.settings.shockers[1])
        assert r.got[0]["id"] == 102 and r.sent == []
    run(t)


# ---- settings
def test_settings_round_trip_and_damage():
    s = Settings(username="d", zap_max=33, shockers=[Shocker(1, 2, "Leg", on=True)])
    s.save()
    t = Settings.load()
    assert t == s
    t.merge([Shocker(1, 2, "New name", paused=True), Shocker(1, 3)])
    assert t.shockers[0].on and t.shockers[0].name == "New name" and t.shockers[0].paused and not t.shockers[1].on
    path = folder() / "settings.json"
    path.write_text(path.read_text().replace("33", "3300"))
    assert Settings.load().zap_max == 20
    with pytest.raises(ValueError):
        s.set("zap_max", "nan")


# ---- the VRChat side over real UDP and HTTP
def test_osc_and_oscquery():
    heard, log = [], []
    game = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    game.bind(("127.0.0.1", 0))
    game.settimeout(2)

    class Game(BaseHTTPRequestHandler):
        def do_GET(self):
            body = {"OSC_PORT": game.getsockname()[1]} if "HOST_INFO" in self.path else \
                {"VALUE": [.25]} if self.path == "/avatar/parameters/VRCOSC/PiShock/Intensity" else {}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *_):
            pass
    web = HTTPServer(("127.0.0.1", 0), Game)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    v = VRChat(lambda a, x: heard.append((a, x)), lambda k, d: log.append(d))
    try:
        v.start()
        for _ in range(100):
            if v._http:
                break
            time.sleep(.02)
        base = f"http://127.0.0.1:{v._http.server_port}"
        assert json.load(urlopen(base + "/?HOST_INFO"))["OSC_PORT"] == v.port
        assert json.load(urlopen(base + "/"))["CONTENTS"]["avatar"]["CONTENTS"]["change"]["FULL_PATH"] == "/avatar/change"
        info = type("Info", (), {"port": web.server_port})
        v._check(type("Z", (), {"get_service_info": lambda *_: info})(), "", "VRChat-Client-1")
        assert v.read(P + "Intensity") == .25
        v.send(P + "Success", True)
        assert osc.decode(game.recv(1000)) == [("/avatar/parameters/VRCOSC/PiShock/Success", [True])]
        game.sendto(b"rubbish", ("127.0.0.1", v.port))
        game.sendto(osc.encode_message("/avatar/parameters/VRCOSC/PiShock/Shock", True), ("127.0.0.1", v.port))
        time.sleep(.2)
        assert heard == [("/avatar/parameters/VRCOSC/PiShock/Shock", True)]
    finally:
        v.close()
        web.shutdown()


def test_icon():
    import struct
    import sys
    import pytest
    pytest.importorskip("tkinter")
    from bridge.app import ICON, set_icon
    data = ICON.read_bytes()
    _, kind, count = struct.unpack("<HHH", data[:6])
    assert kind == 1 and {16, 32, 48} <= {data[6 + 16 * i] for i in range(count)}
    if sys.platform == "win32":
        import tkinter as tk
        root = tk.Tk()
        set_icon(root)
        root.destroy()
