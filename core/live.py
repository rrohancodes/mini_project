"""Live multi-camera WebSocket session orchestration, alert push bus, and offline watchdog.

WebSocket Contract (`WS /ws/camera/{camera_id}?token=<jwt>`):
  - Client sends raw binary JPEG frames OR JSON `{ "type": "frame", "jpeg_b64": "..." }`.
  - Server stores ONLY the latest unprocessed frame per camera (dropping older queued frames
    so latency remains bounded even under slow T4 GPU loads).
  - Server processes the frame via that camera's isolated `CrowdAnalyzer` instance (while sharing
    one global YOLO detector lock across all cameras) and returns compact JSON:
      {
        "type": "telemetry",
        "camera_id": "...", "role": "gate" | "hall",
        "frame_no": int, "timestamp_s": float,
        "count": int, "capacity": int, "occupancy_ratio": float,
        "peak_density": float, "risk_level": "LOW|MEDIUM|HIGH|CRITICAL",
        "median_speed": float | null, "fps": float,
        "boxes": [{"id": int, "norm_bbox": [x1,y1,x2,y2], "speed_bh": float|null, "falling": bool, ...}],
        "pose_keypoints": [{"track_id": int, "points": [[nx,ny],...], "angle": float}],
        "density_grid": [[float, ...]],  # 18x32 normalized grid
        "gate": {"in": int, "out": int, "inside": int, "net": int} | null,
        "active_alerts": [str, ...],
        "dropped_frames": int
      }
  - If the camera is configured with `source_type == "simulated"` and `?stream=1`, a server task
    feeds frames from the configured video file (`test.mp4` or uploaded video) at real-time speed
    through the identical `CrowdAnalyzer` pipeline and sends `"frame_b64"` alongside `"telemetry"`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

import cv2
import numpy as np
from fastapi import WebSocket

from core.analytics import get_analytics_summary
from core.config import BASE_DIR, DEMO_VIDEOS_DIR, LEGACY_UPLOADS_DIR, LOW_POWER_MODE, SNAPSHOTS_DIR, UPLOADS_DIR, resolve_demo_video_path
from core.db import (
    db_company_owns_upload,
    db_create_alert,
    db_get_camera,
    db_get_venue_status,
    db_insert_occupancy_sample,
    db_latch_hall_baseline,
    db_list_cameras,
    db_resolve_alerts_by_type,
    db_set_camera_runtime,
    utc_now_iso,
)
from core.fall import FallDetector
from core.gate import GateCounter
from core.search import PersonIndexer
from crowd_density import CrowdAnalyzer

CAMERA_OFFLINE_SECS = float(os.environ.get("CAMERA_OFFLINE_SECS", "15.0"))
ALERT_COOLDOWN_SECS = float(os.environ.get("ALERT_COOLDOWN_SECS", "30.0"))


def _map_alert_type(alert_name: str) -> str:
    u = (alert_name or "").upper()
    if "FALL" in u:
        return "fall"
    if "80%" in u or "CAPACITY WARNING" in u:
        return "capacity_warning"
    if "OVER CAPACITY" in u:
        return "over_capacity"
    if "DENSITY" in u:
        return "high_density"
    if "STALLED" in u:
        return "crowd_stalled"
    if "RUNNING" in u or "SURGE" in u:
        return "running"
    if "OFFLINE" in u:
        return "camera_offline"
    return "high_density"


def resolve_simulated_video(source_ref: str, company_id: Optional[str] = None) -> Optional[Path]:
    """Safely resolve a simulated camera's video path scoped by tenant & approved demo clips.

    Prevents cross-tenant reads from `UPLOADS_DIR` or arbitrary filesystem traversal:
      - `demo_videos/gate.mp4` / `gate.mp4` / `demo:gate` -> `DEMO_VIDEOS_DIR/gate.mp4` (or `test.mp4` fallback)
      - `demo_videos/hall.mp4` / `hall.mp4` / `demo:hall` -> `DEMO_VIDEOS_DIR/hall.mp4` (or `test.mp4` fallback)
      - `test.mp4` (or empty) -> bundled `test.mp4`
      - `<job_id>.mp4` -> ONLY if `company_id` owns that `job_id` in SQLite `jobs`
    """
    raw = (source_ref or "test.mp4").strip()
    norm = raw.replace("\\", "/").lower()

    if norm in ("demo:gate", "demo_videos/gate.mp4", "gate.mp4") or norm.endswith("/demo_videos/gate.mp4"):
        p, _ = resolve_demo_video_path("gate")
        return p if p.exists() else None
    if norm in ("demo:hall", "demo_videos/hall.mp4", "hall.mp4") or norm.endswith("/demo_videos/hall.mp4"):
        p, _ = resolve_demo_video_path("hall")
        return p if p.exists() else None
    if norm in ("", "test.mp4") or Path(raw).resolve() == (BASE_DIR / "test.mp4").resolve():
        p = BASE_DIR / "test.mp4"
        return p if p.exists() else None

    fname = Path(raw).name
    # Allow explicit file inside configured DEMO_VIDEOS_DIR
    demo_candidate = (DEMO_VIDEOS_DIR / fname).resolve()
    try:
        if demo_candidate.is_relative_to(DEMO_VIDEOS_DIR.resolve()) and demo_candidate.exists() and demo_candidate.is_file():
            return demo_candidate
    except Exception:
        pass

    # Tenant-owned uploads/outputs ONLY
    if company_id and db_company_owns_upload(fname, company_id):
        for folder in (UPLOADS_DIR, LEGACY_UPLOADS_DIR):
            cand = (folder / fname).resolve()
            if cand.exists() and cand.is_file():
                return cand

    return None


class AlertPushHub:
    """Thread-safe per-company WebSocket fan-out for real-time alerts and KPI snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: Dict[str, Set[WebSocket]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def register(self, company_id: str, ws: WebSocket) -> None:
        with self._lock:
            self._clients.setdefault(company_id, set()).add(ws)

    def unregister(self, company_id: str, ws: WebSocket) -> None:
        with self._lock:
            conns = self._clients.get(company_id)
            if conns:
                conns.discard(ws)
                if not conns:
                    self._clients.pop(company_id, None)

    async def broadcast(self, company_id: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            conns = list(self._clients.get(company_id, ()))
        if not conns:
            return
        msg = json.dumps(payload)
        dead: list[WebSocket] = []
        for ws in conns:
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        if dead:
            with self._lock:
                group = self._clients.get(company_id)
                if group:
                    for ws in dead:
                        group.discard(ws)

    def broadcast_threadsafe(self, company_id: str, payload: Dict[str, Any]) -> None:
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self.broadcast(company_id, payload), self._loop)


alert_hub = AlertPushHub()
_venue_alert_cooldown: Dict[str, float] = {}


def evaluate_venue_capacity_alerts(
    company_id: str,
    camera_id: Optional[str] = None,
    broadcast: bool = True,
) -> Dict[str, Any]:
    """Evaluate venue-wide capacity state machine, create/auto-resolve alerts, and push WS status."""
    venue = db_get_venue_status(company_id)
    now_m = time.monotonic()
    inside = venue["inside"]
    cap = venue["capacity"]
    state = venue["state"]

    if state == "FULL":
        over = venue["over_by"]
        msg = (
            f"Over capacity: {inside}/{cap} inside (Venue FULL)"
            if over == 0
            else f"Capacity exceeded by {over} ({inside}/{cap} inside)"
        )
        last_t = _venue_alert_cooldown.get(f"{company_id}:full", 0.0)
        row = db_create_alert(
            company_id=company_id,
            camera_id=camera_id,
            alert_type="over_capacity",
            severity="critical",
            message=msg,
            source_name="Venue Capacity",
            metadata={"inside": inside, "capacity": cap, "over_by": over},
        )
        created = not bool(row.get("deduplicated"))
        if broadcast and (created or now_m - last_t >= ALERT_COOLDOWN_SECS):
            _venue_alert_cooldown[f"{company_id}:full"] = now_m
            alert_hub.broadcast_threadsafe(company_id, {"type": "alert" if created else "alert_updated", "alert": row})
    elif state == "WARNING":
        resolved_full = db_resolve_alerts_by_type(company_id, "over_capacity")
        msg = f"Approaching capacity: {inside}/{cap} ({venue['pct']}%)"
        last_t = _venue_alert_cooldown.get(f"{company_id}:warn", 0.0)
        row = db_create_alert(
            company_id=company_id,
            camera_id=camera_id,
            alert_type="capacity_warning",
            severity="warning",
            message=msg,
            source_name="Venue Capacity",
            metadata={"inside": inside, "capacity": cap, "pct": venue["pct"]},
        )
        created = not bool(row.get("deduplicated"))
        if broadcast and (created or now_m - last_t >= ALERT_COOLDOWN_SECS):
            _venue_alert_cooldown[f"{company_id}:warn"] = now_m
            alert_hub.broadcast_threadsafe(company_id, {"type": "alert" if created else "alert_updated", "alert": row})
        if broadcast and resolved_full > 0:
            alert_hub.broadcast_threadsafe(company_id, {"type": "alerts_resolved", "alert_type": "over_capacity"})
    else:
        r1 = db_resolve_alerts_by_type(company_id, "over_capacity")
        r2 = db_resolve_alerts_by_type(company_id, "capacity_warning")
        if broadcast and (r1 > 0 or r2 > 0):
            alert_hub.broadcast_threadsafe(company_id, {"type": "alerts_resolved", "alert_type": "over_capacity"})

    if broadcast:
        alert_hub.broadcast_threadsafe(company_id, {"type": "venue_status", "venue": venue})
    return venue


class CameraSession:
    """Isolated runtime state for a single live or simulated camera stream."""

    def __init__(
        self,
        cam_cfg: Dict[str, Any],
        *,
        mock_mode: bool = False,
        detector_fn: Optional[Callable[[np.ndarray], np.ndarray]] = None,
    ) -> None:
        self.cam_cfg = cam_cfg
        self.camera_id: str = cam_cfg["id"]
        self.company_id: str = cam_cfg["company_id"]
        self.name: str = cam_cfg["name"]
        self.role: str = cam_cfg.get("role", "hall")
        self.mock_mode = mock_mode

        gate_counter = GateCounter.from_config(cam_cfg.get("counting_line")) if self.role == "gate" else None
        fall_detector = FallDetector(
            sensitivity=float(cam_cfg.get("fall_sensitivity", 0.60)),
            frame_interval=4,
            max_crops_per_frame=4,
        )
        person_indexer = PersonIndexer(
            source_type="camera",
            source_name=self.name,
            camera_id=self.camera_id,
            interval_secs=1.0,
            mock_mode=mock_mode,
        )

        live_model = os.environ.get("CROWDWATCH_LIVE_MODEL", "yolov8n.pt" if LOW_POWER_MODE else "yolov8s.pt")
        live_imgsz = 480 if LOW_POWER_MODE else 640
        self.analyzer = CrowdAnalyzer(
            camera_id=self.camera_id,
            company_id=self.company_id,
            role=self.role,
            model_name=live_model if not mock_mode else "yolov8m.pt",
            conf=float(cam_cfg.get("conf", 0.25)),
            imgsz=live_imgsz,
            density_alert=float(cam_cfg.get("density_alert", 0.66)),
            capacity=int(cam_cfg.get("capacity", 50)),
            src_fps=10.0,
            mock_mode=mock_mode,
            gate_counter=gate_counter,
            fall_detector=fall_detector,
            person_indexer=person_indexer,
            detector_fn=detector_fn,
        )

        # Latest-frame slot (drop older queued frames cleanly)
        self._slot_lock = threading.Lock()
        self._latest_frame: Optional[bytes] = None
        self._dropped_frames = 0
        self.last_frame_mono: float = 0.0
        self.last_sample_mono: float = 0.0
        self.last_db_sync_mono: float = 0.0
        self._last_alert_mono: Dict[str, float] = {}
        self._hall_baseline_seeded: bool = False
        self._last_venue: Optional[Dict[str, Any]] = None
        self.is_online: bool = False

    def refresh_config(self, cam_cfg: Dict[str, Any]) -> None:
        """Apply live camera setting changes cleanly without resetting counters unnecessarily."""
        self.cam_cfg = cam_cfg
        self.name = cam_cfg["name"]
        new_role = cam_cfg.get("role", "hall")
        self.role = new_role
        self.analyzer.role = new_role
        self.analyzer.capacity = int(cam_cfg.get("capacity", 50))
        self.analyzer.density_alert = float(cam_cfg.get("density_alert", 0.66))
        self.analyzer.conf = float(cam_cfg.get("conf", 0.25))
        if self.analyzer.fall_detector:
            self.analyzer.fall_detector.sensitivity = float(cam_cfg.get("fall_sensitivity", 0.60))
        if new_role == "gate":
            if self.analyzer.gate_counter is None:
                self.analyzer.gate_counter = GateCounter.from_config(cam_cfg.get("counting_line"))
            else:
                self.analyzer.gate_counter.update_line(cam_cfg.get("counting_line") or {})
        else:
            self.analyzer.gate_counter = None

    def push_latest_bytes(self, jpeg_bytes: bytes) -> None:
        with self._slot_lock:
            if self._latest_frame is not None:
                self._dropped_frames += 1
            self._latest_frame = jpeg_bytes

    def pop_latest_bytes(self) -> Tuple[Optional[bytes], int]:
        with self._slot_lock:
            b = self._latest_frame
            self._latest_frame = None
            dropped = self._dropped_frames
            return b, dropped

    def process_bgr_frame(self, frame: np.ndarray, dropped_frames: int = 0) -> Dict[str, Any]:
        """Run CrowdAnalyzer on one frame, persist snapshots/alerts/samples, and emit compact JSON."""
        now_mono = time.monotonic()
        self.last_frame_mono = now_mono
        ts_rel = round(self.analyzer.frame_no / max(self.analyzer.src_fps, 1.0), 2)
        res = self.analyzer.process_frame(frame, timestamp_s=ts_rel, draw=False, include_grid=True)

        # Persist START alerts + snapshots with per-(camera, type) cooldown + server dedupe
        for ev in res.get("triggered_events", []):
            if ev.get("state") != "START":
                continue
            alert_type = ev.get("alert_type") or _map_alert_type(ev.get("alert", ""))
            last_t = self._last_alert_mono.get(alert_type, -1e9)
            if (now_mono - last_t) < ALERT_COOLDOWN_SECS:
                continue
            self._last_alert_mono[alert_type] = now_mono

            snap_name = f"snap_{self.company_id}_{uuid.uuid4().hex[:10]}.jpg"
            snap_file = SNAPSHOTS_DIR / snap_name
            try:
                vis = frame.copy()
                if ev.get("bbox"):
                    x1, y1, x2, y2 = ev["bbox"]
                    cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 0, 255), 3)
                cv2.imwrite(str(snap_file), vis, [cv2.IMWRITE_JPEG_QUALITY, 80])
                snap_ref = snap_name
            except Exception:
                snap_ref = None

            created = db_create_alert(
                company_id=self.company_id,
                alert_type=alert_type,
                severity=ev.get("severity", "warning"),
                message=ev.get("alert", "Crowd anomaly detected"),
                camera_id=self.camera_id,
                source_name=self.name,
                snapshot_path=snap_ref,
                metadata={"camera_role": self.role, "timestamp_s": ev.get("time_s"), "count": res["count"]},
            )
            created["snapshot_url"] = f"/api/snapshots/{created['id']}" if created.get("snapshot_path") else None
            ev_ws_type = "alert_updated" if created.get("deduplicated") else "alert"
            alert_hub.broadcast_threadsafe(
                self.company_id,
                {"type": ev_ws_type, "alert": created, "summary": get_analytics_summary(self.company_id)},
            )

        # Persist occupancy & gate sample every ~2 seconds
        if now_mono - self.last_sample_mono >= 2.0:
            self.last_sample_mono = now_mono
            g = res.get("gate") or {}
            db_insert_occupancy_sample(
                company_id=self.company_id,
                camera_id=self.camera_id,
                headcount=res["count"],
                peak_density=res["peak_density"],
                median_speed=res["median_speed"],
                gate_in=int(g.get("in", 0)),
                gate_out=int(g.get("out", 0)),
                gate_inside=int(g.get("inside", 0)),
            )

        if self._last_venue is None:
            try:
                self._last_venue = db_get_venue_status(self.company_id)
            except Exception:
                self._last_venue = None

        # Auto-seed initial venue starting_count from first Hall frame count (only if not latched yet)
        if self.role == "hall" and not self._hall_baseline_seeded and res["frame_no"] >= 3 and res["count"] > 0:
            self._hall_baseline_seeded = True
            self._last_venue = db_latch_hall_baseline(
                self.company_id,
                res["count"],
                actor_email=f"camera:{self.name}",
                reason=f"Initial Hall count detected ({res['count']})",
                force=False,
            )
            self._last_venue = evaluate_venue_capacity_alerts(self.company_id, camera_id=self.camera_id, broadcast=True)

        # Update camera runtime row every ~1 second
        if not self.is_online or (now_mono - self.last_db_sync_mono >= 1.0):
            self.is_online = True
            self.last_db_sync_mono = now_mono
            db_set_camera_runtime(
                self.camera_id,
                status="online",
                last_frame_at=utc_now_iso(),
                latest_metrics={
                    "count": res["count"],
                    "capacity": res["capacity"],
                    "peak_density": res["peak_density"],
                    "risk_level": res["risk_level"],
                    "median_speed": res["median_speed"],
                    "gate": res.get("gate"),
                    "fps": res["fps"],
                },
            )
            self._last_venue = evaluate_venue_capacity_alerts(self.company_id, camera_id=self.camera_id, broadcast=True)
            alert_hub.broadcast_threadsafe(
                self.company_id,
                {"type": "kpi", "summary": get_analytics_summary(self.company_id)},
            )

        base_start = int((self._last_venue or {}).get("starting_count") or 0)
        g_info = res.get("gate")
        if g_info is not None:
            venue_inside_now = max(0, base_start + int(g_info.get("in") or 0) - int(g_info.get("out") or 0))
            venue_cap_now = int((self._last_venue or {}).get("capacity") or res["capacity"])
        else:
            venue_inside_now = int((self._last_venue or {}).get("inside") if self._last_venue else res["count"])
            venue_cap_now = int((self._last_venue or {}).get("capacity") or res["capacity"])

        return {
            "type": "telemetry",
            "camera_id": self.camera_id,
            "role": self.role,
            "frame_no": res["frame_no"],
            "timestamp_s": res["timestamp_s"],
            "count": res["count"],
            "total_ids": res["total_ids"],
            "capacity": res["capacity"],
            "occupancy_ratio": res["occupancy_ratio"],
            "peak_density": res["peak_density"],
            "risk_level": res["risk_level"],
            "median_speed": res["median_speed"],
            "fps": res["fps"],
            "boxes": res["boxes"],
            "pose_keypoints": res["pose_keypoints"],
            "density_grid": res["density_grid"],
            "gate": res["gate"],
            "gate_trails": res.get("gate_trails", {}),
            "starting_count": base_start,
            "venue_inside": venue_inside_now,
            "venue_capacity": venue_cap_now,
            "active_alerts": res["active_alerts"],
            "dropped_frames": dropped_frames,
            "oom_recovered": res["oom_recovered"],
        }


class CameraSessionManager:
    """Registry managing active live CameraSession instances and offline watchdogs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, CameraSession] = {}
        self._custom_detector_fn: Optional[Callable[[np.ndarray], np.ndarray]] = None

    def set_custom_detector(self, detector_fn: Optional[Callable[[np.ndarray], np.ndarray]]) -> None:
        """Allow unit tests to inject a stub detector across live WebSocket sessions."""
        self._custom_detector_fn = detector_fn
        with self._lock:
            for s in self._sessions.values():
                s.analyzer.detector_fn = detector_fn

    def reset_gate_sessions(self, company_id: str) -> None:
        """Reset live GateCounter state for all gate cameras belonging to a company."""
        with self._lock:
            for s in self._sessions.values():
                if s.company_id == company_id and s.analyzer.gate_counter is not None:
                    s.analyzer.gate_counter = GateCounter.from_config(s.cam_cfg.get("counting_line"))

    def simulate_gate_in(self, company_id: str, count: int) -> None:
        """Increment in_count on active live gate sessions so DB and WS streams stay in sync."""
        with self._lock:
            for s in self._sessions.values():
                if s.company_id == company_id and s.analyzer.gate_counter is not None:
                    s.analyzer.gate_counter.in_count += int(count)

    def get_or_create_session(self, cam_cfg: Dict[str, Any], mock_mode: bool = False) -> CameraSession:
        cid = cam_cfg["id"]
        with self._lock:
            sess = self._sessions.get(cid)
            if sess is None:
                sess = CameraSession(cam_cfg, mock_mode=mock_mode, detector_fn=self._custom_detector_fn)
                self._sessions[cid] = sess
            else:
                sess.refresh_config(cam_cfg)
            return sess

    def drop_session(self, camera_id: str) -> None:
        with self._lock:
            self._sessions.pop(camera_id, None)

    def check_offline_cameras(self) -> None:
        """Check online cameras for frame timeout (> CAMERA_OFFLINE_SECS) and emit offline alerts."""
        now_mono = time.monotonic()
        with self._lock:
            sessions = list(self._sessions.values())

        for sess in sessions:
            if sess.is_online and sess.last_frame_mono > 0 and (now_mono - sess.last_frame_mono) > CAMERA_OFFLINE_SECS:
                sess.is_online = False
                db_set_camera_runtime(sess.camera_id, status="offline")
                alert = db_create_alert(
                    company_id=sess.company_id,
                    alert_type="camera_offline",
                    severity="warning",
                    message=f"Camera '{sess.name}' went offline (no frames for {int(CAMERA_OFFLINE_SECS)}s)",
                    camera_id=sess.camera_id,
                    source_name=sess.name,
                )
                alert_hub.broadcast_threadsafe(
                    sess.company_id,
                    {"type": "alert_updated" if alert.get("deduplicated") else "alert", "alert": alert, "summary": get_analytics_summary(sess.company_id)},
                )


camera_manager = CameraSessionManager()
