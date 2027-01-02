"""Settings and the API key. The key is encrypted for this Windows account and never logged."""
from __future__ import annotations
import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path


def folder(name: str = "PiShockVRChatBridge") -> Path:
    return Path(os.environ.get("APPDATA") or Path.home() / ".config") / name


@dataclass
class Shocker:
    client_id: int | str    # the hub. PiShock counts, OpenShock uses UUIDs
    shocker_id: int | str
    name: str = "Shocker"
    paused: bool = False
    on: bool = False        # ticked in the window
    service: str = "pishock"
    rf_id: int | None = None    # OpenShock: the number and model it has by radio, needed on USB. Only known for own ones
    model: str = ""

    @property
    def uid(self) -> str:
        return f"{self.client_id}:{self.shocker_id}" if self.service == "pishock" else str(self.shocker_id)


# name: (lowest, highest)
LIMITS = {"zap_max": (0, 100), "vibrate_max": (0, 100),
          "zap_s": (0.1, 15), "vibrate_s": (0.1, 15), "beep_s": (0.1, 15)}


def _shocker(x: dict) -> Shocker:
    service = str(x.get("service", "pishock"))
    kind = {"pishock": int, "openshock": lambda v: str(uuid.UUID(v))}[service]
    return Shocker(kind(x["client_id"]), kind(x["shocker_id"]), str(x.get("name", "Shocker")),
                   bool(x.get("paused")), bool(x.get("on")), service,
                   int(x["rf_id"]) if x.get("rf_id") is not None else None, str(x.get("model") or ""))


@dataclass
class Settings:
    username: str = ""
    user_id: int = 0
    zap_max: int = 20       # %: a hard limit, not a factor. 40 on the remote is 40 %, at most this.
    vibrate_max: int = 100
    zap_s: float = 1.0
    vibrate_s: float = 1.0
    beep_s: float = 1.0
    openshock_url: str = "https://api.openshock.app"      # change it for an own OpenShock server
    usb: bool = False       # use the hub on USB when it is plugged in
    usb_port: str = ""      # empty = it is found by itself, otherwise for example COM5
    usb_openshock_hub: str = ""     # only for people with several OpenShock hubs: the ID of the one on USB
    listen_port: int = 0    # 0 = VRChat finds the bridge by itself (OSCQuery)
    shockers: list[Shocker] = field(default_factory=list)

    def set(self, name: str, value) -> None:
        low, high = LIMITS[name]
        value = float(str(value).replace(",", "."))
        if not low <= value <= high:
            raise ValueError(f"must be {low} to {high}")
        setattr(self, name, round(value) if name.endswith("_max") else value)

    @property
    def ticked(self) -> list[Shocker]:
        return [s for s in self.shockers if s.on]

    @property
    def openshock_hub(self) -> str:
        """The OpenShock hub that is on USB. With several nobody can tell, so one has to be named."""
        hubs = {s.client_id for s in self.shockers if s.rf_id is not None}
        return self.usb_openshock_hub.lower() or (hubs.pop() if len(hubs) == 1 else "")

    def merge(self, found: list[Shocker]) -> None:
        """Take over names and paused states; keep the ticks and shockers added by hand."""
        first_time = not self.shockers
        old = {s.uid: s for s in self.shockers}
        for s in found:
            if s.uid in old:
                old[s.uid].name, old[s.uid].paused = s.name, s.paused
                if s.rf_id is not None:
                    old[s.uid].client_id, old[s.uid].rf_id, old[s.uid].model = s.client_id, s.rf_id, s.model
            else:
                old[s.uid] = s
        self.shockers = list(old.values())
        if first_time and len(self.shockers) == 1:
            self.shockers[0].on = True

    def save(self) -> None:
        path = folder() / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        os.replace(temp, path)

    @staticmethod
    def load() -> "Settings":
        s, path = Settings(), folder() / "settings.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            s.username, s.user_id = str(data.get("username", "")), int(data.get("user_id", 0))
            s.listen_port = int(data.get("listen_port", 0))
            s.usb, s.usb_port = data.get("usb") is True, str(data.get("usb_port") or "")
            s.usb_openshock_hub = str(data.get("usb_openshock_hub") or "")
            s.openshock_url = str(data.get("openshock_url") or s.openshock_url)
            s.shockers = [_shocker(x) for x in data.get("shockers", [])]
            for name in LIMITS:
                if name in data:
                    s.set(name, data[name])
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError, AttributeError):
            # Never guess a strength from a damaged file: keep it and start with the careful defaults.
            os.replace(path, path.with_suffix(".damaged.json"))
            s = Settings()
        return s


def _crypt(data: bytes, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("the API key can only be saved on Windows")
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_byte))]

    backing = ctypes.create_string_buffer(data, len(data))
    source, result = Blob(len(data), ctypes.cast(backing, ctypes.POINTER(ctypes.c_byte))), Blob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    call = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    call.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    call.restype = wintypes.BOOL
    if not call(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result)):
        raise OSError(ctypes.get_last_error(), "Windows could not protect the API key")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
        free(ctypes.cast(result.data, ctypes.c_void_p))


def save_key(key: str, file: str = "credential") -> None:
    path = folder() / f"{file}.dpapi"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_crypt(key.encode("utf-8"), False))


def load_key(app: str = "PiShockVRChatBridge", file: str = "credential") -> str:
    path = folder(app) / f"{file}.dpapi"
    return _crypt(path.read_bytes(), True).decode("utf-8") if path.exists() else ""


# ---- login of the big bridge (PiShock-DGLAB-Intiface-Bridge), only read when its button is pressed
BIG = "PiShockIntifaceBridge"


def big_bridge_available() -> bool:
    return (folder(BIG) / "credential.dpapi").exists() and (folder(BIG) / "settings.json").exists()


def from_big_bridge() -> tuple[str, str, list[Shocker]]:
    data = json.loads((folder(BIG) / "settings.json").read_text(encoding="utf-8"))
    found = [Shocker(int(x["client_id"]), int(x["shocker_id"]), str(x.get("name", "Shocker")))
             for x in data.get("devices", [])]
    return str(data.get("username", "")), load_key(BIG), found
