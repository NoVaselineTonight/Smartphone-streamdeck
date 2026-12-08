# Smartphone streamdeck

Turns an Android phone on a USB cable into a touch-screen companion for a Windows PC.

- Macros, per-app volume mixer with app icons, Steam game launcher, text snippets
- CPU / GPU / RAM load with graphs, frame rate while a Steam game runs (needs PresentMon Console)
- Claude usage limits and open Claude sessions
- Discord call (who is in it, who is talking), open channel, notifications
- Windows notifications as an overlay, today's calendar from iCal addresses
- The phone wakes with the PC and sleeps when the PC is off

## Run

1. Install Python 3.13 and `pip install pycaw psutil icalendar recurring-ical-events websocket-client pillow`.
2. Install Android platform-tools (adb) and turn on USB debugging on the phone.
3. Copy `config.example.json` to `config.json`.
4. `pythonw server.py`, or run `install-autostart.ps1` once to start it with Windows.

The server listens on 127.0.0.1 only; the phone reaches it through `adb reverse`.
Settings (snippets, macros, games, calendar addresses): http://localhost:8765/settings

`config.json`, `snippets.json` and `discord_token.json` hold private data and are not in the repository.
