"""
DeskTrack — FastAPI workplace presence app.

Dev:
    python main.py
    cd frontend && npm run dev

Production: see DEPLOY.md
"""

import base64
import csv
import io
import json
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np
from fastapi import Body, Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware
import uvicorn

import re

import analytics
import config
import detector
import face_id
import waha
import weekly_report
from database import init_db, purge_old_data, utc_now
from models import Alert, Base, Heartbeat, SessionLocal, User, WorkSession, TaskRequest, engine, ensure_tables

PREVIEW_FRAMES: dict[int, bytes] = {}
PREVIEW_META: dict[int, dict] = {}
_LAST_FACE_SEEN: dict[int, float] = {}
_USER_SUMMARY_CACHE: dict[int, tuple[float, dict]] = {}
_PAST_DAY_SUMMARY_CACHE: dict[tuple[int, str], tuple[float, dict]] = {}
_HR_USER_IDS: set[int] = set()
_LAST_OVERNIGHT_CLOSE: float = 0.0
_DETECT_NET = None
_DETECT_FACE = None
_cleanup_stop = threading.Event()
AGENT_FG_DIR = Path(__file__).resolve().parent / "face_models"
AGENT_DIR = Path(__file__).resolve().parent / "agent"


def _refresh_hr_ids() -> None:
    global _HR_USER_IDS
    try:
        with SessionLocal() as db:
            _HR_USER_IDS = {u.id for u in db.query(User.id).filter(User.role == "hr").all()}
    except Exception:
        pass


def get_user_summary(db: Session, user_id: int, force_fresh: bool = False, day=None) -> dict:
    day = analytics.parse_day(day)
    now_ts = time.time()
    if analytics.is_today(day):
        cached = _USER_SUMMARY_CACHE.get(user_id)
        if not force_fresh and cached is not None and (now_ts - cached[0] < 8.0):
            return cached[1]
        start, end = analytics.day_range(day)
        summary = analytics.summarize(db, user_id, start, end)
        _USER_SUMMARY_CACHE[user_id] = (now_ts, summary)
        return summary
    else:
        cache_key = (user_id, day.isoformat())
        cached = _PAST_DAY_SUMMARY_CACHE.get(cache_key)
        if not force_fresh and cached is not None and (now_ts - cached[0] < 3600.0):
            return cached[1]
        start, end = analytics.day_range(day)
        summary = analytics.summarize(db, user_id, start, end)
        _PAST_DAY_SUMMARY_CACHE[cache_key] = (now_ts, summary)
        return summary


def _agent_fg_path(user_id: int) -> Path:
    AGENT_FG_DIR.mkdir(parents=True, exist_ok=True)
    return AGENT_FG_DIR / f"agent_fg_{user_id}.json"


def save_agent_foreground(user_id: int, app: str, title: str) -> None:
    """File-backed so all Gunicorn/uvicorn workers see the same desktop app."""
    payload = {"app": app, "title": title, "at": time.time()}
    try:
        _agent_fg_path(user_id).write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


def load_agent_foreground(user_id: int, max_age: float = 180.0) -> dict:
    path = _agent_fg_path(user_id)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(data.get("at") or 0) > max_age:
            return {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_detector():
    global _DETECT_NET, _DETECT_FACE
    if _DETECT_NET is None:
        _DETECT_NET, _DETECT_FACE = detector.load_net()
    return _DETECT_NET, _DETECT_FACE


def _cleanup_loop():
    while not _cleanup_stop.wait(6 * 3600):
        try:
            purge_old_data()
        except Exception:
            pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    _refresh_hr_ids()
    _cleanup_stop.clear()
    t = threading.Thread(target=_cleanup_loop, daemon=True)
    t.start()
    weekly_report.start_weekly_report_scheduler()
    yield
    _cleanup_stop.set()
    weekly_report.stop_weekly_report_scheduler()


app = FastAPI(
    title="DeskTrack",
    lifespan=lifespan,
    docs_url=None if config.PRODUCTION else "/docs",
    redoc_url=None if config.PRODUCTION else "/redoc",
)
config.validate_production()
app.add_middleware(
    SessionMiddleware,
    secret_key=config.SECRET_KEY,
    https_only=config.HTTPS_ONLY,
    same_site="lax",
    max_age=14 * 24 * 3600,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
DIST = Path(__file__).resolve().parent / "frontend" / "dist"


def user_payload(user: User) -> dict:
    return {
        "id": user.id,
        "name": user.name,
        "username": user.username,
        "role": user.role,
        "department": user.department,
    }


def normalize_username(raw: str) -> tuple[str | None, str | None]:
    username = str(raw or "").strip().lower()
    if len(username) < 3 or not username.replace("_", "").replace(".", "").isalnum():
        return None, "Username must be at least 3 characters (letters, numbers, . or _)."
    return username, None


def apply_credential_updates(
    db: Session,
    user: User,
    *,
    new_username: str | None = None,
    new_password: str | None = None,
    new_name: str | None = None,
) -> str | None:
    """Apply username/password/name changes. Returns an error message or None."""
    from passwords import hash_password

    if new_username is not None:
        username, err = normalize_username(new_username)
        if err:
            return err
        taken = db.query(User).filter(User.username == username, User.id != user.id).first()
        if taken:
            return "That username is already taken."
        user.username = username
    if new_password is not None:
        if len(new_password) < 6:
            return "Password must be at least 6 characters."
        user.password = hash_password(new_password)
    if new_name is not None:
        name = str(new_name).strip()
        if len(name) < 2:
            return "Enter a full name."
        user.name = name
    return None


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def current_user(request: Request, db: Session) -> User | None:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    return db.get(User, user_id)


def require(request: Request, db: Session, *roles: str) -> User | None:
    user = current_user(request, db)
    if not user:
        return None
    if roles and user.role not in roles:
        return None
    return user


def iso(value) -> str | None:
    dt = analytics.as_dt(value)
    return dt.isoformat() if dt else None


def latest_beat(db: Session, user_id: int) -> Heartbeat | None:
    return (
        db.query(Heartbeat)
        .filter(Heartbeat.user_id == user_id)
        .order_by(Heartbeat.id.desc())
        .first()
    )


def last_beat_in_range(db: Session, user_id: int, start: datetime, end: datetime) -> Heartbeat | None:
    return (
        db.query(Heartbeat)
        .filter(
            Heartbeat.user_id == user_id,
            Heartbeat.created_at >= start,
            Heartbeat.created_at < end,
        )
        .order_by(Heartbeat.id.desc())
        .first()
    )


def employee_card(db: Session, emp: User, day=None) -> dict:
    day = analytics.parse_day(day)
    start, end = analytics.day_range(day)
    viewing_today = analytics.is_today(day)
    global _LAST_OVERNIGHT_CLOSE
    now_ts = time.time()
    if now_ts - _LAST_OVERNIGHT_CLOSE > 60.0:
        analytics.close_overnight_sessions(db)
        _LAST_OVERNIGHT_CLOSE = now_ts
    summary = get_user_summary(db, emp.id, day=day)
    active_task = (
        db.query(TaskRequest)
        .filter(
            TaskRequest.user_id == emp.id,
            TaskRequest.status == "approved",
            TaskRequest.ended_at == None,
        )
        .first()
    )
    pending_task = (
        db.query(TaskRequest)
        .filter(
            TaskRequest.user_id == emp.id,
            TaskRequest.status == "pending",
        )
        .first()
    )

    if viewing_today:
        beat = latest_beat(db, emp.id)
        session_row = analytics.open_session(db, emp.id)
        status = analytics.live_status(
            beat,
            clocked_in=session_row is not None,
            break_left=summary["break_left_seconds"],
            on_task=active_task is not None,
        )
        clocked_in = session_row is not None
    else:
        beat = last_beat_in_range(db, emp.id, start, end)
        clocked_in = False
        status = (
            analytics.live_status(
                beat,
                clocked_in=True,
                break_left=summary["break_left_seconds"],
                ignore_stale=True,
                on_task=False,
            )
            if beat
            else "offline"
        )
    fg = load_agent_foreground(emp.id)
    agent_apps = bool(fg)
    # Prefer live desktop app from agent over stale heartbeat app label
    live_app = beat.app if beat else None
    live_title = beat.window_title if beat else None
    live_device = beat.device if beat else None
    if agent_apps:
        live_app = fg.get("app") or live_app
        live_title = fg.get("title") or live_title
        live_device = "laptop"
    clocked_out_today = (
        not clocked_in
        and viewing_today
        and (
            db.query(WorkSession)
            .filter(
                WorkSession.user_id == emp.id,
                WorkSession.clock_in >= start,
                WorkSession.clock_out.isnot(None),
            )
            .first()
            is not None
        )
    )
    return {
        "id": emp.id,
        "name": emp.name,
        "username": emp.username,
        "department": emp.department,
        "status": status,
        "on_break": status == "break",
        "on_task": status == "task",
        "clocked_out_today": clocked_out_today,
        "active_task": None if not active_task else {
            "id": active_task.id,
            "reason": active_task.reason,
            "location": active_task.location,
            "expected_minutes": active_task.expected_minutes,
            "started_at": iso(active_task.started_at or active_task.requested_at),
        },
        "pending_task": None if not pending_task else {
            "id": pending_task.id,
            "reason": pending_task.reason,
            "location": pending_task.location,
            "expected_minutes": pending_task.expected_minutes,
            "requested_at": iso(pending_task.requested_at),
        },
        "break_left": summary["break_left"],
        "break_used": summary["break_used"],
        "clocked_in": clocked_in,
        "present": None if beat is None else beat.present,
        "idle": None if beat is None else beat.idle,
        "idle_seconds": 0 if (beat is None or status in ("away", "break", "offline", "clocked-out")) else beat.idle_seconds,
        "app": None if live_app is None else analytics.pretty_app_name(live_app),
        "window_title": live_title,
        "device": live_device,
        "updated": iso(None if beat is None else beat.created_at),
        "agent_live": False,
        "agent_apps": viewing_today and agent_apps,
        "camera_blocked": bool(PREVIEW_META.get(emp.id, {}).get("blocked")),
        "has_preview": emp.id in PREVIEW_FRAMES,
        "face_enrolled": face_id.has_enrollment(emp.id),
        "day": day.isoformat(),
        "is_today": viewing_today,
        "today": summary,
    }


def maybe_alert(db: Session, user: User, present, clocked_in: bool, break_left: int):
    if not clocked_in or not analytics.inside_work_hours():
        return
    # Skip alerts if user is actively on an approved official task
    if db.query(TaskRequest).filter_by(user_id=user.id, status="approved", ended_at=None).first():
        return
    if present is not False:
        return
    if break_left > 0:
        return
    start, _ = analytics.day_range()
    rows = (
        db.query(Heartbeat)
        .filter(Heartbeat.user_id == user.id, Heartbeat.created_at >= start)
        .order_by(Heartbeat.id.desc())
        .limit(50)
        .all()
    )
    away_seconds = 0.0
    for row in rows:
        if row.present != 0:
            break
        away_seconds = max(away_seconds, analytics.seconds_ago(row.created_at) or 0)
    extra = away_seconds
    if extra < config.AWAY_ALERT_SECONDS:
        return
    open_alert = (
        db.query(Alert)
        .filter(Alert.user_id == user.id, Alert.seen.is_(False))
        .order_by(Alert.id.desc())
        .first()
    )
    if open_alert:
        return
    minutes = max(1, int(away_seconds // 60))
    message = f"{user.name} has been away from the desk for {minutes} min."
    db.add(Alert(user_id=user.id, message=message, created_at=utc_now(), seen=False))
    notify_hr_external_async(message)


def maybe_identity_alert(db: Session, user: User, identity: dict):
    """Ping HR when a different person is at this employee's desk."""
    if identity.get("reason") != "mismatch":
        return
    # Cooldown: one unread identity alert at a time
    recent = (
        db.query(Alert)
        .filter(
            Alert.user_id == user.id,
            Alert.seen.is_(False),
            Alert.message.like("%Someone else%"),
        )
        .first()
    )
    if recent:
        return
    # Also suppress duplicates within 10 minutes even if acknowledged
    cutoff = utc_now() - timedelta(minutes=10)
    dup = (
        db.query(Alert)
        .filter(
            Alert.user_id == user.id,
            Alert.message.like("%Someone else%"),
            Alert.created_at >= cutoff,
        )
        .first()
    )
    if dup:
        return
    score = identity.get("score")
    message = (
        f"Someone else may be at {user.name}'s desk "
        f"(face mismatch, score={score})."
    )
    db.add(Alert(user_id=user.id, message=message, created_at=utc_now(), seen=False))
    notify_hr_external_async(message)


def notify_hr_external(message: str) -> dict:
    """Best-effort push when HR is not watching the website. Returns {ok, detail}."""
    webhook = getattr(config, "HR_ALERT_WEBHOOK", "") or ""
    if not webhook:
        return {"ok": False, "detail": "HR_ALERT_WEBHOOK is not set on the server."}

    text = f"DeskTrack: {message}"
    # Slack Incoming Webhooks use "text"; Discord uses "content"
    if "discord.com/api/webhooks" in webhook or "discordapp.com/api/webhooks" in webhook:
        payload = {"content": text}
    else:
        payload = {"text": text}

    try:
        import urllib.error
        import urllib.request

        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            webhook,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            return {"ok": True, "detail": f"Webhook HTTP {res.status}"}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "detail": f"Webhook HTTP {exc.code}: {exc.reason}"}
    except Exception as exc:
        return {"ok": False, "detail": str(exc)}


def notify_hr_external_async(message: str) -> None:
    import threading

    threading.Thread(target=lambda: notify_hr_external(message), daemon=True).start()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/session")
def api_session(request: Request, db: Session = Depends(get_db)):
    user = current_user(request, db)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    request.session["role"] = user.role
    if user.role == "hr":
        _HR_USER_IDS.add(user.id)
    return {"ok": True, "user": user_payload(user)}


@app.post("/api/login")
def api_login(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    from sqlalchemy import func
    from passwords import hash_password, needs_rehash, verify_password

    username = str(payload.get("username") or "").strip().lower()
    password = str(payload.get("password") or "")
    user = db.query(User).filter(func.lower(User.username) == username).first()
    if not user or not verify_password(password, user.password):
        return JSONResponse({"ok": False, "error": "Wrong username or password."}, status_code=401)
    if needs_rehash(user.password):
        user.password = hash_password(password)
        db.commit()
    request.session["user_id"] = user.id
    request.session["role"] = user.role
    if user.role == "hr":
        _HR_USER_IDS.add(user.id)
    return {"ok": True, "user": user_payload(user)}


@app.post("/api/signup")
def api_signup(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """Employee self-registration. HR accounts are created by an existing HR user."""
    from passwords import hash_password

    name = str(payload.get("name") or "").strip()
    username, username_err = normalize_username(payload.get("username") or "")
    password = str(payload.get("password") or "")
    department = str(payload.get("department") or "").strip()
    if len(name) < 2:
        return JSONResponse({"ok": False, "error": "Enter your full name."}, status_code=400)
    if username_err:
        return JSONResponse({"ok": False, "error": username_err}, status_code=400)
    if len(password) < 6:
        return JSONResponse({"ok": False, "error": "Password must be at least 6 characters."}, status_code=400)
    if db.query(User).filter_by(username=username).first():
        return JSONResponse({"ok": False, "error": "That username is already taken."}, status_code=409)
    pw_hash = hash_password(password)
    user = User(
        username=username,
        password=pw_hash,
        agent_password=pw_hash,
        name=name,
        role="employee",
        department=department,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    request.session["user_id"] = user.id
    request.session["role"] = user.role
    return {"ok": True, "user": user_payload(user)}


@app.post("/api/reset-credentials")
def api_reset_credentials(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """Change username and/or password using the current password (no email recovery)."""
    from passwords import verify_password

    current_username = str(payload.get("username") or "").strip().lower()
    current_password = str(payload.get("password") or "")
    new_username = str(payload.get("new_username") or "").strip()
    new_password = str(payload.get("new_password") or "")
    user = db.query(User).filter_by(username=current_username).first()
    if not user or not verify_password(current_password, user.password):
        return JSONResponse({"ok": False, "error": "Wrong username or password."}, status_code=401)
    if not new_username and not new_password:
        return JSONResponse(
            {"ok": False, "error": "Enter a new username and/or a new password."},
            status_code=400,
        )
    err = apply_credential_updates(
        db,
        user,
        new_username=new_username or None,
        new_password=new_password or None,
    )
    if err:
        status = 409 if "taken" in err else 400
        return JSONResponse({"ok": False, "error": err}, status_code=status)
    db.commit()
    db.refresh(user)
    request.session["user_id"] = user.id
    request.session["role"] = user.role
    return {"ok": True, "user": user_payload(user)}


@app.post("/api/me/account")
def api_me_account(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """Logged-in user updates name, username, and/or password."""
    from passwords import verify_password

    user = current_user(request, db)
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    current_password = str(payload.get("password") or "")
    if not verify_password(current_password, user.password):
        return JSONResponse({"ok": False, "error": "Current password is wrong."}, status_code=401)
    new_username = str(payload.get("new_username") or "").strip()
    new_password = str(payload.get("new_password") or "")
    new_name = payload.get("name")
    if new_username == user.username:
        new_username = ""
    if not new_username and not new_password and new_name is None:
        return JSONResponse({"ok": False, "error": "Nothing to update."}, status_code=400)
    err = apply_credential_updates(
        db,
        user,
        new_username=new_username or None,
        new_password=new_password or None,
        new_name=None if new_name is None else str(new_name),
    )
    if err:
        status = 409 if "taken" in err else 400
        return JSONResponse({"ok": False, "error": err}, status_code=status)
    db.commit()
    db.refresh(user)
    return {"ok": True, "user": user_payload(user)}


@app.post("/api/logout")
def api_logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.post("/api/heartbeat")
def api_heartbeat(payload: dict = Body(...), db: Session = Depends(get_db)):
    token = str(payload.get("token") or "")
    if token != config.AGENT_TOKEN:
        return JSONResponse({"ok": False, "error": "bad agent token"}, status_code=401)
    username = str(payload.get("username", "")).strip().lower()
    user = db.query(User).filter_by(username=username).first()
    if not user:
        return JSONResponse({"ok": False, "error": "unknown employee"}, status_code=404)
    analytics.close_overnight_sessions(db, user.id)
    # Timers only run while explicitly clocked in (Clock in button / agent ensure_clocked_in)
    if analytics.open_session(db, user.id) is None:
        return JSONResponse({"ok": False, "error": "clocked out"}, status_code=400)
    present = payload.get("present")
    present_int = None if present is None else int(bool(present))
    db.add(
        Heartbeat(
            user_id=user.id,
            present=present_int,
            idle=bool(payload.get("idle")),
            idle_seconds=int(payload.get("idle_seconds") or 0),
            app=str(payload.get("app") or "unknown")[:80],
            window_title=str(payload.get("window_title") or "")[:180],
            device=str(payload.get("device") or "unknown")[:20],
            created_at=utc_now(),
        )
    )
    db.flush()
    start, end = analytics.day_range()
    summary = analytics.summarize(db, user.id, start, end)
    maybe_alert(
        db,
        user,
        present if present is None else bool(present),
        True,
        summary["break_left_seconds"],
    )
    db.commit()
    return {"ok": True, "clocked_in": True, "today": summary}


@app.post("/api/preview")
def api_preview(payload: dict = Body(...), db: Session = Depends(get_db)):
    if str(payload.get("token") or "") != config.AGENT_TOKEN:
        return JSONResponse({"ok": False}, status_code=401)
    user = db.query(User).filter_by(username=str(payload.get("username", "")).strip().lower()).first()
    if not user:
        return JSONResponse({"ok": False}, status_code=404)
    try:
        PREVIEW_FRAMES[user.id] = base64.b64decode(payload.get("image") or "")
        PREVIEW_META[user.id] = {"blocked": bool(payload.get("blocked"))}
    except Exception:
        return JSONResponse({"ok": False}, status_code=400)
    return {"ok": True}


@app.get("/api/me/preview")
def api_me_preview(request: Request, db: Session = Depends(get_db)):
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    jpeg = PREVIEW_FRAMES.get(user.id)
    if not jpeg:
        return Response(status_code=204)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/me/face")
def api_me_face_status(request: Request, db: Session = Depends(get_db)):
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    count = face_id.enrollment_count(user.id)
    ready = face_id.has_enrollment(user.id)
    return {
        "ok": True,
        "enrolled": ready,
        "count": count,
        "needed": max(0, face_id.MIN_ENROLL_SAMPLES - count),
        "min_samples": face_id.MIN_ENROLL_SAMPLES,
        "has_photo": face_id.thumb_path(user.id).is_file(),
    }


@app.get("/api/me/face/photo")
def api_me_face_photo(request: Request, db: Session = Depends(get_db)):
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    jpeg = face_id.read_thumbnail(user.id)
    if not jpeg:
        return Response(status_code=204)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/me/face/enroll")
def api_me_face_enroll(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """Capture face samples for this employee only."""
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    try:
        raw = base64.b64decode(payload.get("image") or "")
        frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        frame = None
    if frame is None:
        return JSONResponse({"ok": False, "error": "bad image"}, status_code=400)
    _, yunet = get_detector()
    result = face_id.enroll_from_frame(user.id, frame, yunet)
    status = 200 if result.get("ok") else 400
    return JSONResponse(result, status_code=status)


@app.delete("/api/me/face")
def api_me_face_clear(request: Request, db: Session = Depends(get_db)):
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    face_id.clear_enrollment(user.id)
    return {"ok": True}


def record_agent_apps(db: Session, user: User, app_name: str, window_title: str) -> dict:
    """Persist foreground app from Windows agent into heartbeats + live FG file."""
    app_name = str(app_name or "Unknown")[:80]
    window_title = str(window_title or "")[:180]
    # ALWAYS save live foreground state immediately so the website knows the agent is active!
    save_agent_foreground(user.id, app_name, window_title)

    analytics.close_overnight_sessions(db, user.id)
    if analytics.open_session(db, user.id) is None:
        return {"ok": True, "clocked_in": False, "status": "standby"}

    locked = analytics.is_lock_screen(app_name, window_title)
    last = (
        db.query(Heartbeat)
        .filter(Heartbeat.user_id == user.id)
        .order_by(Heartbeat.id.desc())
        .first()
    )
    min_gap = float(getattr(config, "TRACK_MIN_INTERVAL", 3))
    if locked:
        try:
            face_id._last_match_at.pop(user.id, None)
        except Exception:
            pass
        if last is not None and (analytics.seconds_ago(last.created_at) or 999) < min_gap:
            last.present = 0
            last.app = app_name
            last.window_title = window_title or "Lock screen"
            last.device = "laptop"
            last.idle = False
        else:
            db.add(
                Heartbeat(
                    user_id=user.id,
                    present=0,
                    idle=False,
                    idle_seconds=0,
                    app=app_name,
                    window_title=window_title or "Lock screen",
                    device="laptop",
                    created_at=utc_now(),
                )
            )
        db.commit()
        return {"ok": True, "app": "Lock screen", "locked": True}

    ago = analytics.seconds_ago(last.created_at) if last is not None else 999.0
    if last is not None and ago < 90:
        last.app = app_name
        last.window_title = window_title
        last.device = "laptop"
        db.commit()
    else:
        db.add(
            Heartbeat(
                user_id=user.id,
                present=None,
                idle=False,
                idle_seconds=0,
                app=app_name,
                window_title=window_title,
                device="laptop",
                created_at=utc_now(),
            )
        )
        db.commit()
    return {"ok": True, "app": analytics.pretty_app_name(app_name), "locked": False}


@app.post("/api/agent/login")
def api_agent_login(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """
    Agent login. Accepts the frozen agent_password (unchanged when HR resets website password)
    or the current website password (then freezes it as agent_password).
    """
    from sqlalchemy import func
    from passwords import hash_password, verify_password

    raw_username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    user = (
        db.query(User)
        .filter(func.lower(User.username) == raw_username.lower())
        .first()
    )
    if not user or user.role != "employee":
        return JSONResponse({"ok": False, "error": "Wrong username or password."}, status_code=401)

    agent_pw = (user.agent_password or "").strip()
    ok_agent = bool(agent_pw) and (password == agent_pw or verify_password(password, agent_pw))
    ok_site = verify_password(password, user.password)
    if not ok_agent and not ok_site:
        return JSONResponse({"ok": False, "error": "Wrong username or password."}, status_code=401)

    # Keep agent_password in sync with whatever the agent successfully uses.
    # Website password resets only change user.password — agent keeps working.
    if not ok_agent:
        user.agent_password = hash_password(password)
        db.commit()

    request.session["user_id"] = user.id
    request.session["role"] = user.role
    return {"ok": True, "user": user_payload(user)}


@app.post("/api/me/apps")
def api_me_apps(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """Windows agent: desktop app only (session from /api/agent/login or /api/login)."""
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    result = record_agent_apps(
        db,
        user,
        str(payload.get("app") or "Unknown"),
        str(payload.get("window_title") or ""),
    )
    if not result.get("ok"):
        return JSONResponse({"ok": False, "error": result.get("error")}, status_code=result.get("status", 400))
    return result


@app.get("/static/agent/desktrack_agent.py")
@app.get("/static/agent/agent.py")
def static_agent_py():
    """Serves the background agent tracker script to workstation installers."""
    path = AGENT_DIR / "desktrack_agent.py"
    if not path.is_file():
        return PlainTextResponse("File not found", status_code=404)
    return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/plain")


@app.get("/static/agent/requirements.txt")
def static_agent_reqs():
    """Serves the requirements.txt file to workstation installers."""
    path = AGENT_DIR / "requirements.txt"
    if not path.is_file():
        return PlainTextResponse("requests>=2.32\n", media_type="text/plain")
    return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/plain")


@app.get("/static/agent/DeskTrackAgent.exe")
def static_agent_exe():
    """Standalone Windows agent (.exe) — employees do not need Python installed."""
    for path in (AGENT_DIR / "DeskTrackAgent.exe", AGENT_DIR / "dist" / "DeskTrackAgent.exe"):
        if path.is_file():
            return FileResponse(
                path,
                media_type="application/octet-stream",
                filename="DeskTrackAgent.exe",
                headers={"Cache-Control": "no-store"},
            )
    return PlainTextResponse(
        "DeskTrackAgent.exe not on server yet. Run agent/build_exe.bat on Windows and copy DeskTrackAgent.exe into the agent/ folder on the VPS.",
        status_code=404,
    )


def _build_connector_bat(target_user: User, request: Request, db: Session) -> str:
    """Builds a self-contained 1-click Windows connector .bat file for a given employee."""
    # Determine public URL
    forwarded_proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    if config.PUBLIC_URL and not config.PUBLIC_URL.startswith("http://127.0.0.1") and not config.PUBLIC_URL.startswith("http://localhost"):
        server_url = config.PUBLIC_URL.rstrip("/")
    elif host:
        server_url = f"{forwarded_proto}://{host}".rstrip("/")
    else:
        server_url = (getattr(config, "PUBLIC_URL", "") or "http://127.0.0.1:8000").rstrip("/")

    username = target_user.username

    # Ensure a persistent dedicated agent token (must start with dt_)
    if not target_user.agent_password or not target_user.agent_password.startswith("dt_"):
        import secrets
        target_user.agent_password = "dt_" + secrets.token_urlsafe(24)
        db.commit()
    agent_password = target_user.agent_password

    import base64
    agent_path = AGENT_DIR / "desktrack_agent.py"
    if agent_path.is_file():
        agent_code_b64 = base64.b64encode(agent_path.read_bytes()).decode("ascii")
    else:
        agent_code_b64 = ""

    return f"""@echo off
setlocal
title DeskTrack 1-Click Auto Connector
echo ==========================================
echo    DeskTrack Workstation Auto-Connector
echo ==========================================
echo Connecting workstation for {username}...
for /f "tokens=1 delims=:" %%n in ('findstr /n "^###DT_AGENT_PAYLOAD###" "%~f0"') do set /a skip=%%n
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Content -LiteralPath '%~f0' | Select-Object -Skip %skip% | Out-String | Invoke-Expression"
exit /b %ERRORLEVEL%

###DT_AGENT_PAYLOAD###
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$ErrorActionPreference = "Continue"

Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "   DeskTrack Workstation Auto-Connector   " -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "Employee: {username}" -ForegroundColor Yellow
Write-Host "Server: {server_url}" -ForegroundColor Gray
Write-Host ""

$ServerUrl = '{server_url}'
$Username = '{username}'
$AgentPassword = '{agent_password}'

$InstallDir = "$env:APPDATA\\DeskTrackAgent"
if (!(Test-Path $InstallDir)) {{
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
}}

# Deploy config WITHOUT UTF-8 BOM (BOM breaks ConfigParser → agent dies silently)
$configText = "[server]`r`nurl = $ServerUrl`r`n`r`n[auth]`r`nusername = $Username`r`npassword = $AgentPassword`r`n`r`n[agent]`r`ncamera_index = 0`r`ninterval_seconds = 2.0`r`nauto_clock_in = true`r`n"
$utf8NoBom = New-Object System.Text.UTF8Encoding $false
[System.IO.File]::WriteAllText("$InstallDir\\config.ini", $configText, $utf8NoBom)

$ExePath = "$InstallDir\\DeskTrackAgent.exe"
$LaunchTarget = $null
$LaunchArgs = $null
$AgentMode = ""

# Prefer standalone .exe (NO Python install on employee PC)
Write-Host "Downloading DeskTrack agent (no Python required)..." -ForegroundColor Cyan
try {{
    Invoke-WebRequest -Uri "$ServerUrl/static/agent/DeskTrackAgent.exe" -OutFile $ExePath -UseBasicParsing -TimeoutSec 120
    if ((Test-Path $ExePath) -and ((Get-Item $ExePath).Length -gt 1000000)) {{
        $LaunchTarget = $ExePath
        $LaunchArgs = $null
        $AgentMode = "exe"
        Write-Host "[OK] Standalone agent ready (no Python needed)." -ForegroundColor Green
    }} else {{
        Remove-Item $ExePath -Force -ErrorAction SilentlyContinue
        Write-Host "[!] Server returned a tiny/invalid exe — falling back." -ForegroundColor Yellow
    }}
}} catch {{
    Write-Host "[!] Standalone .exe not on server yet — using portable Python runtime..." -ForegroundColor Yellow
}}

# Fallback: silent portable (embeddable) Python in this folder — still no manual install / PATH
if (!$LaunchTarget) {{
    Write-Host "Setting up portable runtime (automatic, no installer UI)..." -ForegroundColor Cyan
    $agentB64 = "{agent_code_b64}"
    if ($agentB64 -and $agentB64.Length -gt 100) {{
        [System.IO.File]::WriteAllBytes("$InstallDir\\desktrack_agent.py", [System.Convert]::FromBase64String($agentB64))
    }} else {{
        Invoke-WebRequest -Uri "$ServerUrl/static/agent/desktrack_agent.py" -OutFile "$InstallDir\\desktrack_agent.py" -UseBasicParsing -TimeoutSec 30
    }}

    $RuntimeDir = "$InstallDir\\runtime"
    $EmbedZip = "$env:TEMP\\desktrack-python-embed.zip"
    if (!(Test-Path "$RuntimeDir\\python.exe")) {{
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip" -OutFile $EmbedZip -UseBasicParsing -TimeoutSec 120
        if (Test-Path $RuntimeDir) {{ Remove-Item $RuntimeDir -Recurse -Force }}
        New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
        Expand-Archive -Path $EmbedZip -DestinationPath $RuntimeDir -Force
        $pth = Get-ChildItem $RuntimeDir -Filter "python*._pth" | Select-Object -First 1
        if ($pth) {{
            $lines = Get-Content $pth.FullName
            $lines = $lines | ForEach-Object {{ if ($_ -match '^#\\s*import\\s+site') {{ 'import site' }} else {{ $_ }} }}
            if ($lines -notcontains 'Lib\\site-packages') {{ $lines += 'Lib\\site-packages' }}
            Set-Content -Path $pth.FullName -Value $lines -Encoding ASCII
        }}
        Invoke-WebRequest -Uri "https://bootstrap.pypa.io/get-pip.py" -OutFile "$RuntimeDir\\get-pip.py" -UseBasicParsing
        & "$RuntimeDir\\python.exe" "$RuntimeDir\\get-pip.py" --no-warn-script-location
        if ($LASTEXITCODE -ne 0) {{
            Write-Host "[FAIL] Could not bootstrap portable pip. Check internet / Defender." -ForegroundColor Red
            Read-Host "Press Enter to exit"
            exit 1
        }}
        & "$RuntimeDir\\python.exe" -m pip install --quiet --upgrade requests
        if ($LASTEXITCODE -ne 0) {{
            Write-Host "[FAIL] Could not install requests into portable Python." -ForegroundColor Red
            Read-Host "Press Enter to exit"
            exit 1
        }}
    }}
    $pythonExe = "$RuntimeDir\\python.exe"
    $pythonwExe = "$RuntimeDir\\pythonw.exe"
    if (!(Test-Path $pythonwExe)) {{ $pythonwExe = $pythonExe }}
    if (!(Test-Path $pythonExe)) {{
        Write-Host "[FAIL] Portable python.exe missing." -ForegroundColor Red
        Read-Host "Press Enter to exit"
        exit 1
    }}
    $LaunchTarget = $pythonwExe
    $LaunchArgs = "`"$InstallDir\\desktrack_agent.py`""
    $AgentMode = "python"
    Write-Host "[OK] Portable runtime ready." -ForegroundColor Green
}}

# Prove credentials work BEFORE claiming success
Write-Host "Verifying agent login with server..." -ForegroundColor Cyan
try {{
    $loginBody = @{{ username = $Username; password = $AgentPassword }} | ConvertTo-Json
    $loginRes = Invoke-RestMethod -Uri "$ServerUrl/api/agent/login" -Method POST -Body $loginBody -ContentType "application/json" -TimeoutSec 20
    if (-not $loginRes.ok) {{ throw "login rejected" }}
    Write-Host "[OK] Authenticated as $($loginRes.user.name)." -ForegroundColor Green
}} catch {{
    Write-Host "[FAIL] Agent credentials rejected by server: $_" -ForegroundColor Red
    Write-Host "Ask HR to re-download 1-Click Connect for this employee." -ForegroundColor Yellow
    Read-Host "Press Enter to exit"
    exit 1
}}

# Stop old agent
$pidFile = "$InstallDir\\desktrack_agent.pid"
if (Test-Path $pidFile) {{
    try {{
        $oldPid = [int](Get-Content -Path $pidFile -TotalCount 1)
        if ($oldPid -gt 0) {{ Stop-Process -Id $oldPid -Force -ErrorAction SilentlyContinue }}
    }} catch {{}}
}}
Get-Process -Name "DeskTrackAgent" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {{ $_.CommandLine -like "*desktrack_agent.py*" }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}

# Startup + desktop shortcut
$RegPath = "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run"
if ($LaunchArgs) {{
    $LaunchCommand = "`"$LaunchTarget`" $LaunchArgs"
}} else {{
    $LaunchCommand = "`"$LaunchTarget`""
}}
Set-ItemProperty -Path $RegPath -Name "DeskTrackAgent" -Value $LaunchCommand -ErrorAction SilentlyContinue

$StartupDir = [Environment]::GetFolderPath('Startup')
if (Test-Path $StartupDir) {{
    $VbsPath = Join-Path $StartupDir "DeskTrackAgent.vbs"
    $q = [char]34
    $vbsLine1 = 'Set WshShell = CreateObject(' + $q + 'WScript.Shell' + $q + ')'
    if ($LaunchArgs) {{
        $vbsLine2 = 'WshShell.Run ' + $q + $q + $q + $LaunchTarget + $q + $q + ' ' + $LaunchArgs.Replace('"', $q + $q) + $q + ', 0, False'
    }} else {{
        $vbsLine2 = 'WshShell.Run ' + $q + $q + $q + $LaunchTarget + $q + $q + $q + ', 0, False'
    }}
    [System.IO.File]::WriteAllLines($VbsPath, @($vbsLine1, $vbsLine2), [System.Text.Encoding]::ASCII)
}}

try {{
    $DesktopDir = [Environment]::GetFolderPath('Desktop')
    $ws = New-Object -ComObject WScript.Shell
    $shortcut = $ws.CreateShortcut((Join-Path $DesktopDir "DeskTrack Agent.lnk"))
    $shortcut.TargetPath = $LaunchTarget
    if ($LaunchArgs) {{ $shortcut.Arguments = $LaunchArgs }}
    $shortcut.WorkingDirectory = $InstallDir
    $shortcut.Description = "DeskTrack Workstation Desktop Agent"
    $shortcut.Save()
}} catch {{}}

# Clear old log so we can detect a fresh start
$AgentLog = "$InstallDir\\agent.log"
Remove-Item $AgentLog -Force -ErrorAction SilentlyContinue

if ($LaunchArgs) {{
    Start-Process -FilePath $LaunchTarget -ArgumentList $LaunchArgs -WorkingDirectory $InstallDir
}} else {{
    Start-Process -FilePath $LaunchTarget -WorkingDirectory $InstallDir
}}

# Wait briefly and confirm the agent process is alive / logged in
Start-Sleep -Seconds 3
$alive = $false
if ($AgentMode -eq "exe") {{
    $alive = [bool](Get-Process -Name "DeskTrackAgent" -ErrorAction SilentlyContinue)
}} else {{
    $alive = [bool](Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {{ $_.CommandLine -like "*desktrack_agent.py*" }})
}}
$logOk = $false
if (Test-Path $AgentLog) {{
    $tail = Get-Content $AgentLog -Tail 40 -ErrorAction SilentlyContinue
    if ($tail -match "Hello |Reporting desktop apps|Logging in as") {{ $logOk = $true }}
    if ($tail -match "Agent crashed|Invalid config|Missing .*config") {{
        Write-Host "[FAIL] Agent crashed on startup. Last log lines:" -ForegroundColor Red
        $tail | Select-Object -Last 8 | ForEach-Object {{ Write-Host $_ -ForegroundColor Yellow }}
        Read-Host "Press Enter to exit"
        exit 1
    }}
}}

if (-not $alive -and -not $logOk) {{
    Write-Host "[FAIL] Agent did not stay running after launch." -ForegroundColor Red
    Write-Host "Check Windows Defender quarantine, or open: $AgentLog" -ForegroundColor Yellow
    Read-Host "Press Enter to exit"
    exit 1
}}

Write-Host ""
Write-Host "==========================================" -ForegroundColor Green
Write-Host "   Connected Successfully!               " -ForegroundColor Green
Write-Host "==========================================" -ForegroundColor Green
if ($AgentMode -eq "exe") {{
    Write-Host "Mode: standalone .exe (no Python)." -ForegroundColor Green
}} else {{
    Write-Host "Mode: portable Python runtime." -ForegroundColor Green
}}
Write-Host "Desktop tracker is running in the background." -ForegroundColor White
Write-Host "Starts automatically on Windows login." -ForegroundColor Gray
Write-Host "Log: $AgentLog" -ForegroundColor Gray
Start-Sleep -Seconds 4
"""


@app.get("/api/employee/download-launcher", response_class=PlainTextResponse)
def generate_one_click_launcher(request: Request, db: Session = Depends(get_db)):
    """Generates a dynamic 1-click Windows connector tailored for the logged-in employee."""
    user = require(request, db, "employee")
    if not user:
        return PlainTextResponse("Unauthorized", status_code=401)
    bat_script = _build_connector_bat(user, request, db)
    return PlainTextResponse(
        content=bat_script,
        headers={"Content-Disposition": f"attachment; filename=Connect-{user.username}.bat"},
    )



def _resolve_app_fields(user_id: int, payload: dict) -> tuple[str, str, str]:
    fg = load_agent_foreground(user_id, max_age=300.0)
    fg_app = str(fg.get("app") or "").strip()
    fg_title = str(fg.get("title") or "").strip()
    if fg_app and fg_app.lower() != "unknown":
        return (
            fg_app[:80],
            fg_title[:180],
            "laptop",
        )
    if fg_title:
        # Infer app from title if process name was unresolvable
        inferred = "chrome" if "chrome" in fg_title.lower() else "laptop"
        return (
            inferred[:80],
            fg_title[:180],
            "laptop",
        )
    return (
        str(payload.get("app") or "Browser")[:80],
        str(payload.get("window_title") or "My desk")[:180],
        str(payload.get("device") or "browser")[:20],
    )


@app.post("/api/me/track")
def api_me_track(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """Browser camera frames while clocked in. Face identity + presence. Video is not stored."""
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    analytics.close_overnight_sessions(db, user.id)
    if analytics.open_session(db, user.id) is None:
        return JSONResponse({"ok": False, "error": "clocked out"}, status_code=400)
    try:
        raw = base64.b64decode(payload.get("image") or "")
        frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        frame = None
    if frame is None:
        return JSONResponse({"ok": False, "error": "bad image"}, status_code=400)

    app_name, window_title, device = _resolve_app_fields(user.id, payload)
    last = (
        db.query(Heartbeat)
        .filter(Heartbeat.user_id == user.id)
        .order_by(Heartbeat.id.desc())
        .first()
    )
    min_gap = float(getattr(config, "TRACK_MIN_INTERVAL", 3))

    # Camera shutter / covered lens (often not pure black) → ABSENT
    if float(np.mean(frame)) < 40.0:
        _LAST_FACE_SEEN.pop(user.id, None)
        try:
            face_id._last_match_at.pop(user.id, None)
        except Exception:
            pass
        if last is not None and (analytics.seconds_ago(last.created_at) or 999) < min_gap:
            last.present = 0
            last.idle = False
            last.idle_seconds = 0
            last.app = app_name
            last.window_title = window_title
            last.device = device
            # keep created_at so time between samples still accumulates
        else:
            db.add(
                Heartbeat(
                    user_id=user.id,
                    present=0,
                    idle=False,
                    idle_seconds=0,
                    app=app_name,
                    window_title=window_title,
                    device=device,
                    created_at=utc_now(),
                )
            )
        db.flush()
        summary = get_user_summary(db, user.id, force_fresh=True)
        maybe_alert(db, user, False, True, summary["break_left_seconds"])
        db.commit()
        return {
            "ok": True,
            "present": False,
            "marks": [],
            "identity": {
                "required": face_id.has_enrollment(user.id),
                "matched": False,
                "score": 0.0,
                "reason": "shutter_or_dark",
            },
            "width": int(frame.shape[1]),
            "height": int(frame.shape[0]),
            "skipped": "dark_frame",
        }

    net, yunet = get_detector()
    present, annotated, _score, marks = detector.annotate(frame, net, yunet)
    identity = {"required": False, "matched": True, "score": 0.0, "reason": "not_enrolled"}
    matched_box = None
    now_ts = time.time()
    hold_seconds = float(getattr(config, "IDENTITY_HOLD_SECONDS", 900))
    face_seen_now = False

    if face_id.has_enrollment(user.id):
        face_boxes = [
            (int(m["x"]), int(m["y"]), int(m["w"]), int(m["h"]))
            for m in marks
            if m.get("label") in ("Employee", "Face")
        ]
        matched, score, reason, matched_box = face_id.verify(
            user.id, frame, yunet, require_desk_zone=True, boxes=face_boxes
        )
        identity = {"required": True, "matched": matched, "score": round(score, 3), "reason": reason}
        if matched and reason == "matched":
            face_seen_now = True
            _LAST_FACE_SEEN[user.id] = now_ts
        marks = face_id.mark_identity_boxes(marks, matched, matched_box)
        present = bool(matched)
    else:
        if present and _score > 0:
            face_seen_now = True
            _LAST_FACE_SEEN[user.id] = now_ts

    # 7-minute buffer when face is temporarily not seen/matched
    if not face_seen_now and not present:
        last_seen = _LAST_FACE_SEEN.get(user.id)
        if last_seen is None:
            # Fallback to DB for most recent present heartbeat
            last_p = (
                db.query(Heartbeat)
                .filter(Heartbeat.user_id == user.id, Heartbeat.present == 1)
                .order_by(Heartbeat.id.desc())
                .first()
            )
            if last_p and last_p.created_at:
                dt = analytics.as_dt(last_p.created_at)
                if dt:
                    last_seen = dt.timestamp()
                    _LAST_FACE_SEEN[user.id] = last_seen

        if last_seen is not None and (now_ts - last_seen) < hold_seconds:
            present = True
            if face_id.has_enrollment(user.id):
                identity["matched"] = True
                identity["reason"] = "hold"
        else:
            present = False

    # Win+L reported by agent overrides face hold — you are away on break
    if analytics.is_lock_screen(app_name, window_title):
        present = False
        _LAST_FACE_SEEN.pop(user.id, None)
        try:
            face_id._last_match_at.pop(user.id, None)
        except Exception:
            pass

    # Status text overlay on live preview
    if face_id.has_enrollment(user.id):
        if present:
            if identity.get("reason") == "hold":
                rem = max(0, int(hold_seconds - (now_ts - _LAST_FACE_SEEN.get(user.id, now_ts))))
                status = f"Status: PRESENT (hold {rem}s)"
            else:
                status = "Status: PRESENT (you)"
            color = (0, 255, 0)
        else:
            status = f"Status: ABSENT ({identity.get('reason', 'away')})"
            color = (0, 0, 255)
        cv2.putText(annotated, status, (12, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
        maybe_identity_alert(db, user, identity)
    else:
        status = "Status: PRESENT" if present else "Status: ABSENT"
        color = (0, 255, 0) if present else (0, 0, 255)
        cv2.putText(annotated, status, (12, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)

    ok, buf = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
    if ok:
        PREVIEW_FRAMES[user.id] = buf.tobytes()
        PREVIEW_META[user.id] = {"blocked": False}

    if last is not None and (analytics.seconds_ago(last.created_at) or 999) < min_gap:
        # Refresh live fields only — do NOT bump created_at (that broke seated/apps timers)
        last.present = int(bool(present))
        last.idle = False
        last.idle_seconds = 0
        last.app = app_name
        last.window_title = window_title
        last.device = device
    else:
        db.add(
            Heartbeat(
                user_id=user.id,
                present=int(bool(present)),
                idle=False,
                idle_seconds=0,
                app=app_name,
                window_title=window_title,
                device=device,
                created_at=utc_now(),
            )
        )
    db.flush()
    # Refresh summary; absent frames check break budget immediately for alerts
    summary = get_user_summary(db, user.id, force_fresh=not bool(present))
    maybe_alert(db, user, bool(present), True, summary["break_left_seconds"])
    db.commit()
    return {
        "ok": True,
        "present": bool(present),
        "marks": marks,
        "identity": identity,
        "width": int(frame.shape[1]),
        "height": int(frame.shape[0]),
        "app": analytics.pretty_app_name(app_name),
        "today": {
            "seated": summary["seated"],
            "active": summary["active"],
            "idle": summary["idle"],
            "apps": summary["apps"],
            "break_left": summary["break_left"],
        },
    }


@app.get("/api/hr/preview/{user_id}")
def api_hr_preview(user_id: int, request: Request):
    role = request.session.get("role")
    uid = request.session.get("user_id")
    if role != "hr" and (not uid or uid not in _HR_USER_IDS):
        return Response(status_code=401)
    jpeg = PREVIEW_FRAMES.get(user_id)
    if not jpeg:
        return Response(status_code=204)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/team")
def api_team(request: Request, db: Session = Depends(get_db)):
    if not require(request, db, "hr"):
        return JSONResponse({"ok": False}, status_code=401)
    employees = db.query(User).filter_by(role="employee").order_by(User.name).all()
    team = [employee_card(db, emp) for emp in employees]
    counts = {"present": 0, "away": 0, "idle": 0, "inactive": 0, "break": 0, "task": 0, "offline": 0, "clocked-out": 0}
    for person in team:
        counts[person["status"]] = counts.get(person["status"], 0) + 1
    alerts = (
        db.query(Alert, User.name)
        .join(User, User.id == Alert.user_id)
        .order_by(Alert.id.desc())
        .limit(30)
        .all()
    )
    return {
        "ok": True,
        "work_hours": analytics.inside_work_hours(),
        "away_minutes": config.AWAY_ALERT_SECONDS // 60,
        "break_minutes": config.BREAK_ALLOWANCE_SECONDS // 60,
        "team": team,
        "counts": counts,
        "alerts": [
            {
                "id": alert.id,
                "message": alert.message,
                "created_at": iso(alert.created_at),
                "seen": alert.seen,
                "name": name,
            }
            for alert, name in alerts
        ],
    }


def serialize_employee(db: Session, emp: User, day=None) -> dict:
    day = analytics.parse_day(day)
    start, end = analytics.day_range(day)
    timeline = (
        db.query(Heartbeat)
        .filter(Heartbeat.user_id == emp.id, Heartbeat.created_at >= start, Heartbeat.created_at < end)
        .order_by(Heartbeat.id.desc())
        .limit(80)
        .all()
    )
    card = employee_card(db, emp, day=day)
    card["days"] = analytics.activity_days(db, emp.id)
    card["timeline"] = [
        {
            "present": row.present,
            "idle": row.idle,
            "app": analytics.pretty_app_name(row.app),
            "window_title": row.window_title,
            "device": row.device,
            "created_at": iso(row.created_at),
        }
        for row in timeline
    ]
    return card


@app.get("/api/employee/{user_id}")
def api_employee(user_id: int, request: Request, day: str | None = None, db: Session = Depends(get_db)):
    viewer = current_user(request, db)
    if not viewer:
        return JSONResponse({"ok": False}, status_code=401)
    if viewer.role != "hr" and viewer.id != user_id:
        return JSONResponse({"ok": False}, status_code=403)
    emp = db.get(User, user_id)
    if not emp:
        return JSONResponse({"ok": False}, status_code=404)
    try:
        chosen = analytics.parse_day(day)
    except ValueError:
        return JSONResponse({"ok": False, "error": "bad date"}, status_code=400)
    payload = serialize_employee(db, emp, day=chosen)
    return {"ok": True, **payload}


@app.get("/api/me")
def api_me(request: Request, db: Session = Depends(get_db)):
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    payload = serialize_employee(db, user)
    return {"ok": True, **payload}
    return {"ok": True, **payload}


@app.post("/api/clock")
def api_clock(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    user = require(request, db, "employee")
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    analytics.close_overnight_sessions(db, user.id)
    open_row = analytics.open_session(db, user.id)
    start, end = analytics.day_range()

    if payload.get("action") == "in" and open_row is None:
        already_completed = (
            db.query(WorkSession)
            .filter(
                WorkSession.user_id == user.id,
                WorkSession.clock_in >= start,
                WorkSession.clock_out.isnot(None),
            )
            .first()
        )
        if already_completed:
            return JSONResponse(
                {"ok": False, "error": "You have already clocked out for today. Shift completed."},
                status_code=400,
            )

        now = utc_now()
        db.add(WorkSession(user_id=user.id, clock_in=now))
        # Seed a beat at clock-in so Idle/Seated start moving immediately (before first camera frame)
        app_name, window_title, device = _resolve_app_fields(user.id, {})
        db.add(
            Heartbeat(
                user_id=user.id,
                present=None,
                idle=False,
                idle_seconds=0,
                app=app_name,
                window_title=window_title,
                device=device,
                created_at=now,
            )
        )
    elif payload.get("action") == "out" and open_row is not None:
        now_out = utc_now()
        open_row.clock_out = now_out
        # Cleanly complete any open task when employee clocks out
        db.query(TaskRequest).filter(
            TaskRequest.user_id == user.id,
            TaskRequest.status == "approved",
            TaskRequest.ended_at == None,
        ).update({"ended_at": now_out, "status": "completed"})
        PREVIEW_FRAMES.pop(user.id, None)
        PREVIEW_META.pop(user.id, None)
        _LAST_FACE_SEEN.pop(user.id, None)
        try:
            face_id._last_match_at.pop(user.id, None)
        except Exception:
            pass
    db.commit()
    clocked_in = analytics.open_session(db, user.id) is not None
    summary = analytics.summarize(db, user.id, start, end)
    clocked_out_today = (
        not clocked_in
        and (
            db.query(WorkSession)
            .filter(
                WorkSession.user_id == user.id,
                WorkSession.clock_in >= start,
                WorkSession.clock_out.isnot(None),
            )
            .first()
            is not None
        )
    )
    return {
        "ok": True,
        "clocked_in": clocked_in,
        "clocked_out_today": clocked_out_today,
        "today": summary,
    }


@app.get("/api/agent/state")
def api_agent_state(username: str, token: str, db: Session = Depends(get_db)):
    if token != config.AGENT_TOKEN:
        return JSONResponse({"ok": False}, status_code=401)
    user = db.query(User).filter_by(username=username.strip().lower()).first()
    if not user:
        return JSONResponse({"ok": False}, status_code=404)
    analytics.close_overnight_sessions(db, user.id)
    return {
        "ok": True,
        "clocked_in": analytics.open_session(db, user.id) is not None,
    }


@app.get("/api/people")
def api_people_get(request: Request, db: Session = Depends(get_db)):
    if not require(request, db, "hr"):
        return JSONResponse({"ok": False}, status_code=401)
    rows = db.query(User).order_by(User.role, User.name).all()
    return {
        "ok": True,
        "people": [
            {
                "id": u.id,
                "username": u.username,
                "name": u.name,
                "role": u.role,
                "department": u.department,
            }
            for u in rows
        ],
    }


@app.post("/api/people")
def api_people_post(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    from passwords import hash_password

    if not require(request, db, "hr"):
        return JSONResponse({"ok": False}, status_code=401)
    username, username_err = normalize_username(payload.get("username") or "")
    name = str(payload.get("name") or "").strip()
    department = str(payload.get("department") or "").strip()
    password = str(payload.get("password") or "emp123")
    if not username or not name:
        return JSONResponse({"ok": False, "error": "Name and username are required."}, status_code=400)
    if username_err:
        return JSONResponse({"ok": False, "error": username_err}, status_code=400)
    if len(password) < 6:
        return JSONResponse({"ok": False, "error": "Password must be at least 6 characters."}, status_code=400)
    if db.query(User).filter_by(username=username).first():
        return JSONResponse({"ok": False, "error": "That username is already taken."}, status_code=409)
    pw_hash = hash_password(password)
    db.add(
        User(
            username=username,
            password=pw_hash,
            agent_password=pw_hash,
            name=name,
            role="employee",
            department=department,
        )
    )
    db.commit()
    return {"ok": True}


@app.post("/api/people/{user_id}/reset")
def api_people_reset(user_id: int, request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """HR sets a new website username/password. Agent password on the PC is left alone."""
    if not require(request, db, "hr"):
        return JSONResponse({"ok": False}, status_code=401)
    user = db.get(User, user_id)
    if not user:
        return JSONResponse({"ok": False, "error": "Person not found."}, status_code=404)
    if user.role == "hr" and user.id != request.session.get("user_id"):
        return JSONResponse({"ok": False, "error": "Cannot reset another HR account here."}, status_code=403)
    new_username = str(payload.get("username") or "").strip()
    new_password = str(payload.get("password") or "")
    if not new_username and not new_password:
        return JSONResponse(
            {"ok": False, "error": "Enter a new username and/or a new password."},
            status_code=400,
        )
    if new_username == user.username:
        new_username = ""
    err = apply_credential_updates(
        db,
        user,
        new_username=new_username or None,
        new_password=new_password or None,
    )
    if err:
        status = 409 if "taken" in err else 400
        return JSONResponse({"ok": False, "error": err}, status_code=status)
    # Do NOT change user.agent_password — installed agents keep working
    db.commit()
    db.refresh(user)
    return {"ok": True, "user": user_payload(user)}


@app.delete("/api/people/{user_id}")
def api_people_delete(user_id: int, request: Request, db: Session = Depends(get_db)):
    if not require(request, db, "hr"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    user = db.get(User, user_id)
    if not user:
        return JSONResponse({"ok": False, "error": "Person not found."}, status_code=404)
    if user.role != "employee":
        return JSONResponse({"ok": False, "error": "Only employee accounts can be deleted."}, status_code=403)

    # Clean up associated database records
    db.query(Heartbeat).filter_by(user_id=user.id).delete(synchronize_session=False)
    db.query(Alert).filter_by(user_id=user.id).delete(synchronize_session=False)
    db.query(WorkSession).filter_by(user_id=user.id).delete(synchronize_session=False)
    db.delete(user)
    db.commit()

    # Clean up saved face and foreground model files
    try:
        face_file = face_id.MODEL_DIR / f"user_{user_id}.npz"
        if face_file.is_file():
            face_file.unlink()
    except Exception:
        pass
    try:
        fg_file = AGENT_FG_DIR / f"fg_{user_id}.json"
        if fg_file.is_file():
            fg_file.unlink()
    except Exception:
        pass

    PREVIEW_FRAMES.pop(user_id, None)
    PREVIEW_META.pop(user_id, None)
    _LAST_FACE_SEEN.pop(user_id, None)
    try:
        face_id._last_match_at.pop(user_id, None)
    except Exception:
        pass

    return {"ok": True}


@app.post("/api/alerts/{alert_id}/seen")
def api_alert_seen(alert_id: int, request: Request, db: Session = Depends(get_db)):
    if not require(request, db, "hr"):
        return JSONResponse({"ok": False}, status_code=401)
    alert = db.get(Alert, alert_id)
    if alert:
        alert.seen = True
        db.commit()
    return {"ok": True}


# --- Movement / Task Request Endpoints ---
 
@app.post("/api/tasks/request")
def api_tasks_request(request: Request, payload: dict = Body(...), db: Session = Depends(get_db)):
    """Employee submits a request to step away from their desk for an official task / room meeting."""
    user = require(request, db)
    if not user:
        return JSONResponse({"ok": False, "error": "Unauthorized. Please log in again."}, status_code=401)

    reason = str(payload.get("reason") or "").strip()
    if not reason:
        return JSONResponse({"ok": False, "error": "Please provide a reason for stepping away."}, status_code=400)

    location = str(payload.get("location") or "").strip()
    try:
        expected_minutes = int(payload.get("expected_minutes") or 15)
    except (ValueError, TypeError):
        expected_minutes = 15
    expected_minutes = max(5, min(180, expected_minutes))

    try:
        # Self-healing: ensure TaskRequest table exists in database
        ensure_tables(db.get_bind())

        # Cancel any older pending requests
        db.query(TaskRequest).filter_by(user_id=user.id, status="pending").update({"status": "cancelled"})

        now = datetime.now(timezone.utc)
        task = TaskRequest(
            user_id=user.id,
            reason=reason,
            location=location,
            expected_minutes=expected_minutes,
            status="pending",
            requested_at=now,
        )
        db.add(task)

        # Notify HR via in-app alert
        loc_str = f" in {location}" if location else ""
        alert_msg = f"{user.name} requested away on task: {reason}{loc_str} ({expected_minutes}m)"
        db.add(Alert(user_id=user.id, message=alert_msg, created_at=now, seen=False))

        db.commit()
        db.refresh(task)

        # Trigger WhatsApp notification to Lead via WAHA
        waha.notify_lead_task_request_async(
            task_id=task.id,
            employee_name=user.name,
            department=user.department or "",
            reason=task.reason,
            location=task.location or "",
            expected_minutes=task.expected_minutes,
            requested_at=task.requested_at,
        )

        return {
            "ok": True,
            "task": {
                "id": task.id,
                "reason": task.reason,
                "location": task.location,
                "expected_minutes": task.expected_minutes,
                "status": task.status,
                "requested_at": iso(task.requested_at),
            },
        }
    except Exception as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": f"Database error: {str(exc)}"}, status_code=500)


@app.post("/api/tasks/{task_id}/end")
def api_tasks_end(task_id: int, request: Request, db: Session = Depends(get_db)):
    """Employee marks that they are back at their desk."""
    user = require(request, db)
    if not user:
        return JSONResponse({"ok": False, "error": "Unauthorized. Please log in."}, status_code=401)

    try:
        ensure_tables(db.get_bind())
        task = db.get(TaskRequest, task_id)
        if not task:
            return JSONResponse({"ok": False, "error": "Task not found."}, status_code=404)
        if user.role != "hr" and task.user_id != user.id:
            return JSONResponse({"ok": False, "error": "Unauthorized to end this task."}, status_code=403)

        now = datetime.now(timezone.utc)
        task.ended_at = now
        task.status = "completed"
        db.commit()
        return {"ok": True}
    except Exception as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/tasks/{task_id}/cancel")
def api_tasks_cancel(task_id: int, request: Request, db: Session = Depends(get_db)):
    """Employee cancels a pending request."""
    user = require(request, db)
    if not user:
        return JSONResponse({"ok": False, "error": "Unauthorized. Please log in."}, status_code=401)

    try:
        ensure_tables(db.get_bind())
        task = db.get(TaskRequest, task_id)
        if not task:
            return JSONResponse({"ok": False, "error": "Task not found."}, status_code=404)
        if user.role != "hr" and task.user_id != user.id:
            return JSONResponse({"ok": False, "error": "Unauthorized to cancel this task."}, status_code=403)

        task.status = "cancelled"
        db.commit()
        return {"ok": True}
    except Exception as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.get("/api/tasks/pending")
def api_tasks_pending(request: Request, db: Session = Depends(get_db)):
    """HR / Lead views all pending task requests."""
    if not require(request, db, "hr"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    try:
        ensure_tables(db.get_bind())
        pending = (
            db.query(TaskRequest)
            .filter(TaskRequest.status == "pending")
            .order_by(TaskRequest.requested_at.desc())
            .all()
        )
        results = []
        for t in pending:
            u = t.user
            results.append({
                "id": t.id,
                "user_id": t.user_id,
                "employee_name": u.name if u else "Unknown",
                "department": u.department if u else "",
                "reason": t.reason,
                "location": t.location,
                "expected_minutes": t.expected_minutes,
                "requested_at": iso(t.requested_at),
            })
        return {"ok": True, "pending": results}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc), "pending": []}, status_code=500)


@app.post("/api/tasks/{task_id}/approve")
def api_tasks_approve(task_id: int, request: Request, db: Session = Depends(get_db)):
    """Lead / HR approves a task request via dashboard."""
    hr_user = require(request, db, "hr")
    if not hr_user:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    try:
        ensure_tables(db.get_bind())
        task = db.get(TaskRequest, task_id)
        if not task:
            return JSONResponse({"ok": False, "error": "Task not found."}, status_code=404)
        if task.status != "pending":
            return JSONResponse({"ok": False, "error": f"Task is already {task.status}."}, status_code=400)

        now = datetime.now(timezone.utc)
        task.status = "approved"
        task.started_at = now
        task.approver_id = hr_user.id
        task.reviewed_at = now
        db.commit()
        if task.user:
            waha.notify_task_resolution_async(task.id, task.user.name, "approved")
        return {"ok": True}
    except Exception as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/tasks/{task_id}/reject")
def api_tasks_reject(task_id: int, request: Request, payload: dict = Body({}), db: Session = Depends(get_db)):
    """Lead / HR rejects a task request via dashboard."""
    hr_user = require(request, db, "hr")
    if not hr_user:
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    try:
        ensure_tables(db.get_bind())
        task = db.get(TaskRequest, task_id)
        if not task:
            return JSONResponse({"ok": False, "error": "Task not found."}, status_code=404)
        if task.status != "pending":
            return JSONResponse({"ok": False, "error": f"Task is already {task.status}."}, status_code=400)

        now = datetime.now(timezone.utc)
        task.status = "rejected"
        task.approver_id = hr_user.id
        task.reviewed_at = now
        task.rejection_reason = str(payload.get("reason") or "Declined by lead").strip()
        db.commit()
        if task.user:
            waha.notify_task_resolution_async(task.id, task.user.name, "rejected")
        return {"ok": True}
    except Exception as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


def waha_action_html(title: str, message: str, success: bool) -> str:
    """Clean mobile-friendly HTML confirmation screen for WhatsApp 1-tap approvals."""
    color = "#10b981" if success else "#ef4444"
    bg_color = "#f0fdf4" if success else "#fef2f2"
    border_color = "#bbf7d0" if success else "#fecaca"
    icon = (
        """<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="#10b981" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path><polyline points="22 4 12 14.01 9 11.01"></polyline></svg>"""
        if success
        else """<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="#ef4444" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg>"""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} — DeskTrack</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #f8fafc;
      color: #1e293b;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 1.5rem;
    }}
    .card {{
      background: #ffffff;
      border: 1px solid #e2e8f0;
      border-radius: 16px;
      padding: 2.25rem 1.75rem;
      max-width: 440px;
      width: 100%;
      text-align: center;
      box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.05), 0 8px 10px -6px rgba(0, 0, 0, 0.01);
    }}
    .icon-wrapper {{
      width: 76px;
      height: 76px;
      border-radius: 50%;
      background: {bg_color};
      border: 1px solid {border_color};
      display: inline-flex;
      align-items: center;
      justify-content: center;
      margin-bottom: 1.25rem;
    }}
    h1 {{ font-size: 1.35rem; font-weight: 700; color: #0f172a; margin-bottom: 0.75rem; }}
    p {{ font-size: 0.95rem; line-height: 1.55; color: #475569; margin-bottom: 1.5rem; }}
    .btn {{
      display: inline-block;
      width: 100%;
      padding: 0.75rem 1rem;
      background: #0f172a;
      color: #ffffff;
      text-decoration: none;
      font-weight: 600;
      border-radius: 10px;
      font-size: 0.95rem;
      transition: background 0.15s ease;
    }}
    .btn:hover {{ background: #1e293b; }}
    .footer {{ margin-top: 1.25rem; font-size: 0.78rem; color: #94a3b8; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon-wrapper">{icon}</div>
    <h1>{title}</h1>
    <p>{message}</p>
    <a href="{config.PUBLIC_URL}" class="btn">Open DeskTrack</a>
    <div class="footer">DeskTrack Automated Movement System</div>
  </div>
</body>
</html>"""


def is_preview_crawler(request: Request) -> bool:
    """Check if request comes from automated chat link preview crawlers."""
    ua = (request.headers.get("user-agent") or "").lower()
    return any(bot in ua for bot in ["whatsapp", "facebookexternalhit", "twitterbot", "slackbot", "telegrambot", "linkedinbot", "discordbot", "bot", "crawl", "spider"])


@app.get("/api/tasks/{task_id}/quick-approve", response_class=HTMLResponse)
def api_tasks_quick_approve(task_id: int, request: Request, token: str = "", db: Session = Depends(get_db)):
    """1-Click instant approval link clicked by Lead from WhatsApp."""
    if is_preview_crawler(request):
        # Do not mutate state when chat preview bots pre-fetch the link
        return HTMLResponse("""<!DOCTYPE html><html><head><meta charset="utf-8"><title>DeskTrack Movement Request</title></head><body><p>DeskTrack Movement Request</p></body></html>""")

    if not waha.verify_task_token(task_id, "approve", token):
        return HTMLResponse(waha_action_html("Invalid or Expired Link", "This approval link is invalid or has expired.", False), status_code=403)

    ensure_tables(db.get_bind())
    task = db.get(TaskRequest, task_id)
    if not task:
        return HTMLResponse(waha_action_html("Task Not Found", "The requested task could not be found.", False), status_code=404)

    emp_name = task.user.name if task.user else "Employee"
    if task.status == "approved":
        return HTMLResponse(waha_action_html("Already Approved", f"This movement request for <b>{emp_name}</b> was already approved earlier.", True))
    if task.status != "pending":
        return HTMLResponse(waha_action_html("Request Unavailable", f"This request is already marked as <b>{task.status}</b>.", False))

    now = datetime.now(timezone.utc)
    task.status = "approved"
    task.started_at = now
    task.reviewed_at = now
    db.commit()

    waha.notify_task_resolution_async(task.id, emp_name, "approved")
    return HTMLResponse(waha_action_html(
        "Movement Request Approved",
        f"<b>{emp_name}</b> is approved for <b>{task.expected_minutes} mins</b> ({task.reason}) in <b>{task.location or 'other room'}</b>.<br><br>Their time is now credited as official productive work.",
        True,
    ))


@app.get("/api/tasks/{task_id}/quick-reject", response_class=HTMLResponse)
def api_tasks_quick_reject(task_id: int, request: Request, token: str = "", db: Session = Depends(get_db)):
    """1-Click instant rejection link clicked by Lead from WhatsApp."""
    if is_preview_crawler(request):
        return HTMLResponse("""<!DOCTYPE html><html><head><meta charset="utf-8"><title>DeskTrack Movement Request</title></head><body><p>DeskTrack Movement Request</p></body></html>""")

    if not waha.verify_task_token(task_id, "reject", token):
        return HTMLResponse(waha_action_html("Invalid or Expired Link", "This link is invalid or has expired.", False), status_code=403)

    ensure_tables(db.get_bind())
    task = db.get(TaskRequest, task_id)
    if not task:
        return HTMLResponse(waha_action_html("Task Not Found", "The requested task could not be found.", False), status_code=404)

    emp_name = task.user.name if task.user else "Employee"
    if task.status != "pending":
        return HTMLResponse(waha_action_html("Request Unavailable", f"This request is already marked as <b>{task.status}</b>.", False))

    now = datetime.now(timezone.utc)
    task.status = "rejected"
    task.reviewed_at = now
    task.rejection_reason = "Declined via WhatsApp"
    db.commit()

    waha.notify_task_resolution_async(task.id, emp_name, "rejected")
    return HTMLResponse(waha_action_html(
        "Request Declined",
        f"The movement request for <b>{emp_name}</b> has been declined.",
        False,
    ))


@app.post("/api/webhooks/waha")
async def api_waha_webhook(request: Request, db: Session = Depends(get_db)):
    """Receives WhatsApp poll button votes and interactive replies from WAHA."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)

    event = body.get("event")
    payload = body.get("payload") or {}

    # 1. Handle Poll Button Clicks (Lead tapped "✅ Approve" or "❌ Decline")
    if event in ("poll.vote", "poll.vote.failed") or "vote" in payload:
        vote = payload.get("vote") or {}
        selected = vote.get("selectedOptions") or vote.get("selected") or []
        vote_str = " ".join(selected) if isinstance(selected, list) else str(selected)
        vote_lower = vote_str.lower()

        if "approve" in vote_lower or "✅" in vote_str:
            cmd = "approve"
        elif "decline" in vote_lower or "reject" in vote_lower or "❌" in vote_str:
            cmd = "reject"
        else:
            return {"ok": True, "ignored": "unrecognized vote option"}

        ensure_tables(db.get_bind())
        task = (
            db.query(TaskRequest)
            .filter(TaskRequest.status == "pending")
            .order_by(TaskRequest.requested_at.desc())
            .first()
        )
        if not task:
            return {"ok": True, "note": "no pending task"}

        now = datetime.now(timezone.utc)
        if cmd == "approve":
            task.status = "approved"
            task.started_at = now
            task.reviewed_at = now
            db.commit()
        else:
            task.status = "rejected"
            task.reviewed_at = now
            task.rejection_reason = "Declined via WhatsApp button"
            db.commit()
        return {"ok": True}

    # 2. Handle Text Messages (e.g. Lead typed "approve" or "reject")
    if event == "message" or "body" in payload:
        text = str(payload.get("body") or "").strip()
        from_phone = str(payload.get("from") or "")
        sender_clean = waha.clean_phone_number(from_phone)
        lead_phones = waha.get_lead_phone_numbers()

        # If lead phones are configured, only accept commands from authorized lead/HR
        if lead_phones and sender_clean not in lead_phones:
            return {"ok": True, "ignored": "unauthorized sender"}

        # Match commands:
        # Format 1: "APPROVE 15" or "REJECT 15" or "approve #1"
        # Format 2: "APPROVE", "APPROVED", "YES", "OK", "DONE", "YEP", "REJECT", "DECLINE", "NO"
        text_clean = text.strip()
        m_id = re.match(r"^(approve|approved|accept|accepted|yes|ok|done|yep|reject|rejected|decline|declined|no)\s*#?(\d+)$", text_clean, re.IGNORECASE)
        m_word = re.match(r"^(approve|approved|accept|accepted|yes|ok|done|yep|reject|rejected|decline|declined|no)$", text_clean, re.IGNORECASE)

        if m_id or m_word:
            ensure_tables(db.get_bind())
            cmd = (m_id.group(1) if m_id else m_word.group(1)).lower()
            if m_id:
                task_id = int(m_id.group(2))
                task = db.get(TaskRequest, task_id)
                if not task:
                    waha.send_whatsapp_message(sender_clean, f"❌ Task #{task_id} not found.")
                    return {"ok": True}
            else:
                # Auto-match latest pending request
                task = (
                    db.query(TaskRequest)
                    .filter(TaskRequest.status == "pending")
                    .order_by(TaskRequest.requested_at.desc())
                    .first()
                )
                if not task:
                    waha.send_whatsapp_message(sender_clean, "ℹ️ No pending movement requests found to approve or decline.")
                    return {"ok": True}

            emp_name = task.user.name if task.user else "Employee"
            if task.status != "pending":
                waha.send_whatsapp_message(sender_clean, f"ℹ️ Task #{task.id} for *{emp_name}* is already {task.status}.")
                return {"ok": True}

            now = datetime.now(timezone.utc)
            if cmd in ("approve", "approved", "accept", "accepted", "yes", "ok", "done", "yep"):
                task.status = "approved"
                task.started_at = now
                task.reviewed_at = now
                db.commit()
            else:
                task.status = "rejected"
                task.reviewed_at = now
                task.rejection_reason = "Declined via WhatsApp message"
                db.commit()

    return {"ok": True}



@app.get("/api/report")
def api_report(request: Request, day: str | None = None, db: Session = Depends(get_db)):
    if not require(request, db, "hr"):
        return JSONResponse({"ok": False}, status_code=401)
    try:
        chosen = analytics.parse_day(day)
    except ValueError:
        return JSONResponse({"ok": False, "error": "bad date"}, status_code=400)
    employees = db.query(User).filter_by(role="employee").order_by(User.name).all()
    team = [employee_card(db, emp, day=chosen) for emp in employees]
    return {
        "ok": True,
        "day": chosen.isoformat(),
        "is_today": analytics.is_today(chosen),
        "days": analytics.activity_days(db),
        "team": team,
    }


@app.get("/hr/export.csv")
def hr_export(request: Request, day: str | None = None, db: Session = Depends(get_db)):
    if not require(request, db, "hr"):
        return RedirectResponse("/login", status_code=302)
    try:
        chosen = analytics.parse_day(day)
    except ValueError:
        chosen = analytics.local_now().date()
    employees = db.query(User).filter_by(role="employee").order_by(User.name).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["day", "name", "department", "status", "seated", "active", "idle", "break_used", "work_apps", "other_apps", "useful_pct", "presence_pct", "tracked_apps"]
    )
    for emp in employees:
        card = employee_card(db, emp, day=chosen)
        t = card["today"]
        apps_summary = "; ".join([f"{a['app']} ({a['label']})" for a in t.get("apps", [])]) or "None"
        writer.writerow(
            [
                chosen.isoformat(),
                card["name"],
                card["department"],
                card["status"],
                t["seated"],
                t["active"],
                t["idle"],
                t.get("break_used", "0m"),
                t["work"],
                t["other"],
                t["useful_pct"],
                t.get("presence_pct", 0),
                apps_summary,
            ]
        )
    db.commit()
    stamp = chosen.isoformat()
    return Response(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=desktrack-{stamp}.csv"},
    )


@app.get("/assets/{file_path:path}")
def spa_assets(file_path: str):
    root = (DIST / "assets").resolve()
    target = (root / file_path).resolve()
    if not str(target).startswith(str(root)) or not target.is_file():
        return JSONResponse({"ok": False}, status_code=404)
    return FileResponse(target, headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.post("/api/hr/weekly-report/send")
async def hr_send_weekly_report_now(request: Request, db: Session = Depends(get_db)):
    """
    HR-only: Manually trigger the weekly WhatsApp report right now.
    Useful for testing or on-demand sends without waiting for Sunday.
    """
    user = require(request, db, "hr")
    if not user:
        return JSONResponse({"ok": False, "error": "HR access required"}, status_code=403)

    if not waha.is_waha_configured():
        return JSONResponse(
            {"ok": False, "error": "WAHA not configured. Set WAHA_API_URL and LEAD_WHATSAPP_PHONE in .env."},
            status_code=503,
        )

    # Fire in background so the HTTP request returns immediately
    threading.Thread(target=weekly_report.send_weekly_report, daemon=True).start()
    phones = waha.get_lead_phone_numbers()
    return JSONResponse({
        "ok": True,
        "message": f"Weekly report dispatch started — sending to {len(phones)} HR phone(s).",
        "phones": phones,
    })


@app.get("/api/hr/weekly-report/preview")
async def hr_preview_weekly_report(request: Request, db: Session = Depends(get_db)):
    """
    HR-only: Preview the weekly report message text without sending it.
    Returns the raw WhatsApp message that would be sent.
    """
    user = require(request, db, "hr")
    if not user:
        return JSONResponse({"ok": False, "error": "HR access required"}, status_code=403)

    try:
        message = weekly_report.build_weekly_report(db)
        return JSONResponse({"ok": True, "message": message})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.get("/{full_path:path}")
def spa(full_path: str):
    if full_path.startswith("api/") or full_path.startswith("hr/export") or full_path.startswith("docs"):
        return JSONResponse({"ok": False}, status_code=404)
    index = DIST / "index.html"
    if index.exists():
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
    return JSONResponse(
        {
            "ok": False,
            "error": "UI not built. In frontend/ run: npm install && npm run build",
            "dev": "http://127.0.0.1:5173",
        },
        status_code=503,
    )


if __name__ == "__main__":
    print(f"DeskTrack  {config.PUBLIC_URL}")
    if not config.PRODUCTION:
        print("UI (dev)   http://127.0.0.1:5173")
        print("HR         hr / hr123")
        print("Employee   saniya / emp123")
    uvicorn.run(
        "main:app",
        host=config.HOST,
        port=config.PORT,
        reload=config.RELOAD,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
