"""The window, and the thread that does the work behind it."""
from __future__ import annotations
import asyncio
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from . import __version__, openshock, pishock, settings as store, usb
from .core import Core
from .settings import LIMITS, Settings, Shocker
from .vrchat import VRChat

BG, CARD, FIELD, LINE = "#121212", "#1e1e1e", "#2a2a2a", "#383838"
TEXT, MUTED, GOLD, GREEN, RED, AMBER = "#ededed", "#a8a8a8", "#f2d27e", "#5fd39a", "#ff6470", "#f0b64a"

ICON = Path(__file__).with_name("icon.ico")


def set_icon(root: tk.Tk) -> None:
    """The guy from the remote, for the window and the taskbar. Only Windows can read an .ico here."""
    if sys.platform == "win32":
        root.iconbitmap(default=str(ICON))


class Engine:
    """Owns the connections. Everything here runs in its own thread; the window calls do(...)."""
    def __init__(self, settings: Settings, emit):
        self.settings, self.emit = settings, emit
        self.loop = asyncio.new_event_loop()
        try:
            self.vrchat = VRChat(self._message, emit, settings.listen_port)
        except OSError:
            emit("log", f"Port {settings.listen_port} is used by another program. The bridge takes a free one")
            self.vrchat = VRChat(self._message, emit)
        self.core = Core(settings, self.vrchat.send, self.vrchat.read, emit)
        self.ways, self._usb_lock = {"pishock": usb.Ways(), "openshock": usb.Ways()}, asyncio.Lock()
        self._running: dict[str, asyncio.Task] = {}      # one per connection: pishock, openshock, usb
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()
        self.vrchat.start()

    def do(self, job):
        return asyncio.run_coroutine_threadsafe(job, self.loop)

    def _message(self, address, value) -> None:
        if not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.core.on_message, address, value)

    async def connect(self, username: str, key: str, extra: list[Shocker] = ()) -> None:
        """PiShock: log in, read the shocker list, then keep the connection open."""
        s, run = self.settings, self.loop.run_in_executor
        try:
            if username != s.username or not s.user_id:
                s.user_id = await run(None, pishock.find_user, username, key)
                s.username = username
            if extra:
                s.merge(list(extra))
            try:
                s.merge(await run(None, pishock.find_shockers, s.user_id, username, key))
            except pishock.PiShockError as exc:
                self.emit("log", f"{exc}. You can add a shocker by its IDs")
            s.save()
        except pishock.PiShockError as exc:
            self.emit("log", str(exc))
            return
        finally:
            self.emit("shockers", None)
        await self._drop("pishock")
        self._run("pishock", pishock.Broker(username, key, s.user_id, self.emit))

    async def use_usb(self, on: bool) -> None:
        """The hub on the cable, for both services. Works next to the internet and also without it."""
        async with self._usb_lock:      # two quick clicks must not open the port twice
            await self._drop("usb")
            hub = usb.Hub(self.settings, self.emit, self._usb_info) if on else None
            for name, ways in self.ways.items():
                ways.hub = hub
                if on:
                    self.core.services[name] = ways
            if on:
                self._running["usb"] = asyncio.create_task(hub.run())
            else:
                self.emit("usb", "off")

    def _usb_info(self, client_id: int, shockers: dict) -> None:
        if usb.take_over(self.settings, client_id, shockers):
            self.settings.save()
            self.emit("shockers", None)

    async def connect_openshock(self, token: str) -> None:
        try:
            service = openshock.OpenShock(token, self.emit, self.settings.openshock_url)
        except pishock.PiShockError as exc:
            self.emit("log", str(exc))
            return
        service.on_shockers, service.watch = self._openshock_list, self._openshock_on_usb
        await self._drop("openshock")
        self._run("openshock", service)
        try:
            self.settings.merge(await service.shockers())
            self.settings.save()
        except Exception as exc:
            self.emit("log", f"Could not read the OpenShock shocker list: {pishock.reason(exc)}")
        self.emit("shockers", None)

    def _openshock_on_usb(self) -> bool:
        hub = self.ways["openshock"].hub
        return hub is not None and hub.connected and hub.firmware == "openshock"

    def _openshock_list(self, found: list[Shocker]) -> None:
        paused = {s.uid: s.paused for s in self.settings.shockers}
        self.settings.merge(found)
        if paused != {s.uid: s.paused for s in self.settings.shockers}:
            self.settings.save()
            self.emit("shockers", None)

    def _run(self, name: str, connection) -> None:
        self.ways[name].net = connection
        self.core.services[name] = self.ways[name]
        self._running[name] = asyncio.create_task(connection.run())

    async def _drop(self, *names: str) -> None:
        for name in names or list(self._running):
            task = self._running.pop(name, None)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def close(self) -> None:
        try:
            self.do(self._drop()).result(3)
        except Exception:
            pass
        self.vrchat.close()
        self.loop.call_soon_threadsafe(self.loop.stop)


class Window:
    def __init__(self, root: tk.Tk):
        self.root, self.events = root, queue.Queue()
        self.settings = Settings.load()
        self.engine = Engine(self.settings, lambda kind, data: self.events.put((kind, data)))
        root.title(f"PiShock VRChat Bridge {__version__} - for PiShock and OpenShock")
        root.configure(bg=BG)
        try:
            set_icon(root)
        except tk.TclError:
            pass        # no icon is no reason not to start
        root.minsize(560, 760)
        self._style()
        self._build()
        self._show_shockers()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.engine.start()
        try:
            key = store.load_key()
        except Exception:
            key = ""
            self.log("The saved API key can't be read. Enter it again")
        if key and self.settings.username:
            self.engine.do(self.engine.connect(self.settings.username, key))
        try:
            token = store.load_key(file="openshock")
        except Exception:
            token = ""
            self.log("The saved OpenShock token can't be read. Enter it again")
        if token:
            self.engine.do(self.engine.connect_openshock(token))
        if self.settings.usb:
            self.engine.do(self.engine.use_usb(True))
        elif not token and not (key and self.settings.username):
            self.log("Fill in PiShock or OpenShock, whichever you have, then press Connect")
        self._tick()

    # ---- look
    def _style(self) -> None:
        st = ttk.Style(self.root)
        st.theme_use("clam")
        family = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
        self.font, self.bold, self.small = (family, 10), (family, 10, "bold"), (family, 9)
        st.configure(".", background=CARD, foreground=TEXT, font=self.font, bordercolor=LINE, lightcolor=LINE, darkcolor=LINE, focuscolor=GOLD)
        st.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT, padding=5)
        st.configure("TSpinbox", fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT, arrowcolor=TEXT, background=FIELD, padding=4)
        st.map("TSpinbox", fieldbackground=[("invalid", "#5a2228")])
        st.configure("TButton", background=FIELD, foreground=TEXT, padding=(10, 5), borderwidth=0)
        st.map("TButton", background=[("active", LINE)], foreground=[("disabled", MUTED)])
        st.configure("Gold.TButton", background=GOLD, foreground="#1b1608", font=self.bold)
        st.map("Gold.TButton", background=[("active", "#ffe29b")])
        st.configure("Stop.TButton", background=RED, foreground="#1a0508", font=(family, 13, "bold"), padding=(10, 9))
        st.map("Stop.TButton", background=[("active", "#ff8a93")])
        st.configure("TCheckbutton", background=CARD, foreground=TEXT, indicatorbackground=FIELD, indicatorforeground="#1b1608")
        st.map("TCheckbutton", background=[("active", CARD)], indicatorbackground=[("selected", GOLD)])
        st.configure("Vertical.TScrollbar", background=FIELD, troughcolor=CARD, arrowcolor=MUTED, borderwidth=0)

    def _card(self, title: str) -> tk.Frame:
        tk.Label(self.body, text=title, bg=BG, fg=MUTED, font=self.small, anchor="w").pack(fill="x", padx=16, pady=(10, 2))
        card = tk.Frame(self.body, bg=CARD, padx=12, pady=9)
        card.pack(fill="x", padx=12)
        return card

    def _label(self, parent, text="", **k) -> tk.Label:
        return tk.Label(parent, text=text, bg=k.pop("bg", CARD), fg=k.pop("fg", TEXT), font=k.pop("font", self.font), **k)

    def _build(self) -> None:
        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(fill="both", expand=True)
        top = tk.Frame(self.body, bg=BG)
        top.pack(fill="x", padx=16, pady=(12, 6))
        self.pi_label = self._label(top, bg=BG)
        self.os_label = self._label(top, bg=BG)
        self.vr_label = self._label(top, bg=BG)
        for column, label in enumerate((self.vr_label, self.pi_label, self.os_label)):
            label.grid(row=0, column=column, sticky="w", padx=(0, 16))
        self._status(self.pi_label, "PiShock", "not set up", MUTED)
        self._status(self.os_label, "OpenShock", "not set up", MUTED)
        self.stop_button = ttk.Button(self.body, text="STOP", style="Stop.TButton", command=self.stop)
        self.stop_button.pack(fill="x", padx=12, pady=(2, 0))

        c = self._card("Accounts: fill in the one you have, or both")
        c.columnconfigure(1, weight=1)
        self.user, self.key = tk.StringVar(value=self.settings.username), tk.StringVar()
        self._label(c, "PiShock username").grid(row=0, column=0, sticky="w", padx=(0, 10))
        ttk.Entry(c, textvariable=self.user).grid(row=0, column=1, sticky="ew", pady=2)
        self._label(c, "PiShock API key").grid(row=1, column=0, sticky="w")
        ttk.Entry(c, textvariable=self.key, show="•").grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Button(c, text="Connect", style="Gold.TButton", command=self.connect).grid(row=0, column=2, rowspan=2, sticky="ns", padx=(8, 0), pady=2)
        line = tk.Frame(c, bg=CARD)
        line.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        self.usb_on = tk.BooleanVar(value=self.settings.usb)
        ttk.Checkbutton(line, text="Use the hub on USB when it is plugged in", variable=self.usb_on, command=self.switch_usb).pack(side="left")
        self.usb_label = self._label(line, font=self.small)
        self.usb_label.pack(side="right")
        self.token = tk.StringVar()
        self._label(c, "OpenShock token").grid(row=4, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(c, textvariable=self.token, show="•").grid(row=4, column=1, sticky="ew", pady=(8, 0))
        ttk.Button(c, text="Connect", style="Gold.TButton", command=self.connect_openshock).grid(row=4, column=2, sticky="ew", padx=(8, 0), pady=(8, 0))
        if store.big_bridge_available() and not self.settings.username:
            ttk.Button(c, text="Use the login of the DG-LAB bridge", command=self.take_login).grid(row=3, column=0, columnspan=3, sticky="ew", pady=(6, 0))

        self.list_card = self._card("Shockers: ticked ones react to the avatar")

        c = self._card("Limits")
        self.fields: dict[str, tuple[tk.StringVar, ttk.Spinbox]] = {}
        for col, head in enumerate(("", "at most %", "seconds")):
            self._label(c, head, fg=MUTED, font=self.small).grid(row=0, column=col, sticky="w", padx=(0, 14))
        for row, (title, names) in enumerate((("Zap", ("zap_max", "zap_s")), ("Vibrate", ("vibrate_max", "vibrate_s")),
                                              ("Beep", (None, "beep_s"))), 1):
            self._label(c, title).grid(row=row, column=0, sticky="w", padx=(0, 26))
            for col, name in enumerate(names, 1):
                if name:
                    self._field(c, name).grid(row=row, column=col, sticky="w", pady=2, padx=(0, 14))
        self._label(c, "The strength comes from the remote: 40 there is 40 % here, never more than the maximum.",
                    fg=MUTED, font=self.small, wraplength=410, justify="left").grid(row=4, column=0, columnspan=4, sticky="w", pady=(6, 0))

        c = self._card("What happened")
        c.pack_configure(fill="both", expand=True, pady=(0, 12))
        self.text = tk.Text(c, height=8, bg=CARD, fg=TEXT, font=self.small, relief="flat", wrap="word", state="disabled", highlightthickness=0)
        bar = ttk.Scrollbar(c, command=self.text.yview)
        self.text.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("bad", foreground=AMBER)
        self.text.tag_configure("good", foreground=GREEN)

    def _field(self, parent, name: str) -> ttk.Spinbox:
        low, high = LIMITS[name]
        var = tk.StringVar(value=f"{getattr(self.settings, name):g}")
        box = ttk.Spinbox(parent, from_=low, to=high, increment=1 if name.endswith("_max") else 0.5, textvariable=var, width=7)
        self.fields[name] = var, box

        def changed(*_):
            try:
                self.settings.set(name, var.get())
                box.state(["!invalid"])
                self.settings.save()
            except ValueError:
                box.state(["invalid"])      # the last valid value stays in force

        def left(_):
            var.set(f"{getattr(self.settings, name):g}")
        var.trace_add("write", changed)
        box.bind("<FocusOut>", left)
        return box

    def _status(self, label, name: str, state: str, colour: str) -> None:
        label.configure(text=f"●  {name}: {state}", fg=colour)

    def _show_shockers(self) -> None:
        for w in self.list_card.winfo_children():
            w.destroy()
        self.list_card.columnconfigure(0, weight=1)
        for row, s in enumerate(self.settings.shockers):
            var = tk.BooleanVar(value=s.on)

            def tick(s=s, var=var):
                s.on = var.get()
                self.settings.save()
            box = ttk.Checkbutton(self.list_card, variable=var, command=tick,
                                  text=f"{s.name}  ({'PiShock ' + s.uid if s.service == 'pishock' else 'OpenShock'})" + ("  paused" if s.paused else ""))
            box.var = var
            box.grid(row=row, column=0, sticky="w", pady=1)
            ttk.Button(self.list_card, text="Test beep", command=lambda s=s: self.engine.do(self.engine.core.fire("beep", s))).grid(row=row, column=1, pady=1)
        if not self.settings.shockers:
            self._label(self.list_card, "None yet. They appear after Connect.", fg=MUTED).grid(row=0, column=0, sticky="w")
        add = tk.Frame(self.list_card, bg=CARD)
        add.grid(row=99, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        hub, shocker = tk.StringVar(), tk.StringVar()
        for title, var in (("PiShock by hand: hub ID", hub), ("shocker ID", shocker)):
            self._label(add, title, fg=MUTED, font=self.small).pack(side="left", padx=(0, 4))
            ttk.Entry(add, textvariable=var, width=7).pack(side="left", padx=(0, 8))

        def add_one():
            try:
                h, s = int(hub.get()), int(shocker.get())
                if h <= 0 or s <= 0:
                    raise ValueError
            except ValueError:
                self.log("The IDs are plain numbers, see pishock.com")
                return
            self.settings.merge([Shocker(h, s, f"Shocker {s}")])
            self.settings.save()
            self._show_shockers()
        ttk.Button(add, text="Add", command=add_one).pack(side="left")
        ttk.Button(add, text="Refresh", command=self.refresh).pack(side="right")

    # ---- actions
    def connect(self) -> None:
        user, key = self.user.get().strip(), self.key.get().strip()
        try:
            key = key or store.load_key()
        except Exception:
            key = ""
        if not user or not key:
            self.log("Username or API key is missing")
            return
        self._save_key(key)
        self.key.set("")
        self.engine.do(self.engine.connect(user, key))

    def connect_openshock(self) -> None:
        token = self.token.get().strip()
        try:
            if token:
                store.save_key(token, "openshock")
            else:
                token = store.load_key(file="openshock")
        except Exception as exc:
            self.log(f"The token is used now but could not be saved ({type(exc).__name__})" if token else "The OpenShock token is missing")
        self.token.set("")
        if token:
            self.engine.do(self.engine.connect_openshock(token))
        else:
            self.log("The OpenShock token is missing. Make one on openshock.app with the permission shockers.use")

    def switch_usb(self) -> None:
        self.settings.usb = self.usb_on.get()
        self.settings.save()
        self.engine.do(self.engine.use_usb(self.settings.usb))

    def refresh(self) -> None:
        """Read the lists again, only where something is set up."""
        ways = self.engine.ways
        if ways["openshock"].net is not None:
            self.connect_openshock()
        if self.settings.usb:
            self.engine.do(self.engine.use_usb(True))
        if ways["pishock"].net is not None or not (self.settings.usb or ways["openshock"].net is not None):
            self.connect()

    def _save_key(self, key: str) -> None:
        try:
            store.save_key(key)
        except Exception as exc:
            self.log(f"The key is used now but could not be saved ({type(exc).__name__})")

    def take_login(self) -> None:
        try:
            user, key, found = store.from_big_bridge()
            if not user or not key:
                raise ValueError
        except Exception:
            self.log("The login of the DG-LAB bridge can't be read. Enter it here instead")
            return
        self.user.set(user)
        self._save_key(key)
        self.engine.do(self.engine.connect(user, key, found))

    def stop(self) -> None:
        core = self.engine.core
        core.stopped = not core.stopped
        if core.stopped:
            self.engine.do(core.stop("button in the window"))
        else:
            self.log("Running again")
        self.stop_button.configure(text="Stopped. Click to run again" if core.stopped else "STOP",
                                   style="Gold.TButton" if core.stopped else "Stop.TButton")

    def log(self, line: str) -> None:
        tag = "good" if ": confirmed in " in line else "bad" if any(
            w in line for w in ("NOT", "not sent", "WARNING", "can't", "failed", "error", "paused")) else ""
        self.text.configure(state="normal")
        self.text.insert("end", time.strftime("%H:%M:%S  ") + line + "\n", tag)
        if int(self.text.index("end-1c").split(".")[0]) > 400:
            self.text.delete("1.0", "100.0")
        self.text.configure(state="disabled")
        self.text.see("end")

    def _tick(self) -> None:
        while True:
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.log(data)
            elif kind == "pishock":
                self._status(self.pi_label, "PiShock", data, GREEN if data == "connected" else RED)
            elif kind == "openshock":
                self._status(self.os_label, "OpenShock", data, GREEN if data == "connected" else RED)
            elif kind == "usb":
                self.usb_label.configure(text="" if data == "off" else f"●  {data}", fg={"connected": GREEN, "starting": AMBER}.get(data, RED))
            elif kind == "shockers":
                self._show_shockers()
        heard = time.monotonic() - self.engine.core.last_heard
        if heard < 60:
            self._status(self.vr_label, "VRChat", "connected", GREEN)
        else:
            self._status(self.vr_label, "VRChat", "found, quiet" if self.engine.vrchat.query_port else "waiting", AMBER)
        self._timer = self.root.after(150, self._tick)

    def close(self) -> None:
        self.root.after_cancel(self._timer)
        self.engine.close()
        self.root.destroy()


def main() -> None:
    import socket
    guard = socket.socket()     # two bridges would fire twice
    try:
        guard.bind(("127.0.0.1", 54877))
    except OSError:
        root = tk.Tk()
        root.withdraw()
        from tkinter import messagebox
        messagebox.showinfo("PiShock VRChat Bridge", "The bridge is already running.")
        return
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    Window(root)
    root.mainloop()
