# DeskTrack Windows Agent (apps only)

- **Chrome / My desk** — webcam, face, presence  
- **This agent** — which desktop app is focused  

## Install on employee PCs (no Python needed)

Employees should use **My desk → ⚡ 1-Click Connect All Tabs**.

That connector will:
1. Prefer **`DeskTrackAgent.exe`** from the server (no Python at all), or  
2. Auto-download a **portable Python runtime** into `%APPDATA%\\DeskTrackAgent\\runtime` (still no manual install / PATH)

### One-time: build the .exe (on your Windows machine)

```bat
cd agent
build_exe.bat
```

Copy `agent\\DeskTrackAgent.exe` onto the VPS next to `desktrack_agent.py`, then restart the server.

Website **Reset login** does not break the agent (server keeps a separate agent password).
