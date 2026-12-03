"""
DeskTrack Windows agent — apps only (split mode).

Browser (Chrome) = face / presence.
This agent = foreground desktop apps.

Uses /api/agent/login so website password resets do not break app tracking
(the server keeps a separate frozen agent password).
"""

from __future__ import annotations

import configparser
import ctypes
import os
import sys
import time
import urllib.request
from pathlib import Path

import requests

# PyInstaller one-file exe: data next to the .exe, not inside the temp unpack dir
if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.ini"
LOG_PATH = ROOT / "agent.log"
PID_PATH = ROOT / "desktrack_agent.pid"
AGENT_RAW_URL = (
    "https://raw.githubusercontent.com/ahl-official/employee-tracking/main/agent/desktrack_agent.py"
)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def kill_previous_instance() -> None:
    """Kill any previous agent instance recorded in the pidfile so we don't double-track."""
    if PID_PATH.is_file():
        try:
            old_pid = int(PID_PATH.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and old_pid > 0:
                import signal
                try:
                    os.kill(old_pid, signal.SIGTERM)
                except Exception:
                    pass
                if sys.platform == "win32":
                    import subprocess
                    subprocess.run(["taskkill", "/F", "/PID", str(old_pid)], capture_output=True)
                time.sleep(0.4)
        except Exception:
            pass


def save_pid() -> None:
    try:
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass


def handle_auto_config() -> None:
    """Read server_url, username, password from command-line arguments and save config.ini."""
    if len(sys.argv) > 3:
        server_url = sys.argv[1].strip().rstrip("/")
        username = sys.argv[2].strip()
        agent_password = sys.argv[3].strip()

        cfg = configparser.ConfigParser()
        cfg["server"] = {"url": server_url}
        cfg["auth"] = {"username": username, "password": agent_password}
        cfg["agent"] = {"camera_index": "0", "interval_seconds": "2.0", "auto_clock_in": "true"}

        config_path = ROOT / "config.ini"
        with open(config_path, "w", encoding="utf-8") as f:
            cfg.write(f)

        log(f"Configuration deployed successfully for {username} -> {server_url}")
        print("Configuration deployed successfully.")
        sys.exit(0)


def prevent_sleep(on: bool) -> None:
    if sys.platform != "win32":
        return
    try:
        if on:
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
            )
        else:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:
        pass


_LAST_FG_APP = "Desktop"
_LAST_FG_TITLE = ""
_LAST_FG_TIME = 0.0

_APP_TITLE_PATTERNS = (
    (" - Google Chrome", "chrome"),
    (" - Chrome", "chrome"),
    (" - Microsoft Edge", "msedge"),
    (" - Edge", "msedge"),
    (" - Brave", "brave"),
    (" - Mozilla Firefox", "firefox"),
    (" - Firefox", "firefox"),
    (" - Excel", "EXCEL"),
    (" - Word", "WINWORD"),
    (" - PowerPoint", "POWERPNT"),
    (" - Visual Studio Code", "Code"),
    (" - Cursor", "Cursor"),
    (" - WhatsApp", "WhatsApp"),
    (" - Slack", "slack"),
    (" - Notepad", "notepad"),
)


def foreground_window() -> tuple[str, str]:
    global _LAST_FG_APP, _LAST_FG_TITLE, _LAST_FG_TIME
    if sys.platform != "win32":
        return "Unknown", ""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hwnd = user32.GetForegroundWindow()
    now_ts = time.time()
    if not hwnd:
        if now_ts - _LAST_FG_TIME < 6.0:
            return _LAST_FG_APP, _LAST_FG_TITLE
        return "Desktop", ""

    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    title = (buf.value or "").strip()

    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    app = "Unknown"

    if pid.value > 0:
        # Try PROCESS_QUERY_LIMITED_INFORMATION (0x1000) then PROCESS_QUERY_INFORMATION | PROCESS_VM_READ (0x0410)
        for access in (0x1000, 0x0410):
            handle = kernel32.OpenProcess(access, False, pid.value)
            if handle:
                try:
                    size = ctypes.c_ulong(260)
                    path_buf = ctypes.create_unicode_buffer(260)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, path_buf, ctypes.byref(size)):
                        app = Path(path_buf.value).stem or "Unknown"
                        break
                finally:
                    kernel32.CloseHandle(handle)

    # If process query was blocked, infer from window title
    if (app == "Unknown" or not app) and title:
        for suffix, inferred_app in _APP_TITLE_PATTERNS:
            if title.endswith(suffix):
                app = inferred_app
                break

    if app and app != "Unknown":
        _LAST_FG_APP = app[:80]
        _LAST_FG_TITLE = title[:180]
        _LAST_FG_TIME = now_ts
        return _LAST_FG_APP, _LAST_FG_TITLE

    # Momentary blank during window switch — retain last known for 6s
    if now_ts - _LAST_FG_TIME < 6.0:
        return _LAST_FG_APP, _LAST_FG_TITLE

    return app[:80], title[:180]


def load_config() -> configparser.ConfigParser:
    if not CONFIG_PATH.is_file():
        log(f"Missing {CONFIG_PATH}")
        sys.exit(1)
    cfg = configparser.ConfigParser()
    # utf-8-sig strips a UTF-8 BOM (PowerShell WriteAllText often adds one)
    cfg.read(CONFIG_PATH, encoding="utf-8-sig")
    if not cfg.has_section("auth") or not cfg.get("auth", "username", fallback="").strip():
        log(f"Invalid config at {CONFIG_PATH} — missing auth username")
        sys.exit(1)
    return cfg


def maybe_self_update(base: str = "") -> None:
    # Frozen .exe builds are updated by re-downloading DeskTrackAgent.exe from the server
    if getattr(sys, "frozen", False):
        return
    try:
        url = f"{base}/static/agent/desktrack_agent.py" if base else AGENT_RAW_URL
        with urllib.request.urlopen(url, timeout=5) as res:
            remote = res.read()
        local = Path(__file__).read_bytes()
        if remote and remote != local and b"def main" in remote:
            Path(__file__).write_bytes(remote)
            log("Updated agent from server — restarting…")
            os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])
    except Exception as exc:
        log(f"Self-update skipped ({exc})")


def agent_login(session: requests.Session, base: str, username: str, password: str) -> dict:
    res = session.post(
        f"{base}/api/agent/login",
        json={"username": username, "password": password},
        timeout=15,
    )
    data = res.json() if res.content else {}
    if res.status_code != 200 or not data.get("ok"):
        # Fallback for older servers
        res = session.post(
            f"{base}/api/login",
            json={"username": username, "password": password},
            timeout=15,
        )
        data = res.json() if res.content else {}
        if res.status_code != 200 or not data.get("ok"):
            raise RuntimeError(data.get("error") or f"Login failed ({res.status_code})")
    return data["user"]


def ensure_clocked_in(session: requests.Session, base: str) -> bool:
    res = session.get(f"{base}/api/me", timeout=15)
    if res.status_code != 200:
        return False
    if res.json().get("clocked_in"):
        return True
    res = session.post(f"{base}/api/clock", json={"action": "in"}, timeout=15)
    return res.status_code == 200


def main() -> None:
    kill_previous_instance()
    save_pid()
    cfg = load_config()
    base = cfg.get("server", "url", fallback="http://127.0.0.1:8000").rstrip("/")
    maybe_self_update(base)
    username = cfg.get("auth", "username", fallback="").strip()
    password = cfg.get("auth", "password", fallback="")
    interval = cfg.getfloat("agent", "interval_seconds", fallback=3.0)
    auto_clock_in = cfg.getboolean("agent", "auto_clock_in", fallback=True)

    if not username or not password:
        log("Set username and password in config.ini")
        sys.exit(1)

    session = requests.Session()
    log(f"Logging in as {username} -> {base}")
    user = None
    while user is None:
        try:
            user = agent_login(session, base, username, password)
        except Exception as exc:
            log(f"Login failed ({exc}). Retrying in 20s…")
            time.sleep(20)
    if user.get("role") != "employee":
        log("Agent is for employee accounts only.")
        sys.exit(1)
    log(f"Hello {user.get('name')}. Apps-only agent (camera stays in Chrome).")

    if auto_clock_in:
        if ensure_clocked_in(session, base):
            log("Clocked in.")
        else:
            log("Could not clock in — open the website and Clock in.")

    prevent_sleep(True)
    log("Reporting desktop apps. Keep My desk open in Chrome for face/presence.")
    last = ""
    try:
        while True:
            app_name, win_title = foreground_window()
            try:
                res = session.post(
                    f"{base}/api/me/apps",
                    json={"app": app_name, "window_title": win_title},
                    timeout=15,
                )
                if res.status_code == 200:
                    data = res.json() if res.content else {}
                    if data.get("clocked_in") is False:
                        if auto_clock_in and ensure_clocked_in(session, base):
                            log("Re-clocked in.")
                        else:
                            msg = "Standby (agent active, employee not clocked in on web)"
                            if msg != last:
                                log(msg)
                                last = msg
                            time.sleep(max(3.0, interval))
                            continue
                    msg = f"app={app_name}"
                    if msg != last:
                        log(msg)
                        last = msg
                    time.sleep(max(2.0, interval))
                    continue
                if res.status_code == 400 and "clocked out" in (res.text or "").lower():
                    if auto_clock_in and ensure_clocked_in(session, base):
                        log("Re-clocked in.")
                    else:
                        msg = "Clocked out — waiting…"
                        if msg != last:
                            log(msg)
                            last = msg
                        prevent_sleep(False)
                        time.sleep(5)
                        prevent_sleep(True)
                        continue
                if res.status_code == 401:
                    log("Session expired — logging in again…")
                    try:
                        agent_login(session, base, username, password)
                    except Exception as exc:
                        log(f"Re-login failed ({exc}).")
                        time.sleep(15)
                    continue
                if res.status_code != 200:
                    raise requests.RequestException(f"HTTP {res.status_code}")
                msg = f"app={app_name}"
                if msg != last:
                    log(msg)
                    last = msg
            except requests.RequestException as exc:
                log(f"offline ({exc})")
            time.sleep(max(2.0, interval))
    except KeyboardInterrupt:
        log("Stopping…")
    finally:
        prevent_sleep(False)
        log("Agent stopped.")


if __name__ == "__main__":
    try:
        handle_auto_config()
        main()
    except Exception as exc:
        log(f"Agent crashed: {exc}")
        raise
