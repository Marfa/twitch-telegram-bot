# Audio watch agent (Windows)

Tray/window app for the bot feature **Other → Audio watch**. Reads mixer meters only. Does not send raw audio. Does not store a Twitch token.

## Requirements

- Windows
- Python 3.11+ (stdlib only: tkinter, urllib)
- OBS Studio 28+ with WebSocket on `127.0.0.1:4455`, **or** Streamlabs Desktop Remote Control on `127.0.0.1:59650`

## Run

From the repository root:

```bat
python agent\audio_watch\run.py
```

Paste the pairing code from the bot. Enable OBS WebSocket (and password if set) or copy the Streamlabs Remote Control token.

Default sources: microphone = WASAPI input / Aux, game = WASAPI output / Desktop. Rename them in the window if a mixer (GoXLR, Voicemeeter, Wave Link) uses other names.

Watching runs only while the streaming app is live.

OBS is the reliable meter path (`InputVolumeMeters`). Streamlabs Remote Control is JSON-RPC over SockJS; the agent calls `subscribeVolmeter` on each audio source. If a Streamlabs build does not emit those events, pick OBS or wait until meters appear.

A signed `.exe` is not built in this version; ship the folder with the repo.
