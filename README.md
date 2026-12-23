# PiShock VRChat Bridge

A small Windows program between VRChat and PiShock. The avatar asks for a zap, a vibration or a beep, the bridge sends it to your shocker and tells the avatar when the PiShock server has confirmed it.

- **One shocker, chosen by you.** You tick it in the window. The avatar can't pick a wrong one.
- **Real replies.** The avatar only hears `Success` when the PiShock server has confirmed exactly this command. Nothing is sent twice.
- **Your limits.** Maximum strength and seconds are set in the window. The avatar can't go above them.
- **Runs next to other OSC programs.** VRChat finds it by itself through OSCQuery, no router and no port to set up.
- **STOP** cuts what is running and blocks everything until you click it again.

## Safety
- Only for adults who agreed to it. Read the safety advice of PiShock first.
- Never wear a shocker on the neck, the chest or near the heart, whatever your avatar wears.
- Anyone who can touch the remote on your avatar can trigger it. Start with a low maximum and with the shocker off your body.
- Don't rely on STOP alone: it needs the internet and the PiShock server. Keep the shocker easy to take off.

## Start
1. Download the program: on GitHub under **Releases**, or build it yourself (below).
2. If you use VRCOSC, **switch its PiShock module off**, or every press fires twice.
3. Enter your PiShock username and API key and press **Connect**.
4. Tick your shocker. **Test beep** shows which one it is.
5. In VRChat: Action Menu > Options > OSC > Enabled.

The key is encrypted for your Windows account and never written to the log.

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

Not made by or connected to PiShock or VRChat.
