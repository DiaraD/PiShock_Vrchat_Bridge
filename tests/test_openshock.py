"""OpenShock against a fake server that answers like the published server code (github.com/OpenShock/API)."""
import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import pytest
from bridge.core import PREFIX, Core, P
from bridge.openshock import OpenShock, _radio
from bridge.pishock import PiShockError
from bridge.settings import Settings, Shocker, folder

HUB, LEG, ARM = ("0190a000-0000-7000-8000-00000000000%d" % n for n in (1, 2, 3))


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.got, self.status, self.wait, self.hang_up, self.connections = [], 200, 0, False, set()
        self.token = {"name": "t", "permissions": ["shockers.use"], "shockerControl": {
            "paused": False, "intensity": {"min": 0, "max": 100, "mode": "Clamp"},
            "duration": {"min": 300, "max": 65535, "mode": "Clamp"}}}
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                server.connections.add(self.client_address)
                if self.headers.get("OpenShockToken") != "secret-token" or not self.headers.get("User-Agent"):
                    return self.answer(401, {"title": "secret-token is wrong"})
                one = {"id": LEG, "name": "Leg", "rfId": 5, "model": "CaiXianlin", "isPaused": False}
                self.answer(200, {
                    "/2/tokens/self": server.token,
                    "/1/shockers/own": {"message": "", "data": [{"id": HUB, "name": "Hub", "shockers": [one]}]},
                    "/1/shockers/shared": {"message": "", "data": [{"id": HUB, "name": "Friend", "devices": [
                        {"id": HUB, "name": "Hub", "shockers": [{"id": ARM, "name": "Arm", "isPaused": True}]}]}]},
                }[self.path])

            def do_POST(self):
                server.connections.add(self.client_address)
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert self.path == "/2/shockers/control" and self.headers["Content-Type"] == "application/json"
                server.got += body["shocks"]
                status, wait = server.status, server.wait
                if server.hang_up:
                    self.close_connection = True
                    return
                time.sleep(wait)
                self.answer(status, {"message": "Successfully sent control messages", "data": None})

            def log_message(self, *_):
                pass
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Rig:
    async def __aenter__(self):
        self.server, self.log, self.sent = Server(), [], []
        self.settings = Settings(shockers=[Shocker(HUB, LEG, "Leg", on=True, service="openshock")], zap_s=.5, vibrate_s=.5, beep_s=.5)
        self.core = Core(self.settings, lambda n, v: self.sent.append((n, v)), lambda n: None, lambda k, d: self.log.append(str(d)))
        self.core.MIN_GAP = 0
        self.link = self.core.services["openshock"] = OpenShock("secret-token", lambda k, d: self.log.append(str(d)),
                                                                f"http://127.0.0.1:{self.server.server_port}")
        self.link.ACK_TIMEOUT = .6
        self.prepare()
        self.task = asyncio.create_task(self.link.run())
        for _ in range(100):
            if self.link.connected:
                break
            await asyncio.sleep(.01)
        return self

    def prepare(self):
        pass

    async def __aexit__(self, *_):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.server.shutdown()

    async def press(self, button="Shock", strength=.15, wait=1.0):
        self.core.on_message(PREFIX + P + "Intensity", strength)
        self.core.on_message(PREFIX + P + button, True)
        await asyncio.sleep(.02)
        self.core.on_message(PREFIX + P + button, False)
        await asyncio.sleep(wait)


def run(test):
    async def go():
        async with Rig() as r:
            await test(r)
    asyncio.run(go())


@pytest.mark.parametrize("button,kind,strength", [("Shock", "Shock", 15), ("Vibrate", "Vibrate", 15), ("Beep", "Sound", 0)])
def test_press_sends_one_command_and_then_success(button, kind, strength):
    async def t(r):
        await r.press(button)
        assert r.server.got == [{"id": LEG, "type": kind, "intensity": strength, "duration": 500, "exclusive": True}]
        assert r.sent == [(P + "Success", True), (P + "Success", False)]
        assert any("Leg: confirmed in " in x and x.endswith(" ms") for x in r.log)
    run(t)


@pytest.mark.parametrize("status", [401, 403, 404, 412, 429, 500])
def test_refused_is_not_success(status):
    async def t(r):
        r.server.status = status
        await r.press()
        assert len(r.server.got) == 1 and r.sent == [] and any("NOT confirmed" in x for x in r.log)
    run(t)


def test_lost_or_late_reply_is_not_success_and_never_sent_twice():
    async def t(r):
        r.server.hang_up = True
        await r.press()
        assert len(r.server.got) == 1 and r.sent == []
        r.server.hang_up, r.server.wait = False, 1
        await r.press(wait=1.3)
        assert len(r.server.got) == 2 and r.sent == []
        r.server.wait = 0
        await r.press()
        assert len(r.server.got) == 3 and len(r.sent) == 2
    run(t)


def test_maximum_of_the_bridge_and_shortest_time():
    async def t(r):
        r.settings.zap_max, r.settings.zap_s = 20, .1
        await r.press(strength=.9)
        assert (r.server.got[0]["intensity"], r.server.got[0]["duration"]) == (20, 300)
    run(t)


def test_token_with_a_minimum_never_makes_it_stronger():
    async def t(r):
        r.server.token["shockerControl"]["intensity"]["min"] = 30
        await r.link.check()
        await r.press(strength=.15)
        assert r.server.got == [] and r.sent == [] and any("would raise it to 30 %" in x for x in r.log)
        r.server.token["shockerControl"]["intensity"]["min"] = 0
        r.server.token["shockerControl"]["duration"]["min"] = 5000
        await r.link.check()
        await r.press()
        assert r.server.got == [] and any("would stretch it to 5 s" in x for x in r.log)
    run(t)


@pytest.mark.parametrize("change,text", [({"permissions": []}, "shockers.use"), ({"shockerControl": {"paused": True}}, "paused")])
def test_useless_token_does_not_connect(change, text):
    async def t(r):
        r.server.token.update(change)
        with pytest.raises(PiShockError, match=text):
            await r.link.check()
    run(t)


def test_stop_reaches_it_while_a_command_still_waits():
    async def t(r):
        r.server.wait = .5
        await r.press(wait=.05)
        r.server.wait = 0
        await r.core.stop("test")
        assert [x["type"] for x in r.server.got] == ["Shock", "Stop"] and any("STOP (test): sent" in x for x in r.log)
        await asyncio.sleep(.7)
        assert r.sent == []
    run(t)


def test_connection_is_kept_and_a_closed_one_is_replaced():
    async def t(r):
        for _ in range(3):
            await r.press(wait=.9)
        assert len(r.server.connections) == 1
        r.link._idle[0].sock.shutdown(2)
        await r.press()
        assert len(r.server.got) == 4 and len(r.sent) == 8
    run(t)


def test_list_with_own_and_shared_shockers_and_settings_file():
    async def t(r):
        found = await r.link.shockers()
        assert [(s.shocker_id, s.name, s.paused, s.service) for s in found] == [(LEG, "Leg", False, "openshock"), (ARM, "Arm", True, "openshock")]
        r.settings.shockers.insert(0, Shocker(11, 101, "Old", on=True))
        r.settings.merge(found)
        r.settings.save()
        assert Settings.load() == r.settings and [s.on for s in r.settings.shockers] == [True, True, False]
    run(t)


def test_both_services_at_once_and_one_missing():
    async def t(r):
        r.settings.shockers.append(Shocker(11, 101, "PiLeg", on=True))
        await r.press()
        assert len(r.server.got) == 1 and len(r.sent) == 2 and any("PiShock is not connected, NOT sent there" in x for x in r.log)
    run(t)


def test_old_settings_file_still_works():
    folder().mkdir(parents=True, exist_ok=True)
    (folder() / "settings.json").write_text(json.dumps({"username": "d", "user_id": 7, "zap_max": 12, "shockers": [
        {"client_id": 1, "shocker_id": 2, "name": "Leg", "paused": False, "on": True}]}))
    s = Settings.load()
    assert s.zap_max == 12 and s.shockers == [Shocker(1, 2, "Leg", on=True)] and s.shockers[0].uid == "1:2"


def test_token_is_never_logged_and_the_address_must_be_encrypted():
    async def t(r):
        r.link._token = "wrong"
        with pytest.raises(PiShockError) as e:
            await r.link.check()
        assert "secret" not in str(e.value) and not any("secret-token" in x for x in r.log)
    run(t)
    with pytest.raises(PiShockError):
        OpenShock("x", print, "http://example.org")


def test_number_and_model_for_usb_come_with_own_shockers_only():
    async def t(r):
        own, shared = await r.link.shockers()
        assert (own.rf_id, own.model) == (5, "caixianlin") and (shared.rf_id, shared.model) == (None, "")
    run(t)


@pytest.mark.parametrize("says,knows", [("CaiXianlin", "caixianlin"), ("PetTrainer", "petrainer"), ("Petrainer998DR", "petrainer998dr"),
                                        ("WellturnT330", "wellturnt330"), ('x","id":1', ""), (None, "")])
def test_models_are_named_as_the_hub_wants_them(says, knows):
    assert _radio({"rfId": 5, "model": says}).get("model", "") == knows
    assert _radio({"model": says}) == {} == _radio({"rfId": 99999, "model": says})


def test_a_pause_is_fetched_while_usb_is_used():
    got = []

    class Watching(Rig):
        def prepare(self):
            self.link.on_shockers, self.link.watch, self.link.CHECK_EVERY = got.append, lambda: True, .1

    async def go():
        async with Watching():
            await asyncio.sleep(.5)
    asyncio.run(go())
    assert len(got) > 1 and got[0][0].name == "Leg"
