<img src="docs/icon.png" width="96" align="right" alt="">

# PiShock VRChat Bridge

**Control real shockers through VRChat.** A small Windows program between VRChat and [PiShock](https://pishock.com) or [OpenShock](https://openshock.org). The avatar asks for a zap, a vibration or a beep, the bridge sends it to your shocker and tells the avatar when the server has confirmed it.

![The way of a zap: touch, avatar, bridge, server, hub, shocker, and the confirmation back to the avatar](docs/how-it-works.png)

- **One shocker, chosen by you.** You tick it in the window. The avatar can't pick a wrong one.
- **Real replies.** The avatar only hears `Success` when the server has confirmed exactly this command. Nothing is sent twice.
- **Fast.** The bridge itself adds about 1 ms (median, measured on one PC). Internet and server come on top; the log shows the whole time of every command.
- **Your limits.** Maximum strength and seconds are set in the window. The avatar can't go above them.
- **Runs next to other OSC programs.** VRChat finds it by itself through OSCQuery, no router and no port to set up.
- **STOP** cuts what is running and blocks everything until you click it again.

## Safety
- Only for adults who agreed to it. Read the safety advice of PiShock or OpenShock first.
- Never wear a shocker on the neck, the chest or near the heart, whatever your avatar wears.
- Anyone who can touch the remote on your avatar can trigger it. Start with a low maximum and with the shocker off your body.
- Don't rely on STOP alone: it needs the internet and the server. Keep the shocker easy to take off.

## Start
1. Download the program: on GitHub under **Releases**, or build it yourself (below).
2. If you use VRCOSC, **switch its PiShock module off**, or every press fires twice.
3. Fill in the account you have and press **Connect**:
   - PiShock: username and API key.
   - OpenShock (new, not yet tried with a real OpenShock device, reports are welcome): an API token from openshock.app with the permission `shockers.use`. Leave its minimum strength at 0: a token with a minimum makes OpenShock raise weaker commands, so the bridge does not send those.
4. Tick your shocker. **Test beep** shows which one it is.
5. In VRChat: Action Menu > Options > OSC > Enabled.

Key and token are encrypted for your Windows account and never written to the log. You can use both services at the same time.

Own OpenShock server: set `openshock_url` in `%APPDATA%\PiShockVRChatBridge\settings.json`. OpenShock takes nothing shorter than 0.3 seconds, shorter settings are sent as 0.3.

## For avatar creators
| Parameter | Type | Direction | Meaning |
|---|---|---|---|
| `VRCOSC/PiShock/Shock` | bool | avatar to bridge | on = one zap |
| `VRCOSC/PiShock/Vibrate` | bool | avatar to bridge | on = one vibration |
| `VRCOSC/PiShock/Beep` | bool | avatar to bridge | on = one beep |
| `VRCOSC/PiShock/Intensity` | float | avatar to bridge | strength, 0.40 = 40 %, cut off at the maximum in the window |
| `VRCOSC/PiShock/Success` | bool | bridge to avatar | on while a confirmed command runs, off when it ends or is stopped |

The names are the ones of the PiShock module in VRCOSC, so avatars made for it work here too. `Group` and `Duration` are ignored.

- Hold the button parameter until `Success` arrives, then switch it off.
- The bridge answers within 4 seconds or not at all. Give up after 5 seconds, so that the avatar never gets stuck.
- Optional: `SHOCK/PiShockRemoteActivated` off or `SHOCK/ManualLock` on cuts a running command.
- The server's reply does not prove that the shocker itself got the command.

## If VRChat stays on "waiting"
- After uploading an avatar with new parameters: Action Menu > Options > OSC > Reset Config.
- Still nothing: set `"listen_port": 9001` in `%APPDATA%\PiShockVRChatBridge\settings.json` and restart the bridge. Only one program can use that port.

## Build it yourself
Install Python 3.11 or newer and run `build_windows.bat`. It runs the tests and makes `dist\PiShock-VRChat-Bridge.exe`. Without building: `pip install -r requirements.txt`, then `python main.py`.

## License
MIT, see [LICENSE](LICENSE). Other people's work in the .exe is listed in [licenses](licenses/README.md).

Not made by or connected to PiShock, OpenShock or VRChat.
