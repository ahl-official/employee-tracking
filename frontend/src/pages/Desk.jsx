import { useCallback, useEffect, useRef, useState } from "react";
import { ago, api, detectBrowserApp, detectDevice } from "../api";
import { Badge } from "../components/Badge";

function mapRect(x, y, w, h, fw, fh, cw, ch) {
  const scale = Math.min(cw / fw, ch / fh);
  const dw = fw * scale;
  const dh = fh * scale;
  const ox = (cw - dw) / 2;
  const oy = (ch - dh) / 2;
  const mx = fw - x - w;
  return { x: ox + mx * scale, y: oy + y * scale, w: w * scale, h: h * scale };
}

export default function Desk() {
  const videoRef = useRef(null);
  const overlayRef = useRef(null);
  const wrapRef = useRef(null);
  const streamRef = useRef(null);
  const meRef = useRef(null);
  const lastInput = useRef(Date.now());
  const lastPingAt = useRef(Date.now());
  const lastPresent = useRef(null);
  const lastMarks = useRef([]);
  const lastSize = useRef({ w: 640, h: 480 });
  const camTried = useRef(false);

  const [me, setMe] = useState(() => {
    try {
      const cached = sessionStorage.getItem("desktrack_me");
      if (cached) {
        const parsed = JSON.parse(cached);
        meRef.current = parsed;
        return parsed;
      }
    } catch {}
    return null;
  });
  const [initialLoading, setInitialLoading] = useState(() => !sessionStorage.getItem("desktrack_me"));
  const [camOn, setCamOn] = useState(false);
  const [emptyMsg, setEmptyMsg] = useState("Clock in — Chrome will ask to use your camera. Allow it.");
  const [face, setFace] = useState(() => {
    try {
      const cached = sessionStorage.getItem("desktrack_face");
      if (cached) return JSON.parse(cached);
    } catch {}
    return { loaded: false, enrolled: true, count: 0, needed: 2 };
  });
  const [faceMsg, setFaceMsg] = useState("");
  const [enrolling, setEnrolling] = useState(false);
  const [hideCamAlert, setHideCamAlert] = useState(false);
  const [hideFaceAlert, setHideFaceAlert] = useState(false);
  const [cameras, setCameras] = useState([]);
  const [cameraId, setCameraId] = useState(() => localStorage.getItem("desktrack_camera_id") || "");
  const [downloadingLauncher, setDownloadingLauncher] = useState(false);
  const [showTaskModal, setShowTaskModal] = useState(false);
  const [taskReason, setTaskReason] = useState("");
  const [taskLocation, setTaskLocation] = useState("");
  const [taskMinutes, setTaskMinutes] = useState(15);
  const [taskSubmitting, setTaskSubmitting] = useState(false);
  const [taskActionBusy, setTaskActionBusy] = useState(false);
  const [taskError, setTaskError] = useState("");
  const cameraIdRef = useRef(cameraId);
  cameraIdRef.current = cameraId;

  // Guarantee that "Connecting to desk..." / "Connecting..." button unfreezes even if network stalls
  useEffect(() => {
    const unfreezeTimer = setTimeout(() => {
      setInitialLoading(false);
    }, 3000);
    return () => clearTimeout(unfreezeTimer);
  }, []);

  // Auto-dismiss camera & face alerts after 6 seconds
  useEffect(() => {
    if (me?.clocked_in && camOn) {
      const timer = setTimeout(() => setHideCamAlert(true), 6000);
      return () => clearTimeout(timer);
    }
    setHideCamAlert(false);
  }, [me?.clocked_in, camOn]);

  useEffect(() => {
    if (face.enrolled) {
      const timer = setTimeout(() => setHideFaceAlert(true), 6000);
      return () => clearTimeout(timer);
    }
    setHideFaceAlert(false);
  }, [face.enrolled]);

  const submitTaskRequest = async (e) => {
    e?.preventDefault();
    if (!taskReason.trim()) {
      setTaskError("Please provide a reason or select one below.");
      return;
    }
    setTaskSubmitting(true);
    setTaskError("");
    try {
      const { ok, status, data } = await api("/api/tasks/request", {
        method: "POST",
        body: JSON.stringify({
          reason: taskReason.trim(),
          location: taskLocation.trim(),
          expected_minutes: Number(taskMinutes) || 15,
        }),
      });
      if (!ok) {
        const msg = (typeof data === "string" && data) || data?.error || data?.detail || `Failed to submit request (HTTP ${status || "error"}).`;
        setTaskError(msg);
      } else {
        setShowTaskModal(false);
        setTaskReason("");
        setTaskLocation("");
        setTaskMinutes(15);
        refresh();
      }
    } catch (err) {
      setTaskError("Could not connect to server: " + (err.message || err));
    } finally {
      setTaskSubmitting(false);
    }
  };

  const endTask = async (taskId) => {
    setTaskActionBusy(true);
    try {
      await api(`/api/tasks/${taskId}/end`, { method: "POST" });
      refresh();
    } finally {
      setTaskActionBusy(false);
    }
  };

  const cancelTask = async (taskId) => {
    setTaskActionBusy(true);
    try {
      await api(`/api/tasks/${taskId}/cancel`, { method: "POST" });
      refresh();
    } finally {
      setTaskActionBusy(false);
    }
  };

  const downloadLauncher = async () => {
    setDownloadingLauncher(true);
    try {
      const res = await fetch("/api/employee/download-launcher", {
        credentials: "include",
      });
      if (!res.ok) {
        throw new Error("Failed to generate setup file.");
      }
      const blob = await res.blob();
      const url = window.URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.setAttribute("download", "Connect-DeskTrack.bat");
      document.body.appendChild(link);
      link.click();
      link.parentNode.removeChild(link);
      window.URL.revokeObjectURL(url);
    } catch (err) {
      alert("Error generating the auto-installer file: " + (err.message || err));
    } finally {
      setDownloadingLauncher(false);
    }
  };



  const showCam = useCallback((on) => {
    setCamOn(on);
  }, []);

  const stopCamera = useCallback(() => {
    if (streamRef.current) {
      streamRef.current.getTracks().forEach((t) => t.stop());
      streamRef.current = null;
    }
    if (videoRef.current) videoRef.current.srcObject = null;
    showCam(false);
    const overlay = overlayRef.current;
    if (overlay) {
      const ctx = overlay.getContext("2d");
      ctx.clearRect(0, 0, overlay.width, overlay.height);
    }
  }, [showCam]);

  const drawOverlay = useCallback((present) => {
    const overlay = overlayRef.current;
    const wrap = wrapRef.current;
    const video = videoRef.current;
    if (!overlay || !wrap) return;
    overlay.width = wrap.clientWidth;
    overlay.height = wrap.clientHeight;
    const ctx = overlay.getContext("2d");
    ctx.clearRect(0, 0, overlay.width, overlay.height);
    if (!streamRef.current) return;
    const fw = lastSize.current.w || video?.videoWidth || 640;
    const fh = lastSize.current.h || video?.videoHeight || 480;
    const zone = mapRect(fw * 0.08, fh * 0.04, fw * 0.84, fh * 0.94, fw, fh, overlay.width, overlay.height);
    ctx.strokeStyle = "#22c55e";
    ctx.lineWidth = 3;
    ctx.strokeRect(zone.x, zone.y, zone.w, zone.h);
    lastMarks.current.forEach((m) => {
      const r = mapRect(m.x, m.y, m.w, m.h, fw, fh, overlay.width, overlay.height);
      ctx.strokeStyle = m.at_desk ? "#ef4444" : "#3b82f6";
      ctx.lineWidth = 3;
      ctx.strokeRect(r.x, r.y, r.w, r.h);
      ctx.font = "600 14px Segoe UI, sans-serif";
      ctx.fillStyle = m.at_desk ? "#ef4444" : "#3b82f6";
      ctx.fillText(m.at_desk ? (m.label || "You") : m.label || "Other", r.x, Math.max(18, r.y - 6));
    });
    ctx.font = "600 18px Segoe UI, sans-serif";
    ctx.fillStyle = present ? "#22c55e" : "#ef4444";
    ctx.fillText(present ? "Status: PRESENT" : "Status: ABSENT", 16, 32);
  }, []);

  const refreshCameraList = useCallback(async () => {
    if (!navigator.mediaDevices?.enumerateDevices) return [];
    const all = await navigator.mediaDevices.enumerateDevices();
    const cams = all.filter((d) => d.kind === "videoinput" && d.deviceId);
    setCameras(cams);
    return cams;
  }, []);

  const startCamera = useCallback(
    async (forceDeviceId) => {
      if (!navigator.mediaDevices?.getUserMedia) {
        const insecure = typeof window !== "undefined" && !window.isSecureContext;
        setEmptyMsg(
          insecure
            ? "Camera needs HTTPS (or localhost). Open DeskTrack over https://… — plain http://IP blocks the camera in Chrome."
            : "This browser cannot use the camera. Try Chrome or Edge."
        );
        showCam(false);
        return false;
      }
      if (streamRef.current) {
        streamRef.current.getTracks().forEach((t) => t.stop());
        streamRef.current = null;
      }
      if (videoRef.current) videoRef.current.srcObject = null;

      const wantId = forceDeviceId || cameraIdRef.current || "";
      const tryOpen = (video) => navigator.mediaDevices.getUserMedia({ video, audio: false });

      // Virtual cams (OBS etc.) often reject width/height — try bare deviceId first
      const attempts = [];
      if (wantId) {
        attempts.push({ deviceId: { exact: wantId } });
        attempts.push({ deviceId: { exact: wantId }, width: { ideal: 640 }, height: { ideal: 360 } });
        attempts.push({ deviceId: { ideal: wantId } });
      }
      attempts.push(true); // any camera
      attempts.push({ width: { ideal: 640 }, height: { ideal: 360 } });

      let stream = null;
      let lastErr = null;
      for (const video of attempts) {
        try {
          stream = await tryOpen(video);
          break;
        } catch (err) {
          lastErr = err;
          stream = null;
        }
      }

      if (!stream) {
        showCam(false);
        if (lastErr?.name === "NotAllowedError") {
          setEmptyMsg(
            "Camera was blocked. Click the camera icon in the address bar and allow access, then Clock in again."
          );
          alert("Please Allow camera access for this site, then click Clock in again.");
        } else {
          setEmptyMsg(
            "Could not open that camera. In OBS click Start Virtual Camera, close other apps using it, then Refresh list and try again."
          );
        }
        return false;
      }

      try {
        streamRef.current = stream;
        const cams = await refreshCameraList();
        const activeTrack = stream.getVideoTracks()[0];
        const activeId = activeTrack?.getSettings?.()?.deviceId || "";
        const activeLabel = cams.find((c) => c.deviceId === activeId)?.label || "";
        if (activeId) {
          setCameraId(activeId);
          cameraIdRef.current = activeId;
          localStorage.setItem("desktrack_camera_id", activeId);
        }
        if (activeTrack) {
          activeTrack.onended = () => {
            if (meRef.current?.clocked_in) {
              setEmptyMsg("Camera disconnected. Reconnecting…");
              setTimeout(() => {
                startCamera(cameraIdRef.current);
              }, 1200);
            }
          };
        }
        if (videoRef.current) {
          videoRef.current.srcObject = stream;
          await videoRef.current.play();
        }
        showCam(true);
        if (wantId && activeId && wantId !== activeId) {
          setEmptyMsg(
            `Could not open the selected camera — using ${activeLabel || "another camera"} instead. Start OBS Virtual Camera, then pick it again.`
          );
        } else {
          setEmptyMsg("Camera is on.");
        }
        return true;
      } catch (err) {
        stream.getTracks().forEach((t) => t.stop());
        streamRef.current = null;
        showCam(false);
        setEmptyMsg("Camera opened but could not play. Try Refresh list or another camera.");
        return false;
      }
    },
    [showCam, refreshCameraList]
  );

  async function onCameraChange(e) {
    const id = e.target.value;
    setCameraId(id);
    cameraIdRef.current = id;
    localStorage.setItem("desktrack_camera_id", id);
    camTried.current = true;
    await startCamera(id);
  }

  async function refreshCamerasClick() {
    // Re-list after user starts OBS/virtual cam — Chrome only sees devices that exist at allow-time
    const cams = await refreshCameraList();
    if (!cams.length) {
      await startCamera();
      return;
    }
    setFaceMsg("");
    if (cameraIdRef.current && cams.some((c) => c.deviceId === cameraIdRef.current)) {
      await startCamera(cameraIdRef.current);
    }
  }

  const refreshFace = useCallback(async () => {
    const { ok, data } = await api("/api/me/face");
    if (ok) {
      const faceData = { ...data, loaded: true };
      setFace(faceData);
      try {
        sessionStorage.setItem("desktrack_face", JSON.stringify(faceData));
      } catch {}
    }
  }, []);

  const refresh = useCallback(async () => {
    try {
      const { ok, status, data } = await api("/api/me");
      setInitialLoading(false);
      if (!ok) {
        if (status === 401) {
          window.location.href = "/login";
        }
        return;
      }
      meRef.current = data;
      setMe(data);
      try {
        sessionStorage.setItem("desktrack_me", JSON.stringify(data));
      } catch {}
      if (data.clocked_in && !streamRef.current) {
        camTried.current = true;
        startCamera(cameraIdRef.current);
      }
      if (!data.clocked_in && streamRef.current) stopCamera();
      if (!data.clocked_in) {
        setEmptyMsg("Clock in — Chrome will ask to use your camera. Allow it.");
      }
    } catch {
      setInitialLoading(false);
    }
  }, [startCamera, stopCamera]);

  async function enrollFaceOnce() {
    const video = videoRef.current;
    if (!streamRef.current || !video || video.readyState < 2) {
      const cam = await startCamera();
      if (!cam) {
        setFaceMsg("Allow the camera first, then enroll.");
        return;
      }
      await new Promise((r) => setTimeout(r, 600));
    }
    setEnrolling(true);
    setFaceMsg("Hold still — capturing your face…");
    try {
      for (let i = 0; i < 8; i++) {
        const v = videoRef.current;
        if (!v || v.readyState < 2) break;
        const shot = document.createElement("canvas");
        shot.width = v.videoWidth || 480;
        shot.height = v.videoHeight || 360;
        shot.getContext("2d").drawImage(v, 0, 0, shot.width, shot.height);
        const image = shot.toDataURL("image/jpeg", 0.7).split(",")[1];
        const { ok, data } = await api("/api/me/face/enroll", {
          method: "POST",
          body: JSON.stringify({ image }),
        });
        if (!ok) {
          setFaceMsg(data.error || "Could not enroll. Face the camera.");
          break;
        }
        setFace({
          enrolled: !!data.ready,
          count: data.count || 0,
          needed: data.needed ?? 0,
        });
        setFaceMsg(data.message || "Saved.");
        if (data.ready) {
          window.dispatchEvent(new Event("desktrack-face"));
          break;
        }
        await new Promise((r) => setTimeout(r, 350));
      }
      await refreshFace();
      window.dispatchEvent(new Event("desktrack-face"));
    } finally {
      setEnrolling(false);
    }
  }

  async function clearFace() {
    if (!confirm("Remove your enrolled face? Presence will not be identity-checked until you enroll again.")) return;
    await api("/api/me/face", { method: "DELETE", body: "{}" });
    setFaceMsg("Face enrollment cleared.");
    try {
      sessionStorage.removeItem("desktrack_face");
    } catch {}
    setFace({ loaded: true, enrolled: false, count: 0, needed: 2 });
    refreshFace();
    window.dispatchEvent(new Event("desktrack-face"));
  }

  async function toggleClock() {
    if (meRef.current?.clocked_out_today) {
      alert("You have already clocked out for today. Shift completed.");
      return;
    }
    const goingOut = !!meRef.current?.clocked_in;
    if (goingOut) {
      if (!confirm("Are you sure you want to clock out for today? You will not be able to clock back in until tomorrow.")) {
        return;
      }
      const { ok, data } = await api("/api/clock", {
        method: "POST",
        body: JSON.stringify({ action: "out" }),
      });
      if (!ok) {
        alert(data?.error || data || "Could not update.");
        return;
      }
      stopCamera();
      camTried.current = false;
      if (data) {
        const updated = {
          ...(meRef.current || {}),
          clocked_in: false,
          clocked_out_today: true,
          today: { ...(meRef.current?.today || {}), ...(data.today || {}) },
        };
        meRef.current = updated;
        setMe(updated);
        try {
          sessionStorage.setItem("desktrack_me", JSON.stringify(updated));
        } catch {}
      }
      await refresh();
      return;
    }
    const cam = await startCamera();
    if (!cam) return;
    const { ok, data } = await api("/api/clock", {
      method: "POST",
      body: JSON.stringify({ action: "in" }),
    });
    if (!ok) {
      alert(data?.error || data || "Could not update.");
      stopCamera();
      return;
    }
    // Apply timer snapshot from clock-in immediately (don't wait for next poll)
    if (data) {
      const updated = {
        ...(meRef.current || {}),
        clocked_in: true,
        clocked_out_today: false,
        today: { ...(meRef.current?.today || {}), ...(data.today || {}) },
      };
      meRef.current = updated;
      setMe(updated);
      try {
        sessionStorage.setItem("desktrack_me", JSON.stringify(updated));
      } catch {}
    }
    await refresh();
  }

  useEffect(() => {
    const bump = () => {
      lastInput.current = Date.now();
    };
    ["mousemove", "keydown", "click", "scroll"].forEach((ev) =>
      window.addEventListener(ev, bump, { passive: true })
    );
    const onVisible = () => {
      const gap = Math.floor((Date.now() - lastPingAt.current) / 1000);
      if (gap > 30) {
        lastInput.current = Date.now() - gap * 1000;
      } else {
        lastInput.current = Date.now();
      }
    };
    const onVisibility = () => {
      if (document.visibilityState === "visible") onVisible();
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("focus", onVisible);
    const onHide = () => stopCamera();
    window.addEventListener("pagehide", onHide);

    const onDeviceChange = async () => {
      const cams = await refreshCameraList();
      if (meRef.current?.clocked_in) {
        const currentTrack = streamRef.current?.getVideoTracks()[0];
        if (!currentTrack || currentTrack.readyState === "ended") {
          startCamera(cameraIdRef.current);
        }
      }
    };
    navigator.mediaDevices?.addEventListener("devicechange", onDeviceChange);

    if (meRef.current?.clocked_in && !streamRef.current) {
      camTried.current = true;
      startCamera(cameraIdRef.current);
    }
    refresh();
    refreshFace();
    const t1 = setInterval(refresh, 10000);
    const t2 = setInterval(async () => {
      const video = videoRef.current;
      if (!streamRef.current || !meRef.current?.clocked_in || !video || video.readyState < 2) return;
      const shot = document.createElement("canvas");
      shot.width = video.videoWidth || 640;
      shot.height = video.videoHeight || 480;
      shot.getContext("2d").drawImage(video, 0, 0, shot.width, shot.height);
      const image = shot.toDataURL("image/jpeg", 0.55).split(",")[1];
      try {
        const { data } = await api("/api/me/track", {
          method: "POST",
          body: JSON.stringify({
            image,
            idle_seconds: 0,
            app: detectBrowserApp(),
            window_title: document.title,
            device: detectDevice(),
          }),
        });
        lastPingAt.current = Date.now();
        if (data.present !== undefined) lastPresent.current = !!data.present;
        if (data.marks) lastMarks.current = data.marks;
        if (data.skipped === "dark_frame") lastMarks.current = [];
        if (data.width && data.height) lastSize.current = { w: data.width, h: data.height };
        if (data.today) {
          setMe((prev) => (prev ? { ...prev, today: { ...prev.today, ...data.today }, present: data.present ? 1 : 0 } : prev));
        }
      } catch {
        /* keep the live view even if one ping fails */
      }
      drawOverlay(lastPresent.current);
    }, 2500);
    const t3 = setInterval(() => drawOverlay(lastPresent.current), 300);
    return () => {
      ["mousemove", "keydown", "click", "scroll"].forEach((ev) => window.removeEventListener(ev, bump));
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("focus", onVisible);
      window.removeEventListener("pagehide", onHide);
      navigator.mediaDevices?.removeEventListener("devicechange", onDeviceChange);
      clearInterval(t1);
      clearInterval(t2);
      clearInterval(t3);
      stopCamera();
    };
  }, [refresh, refreshFace, stopCamera, drawOverlay]);

  function toggleFullscreen() {
    const wrap = wrapRef.current;
    if (!wrap) return;
    if (!document.fullscreenElement) {
      (wrap.requestFullscreen || wrap.webkitRequestFullscreen).call(wrap);
    } else {
      (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    }
  }

  const p = me;
  const today = p?.today || {};
  const maxAppSec = Math.max(...(today.apps || []).map((a) => a.seconds || 0), 1);
  const present = p?.present === 1 ? "yes" : p?.present === 0 ? "no" : "unknown";
  const seatClass = p?.present === 1 ? "yes" : p?.present === 0 ? "no" : "";

  let callout = "Clocked out. Click Clock in — the browser will ask to use your camera. Click Allow.";
  let calloutOk = false;
  if (initialLoading && !p) {
    callout = "Connecting to desk…";
    calloutOk = true;
  } else if (p?.clocked_out_today) {
    callout = "You have completed your shift and clocked out for today. Your daily work summary is saved above. See you tomorrow!";
    calloutOk = true;
  } else if (p?.active_task) {
    callout = `You are on an official task (${p.active_task.reason}). Desk alerts are paused and official work is being credited. Click "I'm Back at Desk" when you return.`;
    calloutOk = true;
  } else if (p?.clocked_in && camOn) {
    callout = "Camera is on for desk & presence tracking. Keep this browser tab open while you work. Clock out to turn it off.";
    calloutOk = true;
  } else if (p?.clocked_in) {
    callout = "You are clocked in. Click Clock in again if the camera is not showing, and Allow access.";
  }

  return (
    <>
      <header className="page">
        <h1>My desk</h1>
        <div className="actions">
          {p?.clocked_in && !p?.active_task && !p?.pending_task ? (
            <button
              type="button"
              className="btn-task-trigger"
              onClick={() => setShowTaskModal(true)}
            >
              📋 Step Away on Task
            </button>
          ) : null}
          {initialLoading && !p ? (
            <button type="button" disabled style={{ opacity: 0.6 }}>
              Connecting…
            </button>
          ) : p?.clocked_out_today ? (
            <button
              type="button"
              className="btn-shift-done"
              disabled
              title="Shift completed for today. Re-clock in is not permitted."
            >
              ✅ Shift Completed
            </button>
          ) : (
            <button type="button" onClick={toggleClock}>
              {p?.clocked_in ? "Clock out" : "Clock in"}
            </button>
          )}
        </div>
      </header>

      {p?.active_task ? (
        <div className="callout task-active-callout">
          <div className="task-banner-info">
            <span className="task-pulse-dot" />
            <div>
              <strong className="task-title">On Task: {p.active_task.reason}</strong>
              {p.active_task.location ? <span className="task-loc"> ({p.active_task.location})</span> : null}
              <div className="task-subtext">
                Approved by Lead · Expected: {p.active_task.expected_minutes}m · Camera alerts paused &amp; official work credited.
              </div>
            </div>
          </div>
          <button
            type="button"
            className="btn-back-desk"
            onClick={() => endTask(p.active_task.id)}
            disabled={taskActionBusy}
          >
            {taskActionBusy ? "Updating…" : "✓ I'm Back at Desk"}
          </button>
        </div>
      ) : p?.pending_task ? (
        <div className="callout task-pending-callout">
          <div className="task-banner-info">
            <span className="task-hourglass">⏳</span>
            <div>
              <strong className="task-title">Movement Request Pending: {p.pending_task.reason}</strong>
              {p.pending_task.location ? <span className="task-loc"> ({p.pending_task.location})</span> : null}
              <div className="task-subtext">
                Sent to Lead / HR for approval ({p.pending_task.expected_minutes}m). You can proceed once approved.
              </div>
            </div>
          </div>
          <button
            type="button"
            className="ghost btn-cancel-task"
            onClick={() => cancelTask(p.pending_task.id)}
            disabled={taskActionBusy}
          >
            Cancel Request
          </button>
        </div>
      ) : null}

      {/* Camera info callout (auto-dismisses after 6s when camera is running) */}
      {(!p?.clocked_in || !camOn || !hideCamAlert) && !p?.active_task ? (
        <div className={calloutOk ? "callout ok" : "callout"}>
          <span>{callout}</span>
          {p?.clocked_in && camOn ? (
            <button
              type="button"
              className="btn-alert-close"
              onClick={() => setHideCamAlert(true)}
              title="Dismiss alert"
            >
              ×
            </button>
          ) : null}
        </div>
      ) : null}

      {/* Face enrollment: ONLY show when server has loaded and explicitly confirms employee is not enrolled */}
      {face.loaded && !face.enrolled ? (
        <>
          <div className="callout face-needed">
            <strong>Face enrollment required.</strong> Click <em>Enroll face</em> below, allow the camera,
            and look at the screen until it says enrolled. Only your face will count as present.
          </div>
          <div className="card face-card">
            <h2>Your face (identity)</h2>
            <p className="hint">
              Enroll once so only <strong>you</strong> count as present. Someone else at your desk will not count.
            </p>
            <p className="face-status">
              Not enrolled yet — need about {face.needed || 2} face samples.
            </p>
            {faceMsg ? <p className="hint">{faceMsg}</p> : null}
            <div className="actions">
              <button type="button" onClick={enrollFaceOnce} disabled={enrolling}>
                {enrolling ? "Enrolling…" : "Enroll face"}
              </button>
            </div>
          </div>
        </>
      ) : face.enrolled && !hideFaceAlert ? (
        <div className="callout ok face-done">
          <span>Face enrolled — identity check is on.</span>
          <div style={{ display: "flex", gap: "12px", alignItems: "center" }}>
            <button type="button" className="linkish" onClick={clearFace}>
              Clear &amp; re-enroll
            </button>
            <button
              type="button"
              className="btn-alert-close"
              onClick={() => setHideFaceAlert(true)}
              title="Dismiss alert"
            >
              ×
            </button>
          </div>
        </div>
      ) : null}
      <div className="kpis">
        <div className="kpi">
          <span>Status</span>
          <strong>
            <Badge status={p?.status} />
          </strong>
        </div>
        <div className="kpi">
          <span title="Face visible while clocked in">Seated</span>
          <strong>{today.seated || "—"}</strong>
        </div>
        <div className="kpi">
          <span title="Total time apps were in use while clocked in (except lock screen)">
            Active (apps)
          </span>
          <strong>{today.active || "—"}</strong>
        </div>
        <div className="kpi">
          <span title="Daily break allowance remaining out of 1h">Break left</span>
          <strong>{today.break_left || "1h"}</strong>
        </div>
        <div className="kpi">
          <span title="Unapproved away time exceeding 1h break allowance">Idle</span>
          <strong>{today.idle || "—"}</strong>
        </div>
        <div className="kpi">
          <span title="(Seated + approved tasks) ÷ 9h workday">Presence %</span>
          <strong>{today.presence_pct != null ? `${today.presence_pct}%` : "—"}</strong>
        </div>
      </div>
      <div className="desk-grid">
        <section className="monitor-card card">
          <div className="monitor-head">
            <h2>Live monitoring</h2>
            <div className="cam-pick-row">
              <label className="cam-pick">
                Camera
                <select value={cameraId} onChange={onCameraChange} disabled={!cameras.length && !camOn}>
                  {!cameras.length ? <option value="">Allow camera to list devices…</option> : null}
                  {cameras.map((c, i) => (
                    <option key={c.deviceId} value={c.deviceId}>
                      {c.label || `Camera ${i + 1}`}
                    </option>
                  ))}
                </select>
              </label>
              <button type="button" className="ghost cam-refresh" onClick={refreshCamerasClick}>
                Refresh list
              </button>
              {face.enrolled ? (
                <button type="button" className="ghost cam-reenroll" onClick={clearFace} title="Re-enroll your face">
                  Re-enroll face
                </button>
              ) : null}
            </div>
          </div>
          <p className="hint cam-hint">
            If OBS is listed but won’t open: in OBS click <strong>Start Virtual Camera</strong>, close Zoom/Teams/Camera
            app if open, then click <em>Refresh list</em> and select OBS again. Virtual cams often fail if resolution is
            forced — DeskTrack now opens them without that.
          </p>
          <div className="video-wrap" ref={wrapRef} title="Click for fullscreen" onClick={toggleFullscreen}>
            <video ref={videoRef} className={camOn ? "on" : ""} autoPlay playsInline muted />
            <canvas ref={overlayRef} />
            {!camOn ? <p className="muted">{emptyMsg}</p> : null}
            <span className="fs-hint">Click for fullscreen</span>
          </div>
          <p className="legend">
            <span className="leg">
              <span className="dot green" />
              Desk zone
            </span>
            <span className="leg">
              <span className="dot red" />
              At desk
            </span>
            <span className="leg">
              <span className="dot blue" />
              Outside
            </span>
            <span className="leg hint">Click for fullscreen</span>
          </p>
        </section>
        <div className="side">
          <article className="card now-card">
            <h2>Right now</h2>
            <div className="now-grid">
              <div className="now-row">
                <span>In seat</span>
                <b className={`seat ${seatClass}`}>{present}</b>
              </div>
              <div className="now-row">
                <span>Device</span>
                <b>{p?.device || "—"}</b>
              </div>
              <div className="now-row">
                <span>App</span>
                <b title={p?.app || ""}>{p?.app || "—"}</b>
              </div>
              <div className="now-row">
                <span>PC</span>
                <b>{p?.status === "inactive" ? "idle (sleep)" : "awake"}</b>
              </div>
            </div>
            <p className="now-title" title={p?.window_title || ""}>
              {p?.window_title || "No window title"}
            </p>
            <p className="now-ago">{ago(p?.updated)}</p>
          </article>
          <article className="card connect-card">
            <div className="connect-head">
              <h2>Workstation Tabs & Apps</h2>
              {p?.agent_apps ? (
                <span className="badge-connected">● Active</span>
              ) : (
                <span className="badge-not-connected">Single tab only</span>
              )}
            </div>
            {p?.agent_apps ? (
              <p className="hint" style={{ margin: "0.2rem 0 0" }}>
                Active: Tracking all open browser tabs (WhatsApp, GitHub, Figma) and PC apps automatically.
              </p>
            ) : (
              <>
                <p className="hint" style={{ margin: "0.2rem 0 0.5rem" }}>
                  Currently only tracking this tab. To track all other open tabs (WhatsApp, GitHub, Figma) and desktop apps:
                </p>
                <button
                  type="button"
                  className="btn-download-launcher"
                  onClick={downloadLauncher}
                  disabled={downloadingLauncher}
                >
                  {downloadingLauncher ? "Connecting…" : "⚡ 1-Click Connect All Tabs"}
                </button>
                <p className="hint" style={{ marginTop: "0.5rem", fontSize: "0.78rem", lineHeight: 1.4 }}>
                  Click above, then click the downloaded file in your browser. All setup is done automatically without asking for any inputs.
                </p>
              </>
            )}
          </article>
          <article className="card apps-card">
            <div className="apps-card-header">
              <h2>Activity today</h2>
              {(today.apps || []).length > 0 && (
                <span className="apps-count">{(today.apps || []).length} active</span>
              )}
            </div>
            <p className="hint apps-hint">
              Browser activity and desk presence while clocked in.
            </p>
            <div className="apps-scroll-wrap">
              <ul className="apps">
                {(today.apps || []).length ? (
                  today.apps.map((a) => (
                    <li key={a.app}>
                      <div>
                        <span className="app-name-text" title={a.app}>{a.app}</span>
                        <span className="bar">
                          <i style={{ width: `${Math.round(((a.seconds || 0) / maxAppSec) * 100)}%` }} />
                        </span>
                      </div>
                      <span className="app-time-label">{a.label}</span>
                    </li>
                  ))
                ) : (
                  <li className="apps-empty">
                    {p?.clocked_in ? "Tracking activity… Open your browser tabs or apps." : "Clock in to start tracking."}
                  </li>
                )}
              </ul>
            </div>
          </article>
        </div>
      </div>

      {showTaskModal && (
        <div className="modal-backdrop" onClick={() => !taskSubmitting && setShowTaskModal(false)}>
          <div className="modal-card task-modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-head">
              <h2>📋 Step Away on Official Task</h2>
              <button
                type="button"
                className="modal-close"
                onClick={() => setShowTaskModal(false)}
                disabled={taskSubmitting}
              >
                ✕
              </button>
            </div>
            <p className="hint" style={{ margin: "0.2rem 0 1rem" }}>
              Going to another room, meeting, or client call? Submit a quick request to your lead. Once approved, this time is credited as official work and does not deduct from your break allowance.
            </p>

            <form onSubmit={submitTaskRequest} className="task-form">
              {taskError ? <div className="error-banner">{taskError}</div> : null}

              <label className="field-label">
                Task / Reason *
                <input
                  type="text"
                  placeholder="e.g. Conference room meeting, client call..."
                  value={taskReason}
                  onChange={(e) => setTaskReason(e.target.value)}
                  autoFocus
                  required
                />
              </label>

              <div className="task-presets">
                <span className="preset-label">Quick select:</span>
                {[
                  "Conference Room Meeting",
                  "Client Call",
                  "Discussion with Lead",
                  "Hardware / Lab Task",
                  "Warehouse / Printing",
                ].map((preset) => (
                  <button
                    key={preset}
                    type="button"
                    className={`preset-pill ${taskReason === preset ? "selected" : ""}`}
                    onClick={() => setTaskReason(preset)}
                  >
                    {preset}
                  </button>
                ))}
              </div>

              <div className="form-row-2">
                <label className="field-label">
                  Room / Location (Optional)
                  <input
                    type="text"
                    placeholder="e.g. Room 2, Cabin B, Lab..."
                    value={taskLocation}
                    onChange={(e) => setTaskLocation(e.target.value)}
                  />
                </label>

                <label className="field-label">
                  Expected Duration
                  <select
                    value={taskMinutes}
                    onChange={(e) => setTaskMinutes(Number(e.target.value))}
                  >
                    <option value={10}>10 minutes</option>
                    <option value={15}>15 minutes</option>
                    <option value={20}>20 minutes</option>
                    <option value={30}>30 minutes</option>
                    <option value={45}>45 minutes</option>
                    <option value={60}>1 hour</option>
                    <option value={90}>1.5 hours</option>
                    <option value={120}>2 hours</option>
                  </select>
                </label>
              </div>

              <div className="modal-actions">
                <button
                  type="button"
                  className="ghost"
                  onClick={() => setShowTaskModal(false)}
                  disabled={taskSubmitting}
                >
                  Cancel
                </button>
                <button type="submit" className="btn-primary" disabled={taskSubmitting}>
                  {taskSubmitting ? "Sending Request…" : "Send to Lead for Approval"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </>
  );
}
