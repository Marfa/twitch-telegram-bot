# Audio watch agent (Windows)

Tray/window app for the bot feature **Other → Audio watch**. Reads mixer meters only. Does not send raw audio. Does not store a Twitch token.

## Requirements

- Windows
- Python 3.11+ (stdlib only: tkinter, urllib)
- OBS Studio 28+ with WebSocket on `127.0.0.1:4455`, **or** Streamlabs Desktop Remote Control on `127.0.0.1:59650`

## Run

Download the agent zip from **Other → Audio watch** in the bot, extract it to a folder such as `C:\TwitchAudioWatch`, then:

```bat
python run.py
```

From a repository checkout:

```bat
python agent\audio_watch\run.py
```

Paste the pairing code from the bot. The agent UI follows the language set in the bot after pairing. Enable OBS WebSocket (and password if set). In Streamlabs Desktop: Settings → Remote Control (Russian UI: **Настройки → Мобильные устройства**), enable **Allow third party connections**, and copy the API token.

Default sources: microphone = WASAPI input / Aux, game = WASAPI output / Desktop. Pick the mixer sources from the dropdowns if a mixer (GoXLR, Voicemeeter, Wave Link) uses other names.

Levels and the local problem status update even when you are not live, so you can check the balance offline. A problem is reported after about 1 minute of imbalance. Telegram alerts are sent only while the streaming app is live and are deleted when the stream ends.

OBS is the reliable meter path (`InputVolumeMeters`). Streamlabs Remote Control is JSON-RPC over SockJS. Current Streamlabs builds do not deliver mixer meter events to that API, so the agent reads the Windows peak of each WASAPI mic/desktop device and applies the Streamlabs mute and fader. Pick those mixer sources (not a browser or game-capture source) as microphone and game.

A signed `.exe` is not built in this version; ship the folder with the repo.
