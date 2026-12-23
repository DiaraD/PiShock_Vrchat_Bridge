"""The VRChat side: avatar parameters in and out over OSC.

VRChat finds the bridge by itself (OSCQuery), so it runs next to VRCOSC and face tracking
without a router and without fighting over port 9001.
"""
from __future__ import annotations
import json
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote
from urllib.request import ProxyHandler, build_opener
from . import osc

PREFIX = "/avatar/parameters/"
_open = build_opener(ProxyHandler({})).open     # local only: never through a proxy


class VRChat:
    def __init__(self, on_message, emit, port: int = 0):
        """on_message(address, value) is called from the receiving thread."""
        self.on_message, self.emit = on_message, emit
        self.target = ("127.0.0.1", 9000)
        self.query_port: int | None = None
        self.name = "PiShock-VRChat-Bridge-" + secrets.token_hex(2).upper()
        self._out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._in = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._in.bind(("127.0.0.1", port))
        self.port = self._in.getsockname()[1]
        self._zeroconf = self._http = None
        self._closed = False

    def start(self) -> None:
        threading.Thread(target=self._receive, daemon=True).start()
        threading.Thread(target=self._announce, daemon=True).start()

    def close(self) -> None:
        self._closed = True
        for step in (self._in.close, self._out.close,
                     self._http.shutdown if self._http else None, self._zeroconf.close if self._zeroconf else None):
            try:
                step and step()
            except Exception:
                pass

    def send(self, name: str, value) -> None:
        self._out.sendto(osc.encode_message(PREFIX + name, value), self.target)

    def read(self, name: str):
        """The value VRChat has right now, or None. Used when the bridge was started after VRChat."""
        if self.query_port is None:
            return None
        try:
            with _open(f"http://127.0.0.1:{self.query_port}{PREFIX}{quote(name)}", timeout=1) as r:
                return json.loads(r.read(100_000))["VALUE"][0]
        except Exception:
            return None

    def _receive(self) -> None:
        while not self._closed:
            try:
                packet = self._in.recv(65536)
            except OSError:
                if self._closed:
                    return
                continue
            try:
                for address, args in osc.decode(packet):
                    if args:
                        self.on_message(address, args[0])
            except osc.OSCError:
                pass

    # ---- OSCQuery
    def _nodes(self) -> dict:
        change = {"FULL_PATH": "/avatar/change", "ACCESS": 2, "TYPE": "s"}
        avatar = {"FULL_PATH": "/avatar", "ACCESS": 0, "CONTENTS": {"change": change}}
        return {"/": {"FULL_PATH": "/", "ACCESS": 0, "CONTENTS": {"avatar": avatar}},
                "/avatar": avatar, "/avatar/change": change}

    def _announce(self) -> None:
        try:
            link = self

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    path, _, query = self.path.partition("?")
                    if "HOST_INFO" in query:
                        body = {"NAME": link.name, "OSC_IP": "127.0.0.1", "OSC_PORT": link.port, "OSC_TRANSPORT": "UDP",
                                "EXTENSIONS": {"ACCESS": True, "CLIPMODE": False, "RANGE": True, "TYPE": True, "VALUE": True}}
                    else:
                        body = link._nodes().get(path)
                    data = json.dumps(body).encode()
                    self.send_response(200 if body else 404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

                def log_message(self, *_):
                    pass

            self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=self._http.serve_forever, daemon=True).start()
            from zeroconf import ServiceBrowser, ServiceInfo, Zeroconf
            self._zeroconf = z = Zeroconf()
            for kind, port in (("_oscjson._tcp.local.", self._http.server_port), ("_osc._udp.local.", self.port)):
                z.register_service(ServiceInfo(kind, f"{self.name}.{kind}", port, properties={"txtvers": "1"},
                                               server=f"{self.name}.local.", parsed_addresses=["127.0.0.1"]))
            ServiceBrowser(z, "_oscjson._tcp.local.", handlers=[self._found])
        except Exception as exc:
            if not self._closed:
                self.emit("log", f"VRChat can't find the bridge by itself ({type(exc).__name__}). "
                                 "Set the OSC port to 9001 and restart the bridge")

    def _found(self, zeroconf, service_type, name, state_change) -> None:
        if not name.startswith("VRChat-Client") or "Removed" in str(state_change):
            return
        threading.Thread(target=self._check, args=(zeroconf, service_type, name), daemon=True).start()

    def _check(self, zeroconf, service_type, name) -> None:
        try:
            info = zeroconf.get_service_info(service_type, name, 3000)
            with _open(f"http://127.0.0.1:{info.port}/?HOST_INFO", timeout=2) as r:     # fails for another PC
                host = json.loads(r.read(100_000))
            self.query_port, self.target = info.port, ("127.0.0.1", int(host.get("OSC_PORT") or 9000))
            self.emit("log", "VRChat found")
        except Exception:
            pass
