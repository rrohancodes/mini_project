"""CrowdWatch Backend Server (FastAPI + YOLOv8 CrowdAnalyzer + Multi-Tenant SQLite + WebSockets).

Supports:
  - Google Colab T4 GPU single-model shared inference + Cloudflare quick tunnel deployment
  - `--mock` simulation engine for CPU / zero-GPU development & testing
  - Multi-company JWT authentication & complete tenant isolation (`company_id`)
  - Simultaneous live multi-camera WebSocket streams (`gate` and `hall` roles) with latest-frame-only drop queue
  - Batch video upload processing via shared in-process `CrowdAnalyzer`, SHA-256 caching, and H.264 streaming
  - MediaPipe Pose fall detection (with bbox fallback) + OpenCLIP/FAISS semantic person search
  - Unified real-time alerts over `WS /ws/alerts`, snapshot serving, and analytics CSV exports
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import datetime
import hashlib
import io
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core.analytics import export_analytics_csv, get_analytics_summary, get_hourly_traffic, get_occupancy_series
from core.auth import (
    create_access_token,
    decode_token,
    get_current_claims,
    hash_password,
    login_throttle,
    verify_password,
)
from core.config import (
    BASE_DIR,
    DATA_DIR,
    DB_PATH,
    DEMO_CACHE_DIR,
    DEMO_MODE,
    DEMO_VIDEOS_DIR,
    HOST as CFG_HOST,
    LOW_POWER_MODE,
    MAX_UPLOAD_MB,
    OUTPUTS_DIR,
    PORT as CFG_PORT,
    SNAPSHOTS_DIR,
    STATIC_DIR,
    THUMBNAILS_DIR,
    UPLOADS_DIR,
    resolve_demo_video_path,
)
from core.db import (
    db_adjust_venue_counts,
    db_create_alert,
    db_create_camera,
    db_create_company_and_user,
    db_delete_camera,
    db_find_cached_job,
    db_get_company,
    db_get_company_by_display_token,
    db_get_history,
    db_get_job,
    db_get_camera,
    db_get_snapshot_owner,
    db_get_user_by_email,
    db_get_user_by_id,
    db_get_venue_status,
    db_insert_job,
    db_insert_occupancy_sample,
    db_latch_hall_baseline,
    db_list_alerts,
    db_list_cameras,
    db_list_venue_audit,
    db_lock,
    db_log_venue_audit,
    db_reset_venue_counts,
    db_set_camera_runtime,
    db_set_venue_capacity,
    db_update_alert_status,
    db_update_camera,
    db_update_company_settings,
    db_update_job_done,
    db_update_job_error,
    get_db_connection,
    init_db,
    resolve_job_output_file,
    utc_now_iso,
)
from core.fall import FallDetector
from core.gate import GateCounter
from core.live import alert_hub, camera_manager, evaluate_venue_capacity_alerts, resolve_simulated_video
from core.search import PersonIndexer, search_people_by_description
from crowd_density import CrowdAnalyzer
from prepare_demo import ensure_demo_cameras, run_prepare_demo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("crowdwatch")

# -----------------------------------------------------------------------------
# Configuration & CLI Arguments
# -----------------------------------------------------------------------------
parser = argparse.ArgumentParser(description="CrowdWatch — Neural Topology Mapping Server")
parser.add_argument("--mock", action="store_true", help="Run in mock mode (no GPU/YOLO required)")
parser.add_argument("--port", type=int, default=CFG_PORT, help="Port to bind HTTP/WS server")
parser.add_argument("--host", default=CFG_HOST, help="Host address to bind")
parser.add_argument("--model", default=os.environ.get("CROWDWATCH_MODEL", "yolov8m.pt"), help="YOLO model weights path")
parser.add_argument("--imgsz", type=int, default=int(os.environ.get("CROWDWATCH_IMGSZ", "1280")), help="Default inference resolution for uploaded videos")
parser.add_argument("--capacity", type=int, default=43, help="Default venue capacity limit")
parser.add_argument("--density-alert", type=float, default=float(os.environ.get("CROWDWATCH_DENSITY_ALERT", "0.66")), help="Default density alert ratio")
parser.add_argument("--conf", type=float, default=float(os.environ.get("CROWDWATCH_CONF", "0.15")), help="Default YOLO confidence threshold")
args, _unknown = parser.parse_known_args()

MOCK_MODE = bool(args.mock)
MODEL_NAME = args.model
DEFAULT_IMGSZ = int(args.imgsz)
PORT = int(args.port)
HOST = args.host
DEFAULT_CAPACITY = int(args.capacity)
DEFAULT_DENSITY_ALERT = float(args.density_alert)
DEFAULT_CONF = float(args.conf)

if MOCK_MODE:
    DEVICE_STR = "Mock Mode (Simulation Engine)"
    ACTIVE_MODEL_STR = "YOLOv8m (Simulated - Mock Mode)"
else:
    DEVICE_STR = "CPU"
    try:
        import torch

        if torch.cuda.is_available():
            DEVICE_STR = f"CUDA:0 ({torch.cuda.get_device_name(0)})"
        else:
            DEVICE_STR = "CPU (No CUDA device found)"
    except Exception:
        DEVICE_STR = "CPU (PyTorch not detected)"
    ACTIVE_MODEL_STR = MODEL_NAME

log.info("=" * 64)
log.info("  CROWDWATCH — NEURAL TOPOLOGY MAPPING & SURGE MITIGATION")
log.info("  Mode     : %s", "MOCK (No GPU)" if MOCK_MODE else "REAL INFERENCE")
log.info("  Device   : %s", DEVICE_STR)
log.info("  Model    : %s", ACTIVE_MODEL_STR)
log.info("  DATA_DIR : %s", DATA_DIR)
log.info("  DB_PATH  : %s", DB_PATH)
log.info("=" * 64)

init_db()


# -----------------------------------------------------------------------------
# Helpers: SHA-256, Cleanup, H.264 Encoding
# -----------------------------------------------------------------------------

def compute_sha256(filepath: Path) -> str:
    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def cleanup_old_jobs(keep: int = 8) -> None:
    """Retain most recent `keep` jobs' video payloads to protect ephemeral Colab disk space."""
    with db_lock:
        conn = get_db_connection()
        all_ids = [r[0] for r in conn.execute("SELECT id FROM jobs ORDER BY created_at DESC").fetchall()]
        conn.close()
    if len(all_ids) <= keep:
        return
    for jid in all_ids[keep:]:
        for f in UPLOADS_DIR.glob(f"{jid}.*"):
            try:
                f.unlink(missing_ok=True)
            except Exception:
                pass
        for f in OUTPUTS_DIR.glob(f"{jid}*"):
            try:
                f.unlink(missing_ok=True)
            except Exception:
                pass


def generate_fallback_timeline(peak_val: int = 46, duration_s: float = 21.2) -> list:
    import math

    timeline = []
    step_s = 0.2
    t_val = 0.0
    peak = max(int(peak_val or 46), 14)
    base = max(int(peak * 0.4), 6)
    while t_val <= duration_s:
        x = t_val / max(duration_s, 0.1)
        curve = math.exp(-((x - 0.48) ** 2) / 0.06)
        c_count = int(base + (peak - base) * curve + 2 * math.sin(t_val * 2.5))
        c_count = max(min(c_count, peak), base)
        timeline.append({
            "t": round(t_val, 2),
            "c": c_count,
            "peak": round(1.2 + 1.65 * curve, 2),
            "spd": round(0.75 + 0.3 * math.cos(t_val * 2), 2),
        })
        t_val = round(t_val + step_s, 2)
    return timeline


def get_ffmpeg_executable() -> str:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


def transcode_to_h264(input_path: Path, output_path: Path) -> bool:
    ffmpeg_exe = get_ffmpeg_executable()
    cmd = [
        ffmpeg_exe, "-y",
        "-i", str(input_path),
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        str(output_path),
    ]
    try:
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        return True
    except Exception as exc:
        log.warning("FFmpeg transcode failed (%s): %s", input_path.name, exc)
        return False


def get_mock_annotated_video() -> Optional[Path]:
    for cand in (DATA_DIR / "mock_annotated.mp4", BASE_DIR / "data" / "mock_annotated.mp4", BASE_DIR / "out.mp4"):
        if cand.exists() and cand.stat().st_size > 1_000_000:
            return cand
    return None


# -----------------------------------------------------------------------------
# Background FIFO Queue Worker (Batch Uploaded Videos)
# -----------------------------------------------------------------------------
JOBS: Dict[str, Dict[str, Any]] = {}
job_queue: queue.Queue = queue.Queue()
_worker_stop = threading.Event()


def _persist_job_alerts_and_samples(
    job_id: str,
    company_id: str,
    filename: str,
    results: Dict[str, Any],
    snap_frames: Optional[Dict[int, np.ndarray]] = None,
    fallback_frame: Optional[np.ndarray] = None,
) -> None:
    """Mirror batch job START alerts with timestamp-matched snapshots and occupancy samples into SQLite."""
    snap_frames = snap_frames or {}
    fallback_snap_name = None

    def _save_snap(img: Optional[np.ndarray], box: Optional[List[int]] = None) -> Optional[str]:
        if img is None:
            return None
        name = f"snap_{company_id}_{uuid.uuid4().hex[:10]}.jpg"
        vis = img.copy()
        if box and len(box) == 4:
            x1, y1, x2, y2 = [int(v) for v in box]
            cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 0, 255), 3)
        try:
            cv2.imwrite(str(SNAPSHOTS_DIR / name), vis, [cv2.IMWRITE_JPEG_QUALITY, 80])
            return name
        except Exception:
            return None

    for idx_ev, ev in enumerate(results.get("events", [])):
        if ev.get("state") != "START":
            continue
        aname = str(ev.get("alert", ""))
        u = aname.upper()
        atype = "fall" if "FALL" in u else ("over_capacity" if "OVER CAPACITY" in u else ("80%" in u or "WARNING" in u) and "capacity_warning" or ("crowd_stalled" if "STALLED" in u else ("running" if "RUNNING" in u else "high_density")))
        sev = "critical" if atype in ("fall", "over_capacity") else "warning"
        frame_img = snap_frames.get(idx_ev)
        if frame_img is not None:
            snap_name = _save_snap(frame_img, ev.get("bbox"))
        else:
            if fallback_snap_name is None and fallback_frame is not None:
                fallback_snap_name = _save_snap(fallback_frame)
            snap_name = fallback_snap_name

        alert = db_create_alert(
            company_id=company_id,
            alert_type=atype,
            severity=sev,
            message=f"{aname} at {ev.get('time_s', 0)}s ({filename})",
            job_id=job_id,
            source_name=filename,
            snapshot_path=snap_name,
            metadata={"time_s": ev.get("time_s"), "peak_density": ev.get("peak_density")},
        )
        ev_ws_type = "alert_updated" if alert.get("deduplicated") else "alert"
        alert_hub.broadcast_threadsafe(company_id, {"type": ev_ws_type, "alert": alert, "summary": get_analytics_summary(company_id)})

    timeline = results.get("timeline") or []
    gate = results.get("gate") or {}
    step = max(len(timeline) // 12, 1)
    for pt in timeline[::step]:
        db_insert_occupancy_sample(
            company_id=company_id,
            job_id=job_id,
            headcount=int(pt.get("c", 0)),
            peak_density=float(pt.get("peak", 0.0)),
            median_speed=pt.get("spd"),
            gate_in=int(gate.get("in", 0)),
            gate_out=int(gate.get("out", 0)),
            gate_inside=int(gate.get("inside", 0)),
        )


def _execute_video_job(job: Dict[str, Any], params: Dict[str, Any]) -> None:
    """Unified batch video processor running `CrowdAnalyzer` for both GPU and `--mock` modes."""
    job_id = job["id"]
    company_id = job.get("company_id", "demo")
    job["status"] = "processing"
    job["message"] = (
        "Initializing CrowdAnalyzer (Mock Detection Engine)..."
        if MOCK_MODE
        else "Initializing CrowdAnalyzer (YOLOv8 + ByteTrack + Pose + CLIP)..."
    )

    upload_path = Path(job["upload_path"])
    raw_video = OUTPUTS_DIR / f"{job_id}_raw.mp4"
    final_video = OUTPUTS_DIR / f"{job_id}.mp4"
    prog_file = OUTPUTS_DIR / f"{job_id}_prog.json"
    summary_file = OUTPUTS_DIR / f"{job_id}_summary.json"
    alerts_csv = OUTPUTS_DIR / f"{job_id}_alerts.csv"
    cap_csv = OUTPUTS_DIR / f"{job_id}_capacity.csv"

    effective_cap = int(params.get("capacity") or DEFAULT_CAPACITY)
    effective_da = float(params.get("density_alert") or DEFAULT_DENSITY_ALERT)
    effective_conf = float(params.get("conf") or DEFAULT_CONF)
    effective_imgsz = int(params.get("imgsz") or (640 if MOCK_MODE else DEFAULT_IMGSZ))
    effective_fall_sens = float(params.get("fall_sensitivity", 0.60))
    role = params.get("role", "hall")

    fallback_snap = None
    event_list_full: List[Dict[str, Any]] = []
    snap_frames: Dict[int, np.ndarray] = {}

    try:
        cap_probe = cv2.VideoCapture(str(upload_path))
        total_frames = int(cap_probe.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
        src_fps = cap_probe.get(cv2.CAP_PROP_FPS) or 25.0
        cap_probe.release()

        gate_counter = GateCounter.from_config(params.get("counting_line")) if role == "gate" else None
        fall_detector = FallDetector(sensitivity=effective_fall_sens, frame_interval=4, max_crops_per_frame=4)
        person_indexer = PersonIndexer(
            source_type="job",
            source_name=job["filename"],
            job_id=job_id,
            interval_secs=1.0,
            mock_mode=MOCK_MODE,
        )

        analyzer = CrowdAnalyzer(
            camera_id=job_id,
            company_id=company_id,
            role=role,
            model_name=MODEL_NAME,
            conf=effective_conf,
            imgsz=effective_imgsz,
            density_alert=effective_da,
            capacity=effective_cap,
            src_fps=src_fps,
            mock_mode=MOCK_MODE,
            gate_counter=gate_counter,
            fall_detector=fall_detector,
            person_indexer=person_indexer,
        )

        def _on_frame(raw_frame: np.ndarray, out: Dict[str, Any]) -> None:
            nonlocal fallback_snap
            if _worker_stop.is_set():
                return
            if fallback_snap is None:
                fallback_snap = (out.get("annotated_frame") if out.get("annotated_frame") is not None else raw_frame).copy()
            for ev in out.get("triggered_events", []):
                ev_idx = len(event_list_full)
                event_list_full.append({
                    "time_s": float(ev.get("time_s", 0.0)),
                    "alert": str(ev.get("alert", "")),
                    "state": str(ev.get("state", "")),
                    "peak_density": float(ev.get("peak_density", out.get("peak_density", 0.0))),
                    "hotspot_people": int(ev.get("hotspot_people", out.get("count", 0))),
                    "median_speed_bh": ev.get("median_speed_bh", out.get("median_speed")),
                    "bbox": ev.get("bbox"),
                })
                if ev.get("state") == "START":
                    snap_frames[ev_idx] = raw_frame.copy()

            f_no = out["frame_no"]
            fps_val = out["fps"]
            job["frame"] = f_no
            job["total_frames"] = total_frames
            job["fps"] = fps_val
            if total_frames > 0:
                job["progress"] = min(int((f_no / total_frames) * 88), 87)
                job["eta_s"] = round(max(total_frames - f_no, 0) / max(fps_val, 0.1), 1)
            job["message"] = f"CrowdAnalyzer Active: Frame {f_no}/{total_frames or '?'} @ {fps_val:.1f} FPS"

        summary = analyzer.process_video(
            source=str(upload_path),
            out_path=str(raw_video),
            alert_log=str(alerts_csv),
            capacity_log=str(cap_csv),
            progress_file=str(prog_file),
            summary_file=str(summary_file),
            no_show=True,
            draw_video=True,
            include_grid=False,
            on_frame=_on_frame,
        )
    except Exception as exc:
        err_msg = str(exc)
        log.exception("Job %s failed during CrowdAnalyzer execution", job_id)
        job["status"] = "error"
        job["message"] = f"Inference execution failed: {err_msg}"
        db_update_job_error(job_id, company_id, err_msg)
        return

    job["status"] = "encoding"
    job["progress"] = 92
    job["message"] = "Transcoding stream to browser-native H.264 (+faststart)..."
    if not transcode_to_h264(raw_video, final_video) or not final_video.exists():
        job["status"] = "error"
        job["message"] = "Video transcoding to browser-compatible H.264 failed."
        db_update_job_error(job_id, company_id, "FFmpeg transcode failed")
        return

    raw_video.unlink(missing_ok=True)

    # Read alerts written cleanly by CrowdAnalyzer (falls back to captured list if CSV empty)
    events = []
    if alerts_csv.exists():
        with open(alerts_csv, "r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                events.append({
                    "time_s": float(row.get("time_s", 0)),
                    "alert": row.get("alert", ""),
                    "state": row.get("state", ""),
                    "peak_density": float(row.get("peak_density", 0)),
                    "hotspot_people": int(row.get("hotspot_people", 0)),
                    "median_speed_bh": float(row["median_speed_bh"]) if row.get("median_speed_bh") not in ("", None) else None,
                })
    persist_events = event_list_full if event_list_full else events

    results: Dict[str, Any] = {
        "max_people": summary.get("max_people", 0),
        "peak_density": summary.get("peak_density", 0.0),
        "median_speed": summary.get("median_speed"),
        "risk_level": summary.get("risk_level", "LOW"),
        "total_ids": summary.get("total_ids", 0),
        "timeline": summary.get("timeline", []),
        "events": persist_events,
        "gate": summary.get("gate"),
        "capacity": effective_cap,
        "density_alert": effective_da,
        "conf": effective_conf,
        "role": role,
        "capacity_events": [],
        "cached": False,
        "mock": MOCK_MODE,
    }
    summary_file.write_text(json.dumps(results, indent=2), encoding="utf-8")

    _persist_job_alerts_and_samples(job_id, company_id, job["filename"], results, snap_frames, fallback_snap)

    job["results"] = results
    job["status"] = "done"
    job["progress"] = 100
    job["message"] = "Pipeline execution complete and H.264 video ready."
    db_update_job_done(job_id, company_id, results, ACTIVE_MODEL_STR, DEVICE_STR)


def background_worker() -> None:
    while not _worker_stop.is_set():
        try:
            job_item = job_queue.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            if job_item is None:
                break
            job = JOBS.get(job_item["id"])
            if not job:
                job_queue.task_done()
                continue
            if job.get("cached"):
                job["status"] = "done"
                job["progress"] = 100
                job_queue.task_done()
                continue
            _execute_video_job(job, job_item.get("params", {}))
            cleanup_old_jobs(keep=8)
            job_queue.task_done()
        except Exception as exc:
            log.exception("Background worker error: %s", exc)


# -----------------------------------------------------------------------------
# FastAPI App Lifespan & Middleware (Same-Origin + Tunnel CORS)
# -----------------------------------------------------------------------------

async def _watchdog_loop() -> None:
    while not _worker_stop.is_set():
        try:
            camera_manager.check_offline_cameras()
        except Exception as exc:
            log.debug("Watchdog check error: %s", exc)
        await asyncio.sleep(3.0)


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_demo_cameras("demo")
    loop = asyncio.get_running_loop()
    alert_hub.set_event_loop(loop)
    worker_th = threading.Thread(target=background_worker, daemon=True)
    worker_th.start()
    wd_task = asyncio.create_task(_watchdog_loop())
    try:
        yield
    finally:
        _worker_stop.set()
        wd_task.cancel()
        try:
            job_queue.put_nowait(None)
        except Exception:
            pass
        log.info("CrowdWatch server shutting down cleanly.")


app = FastAPI(title="CrowdWatch — Neural Topology Mapping API", version="3.0.0", lifespan=lifespan)

# Strict origin policy: localhost + Cloudflare tunnel HTTPS + optional ALLOWED_ORIGINS
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$|^https://[a-zA-Z0-9-]+\.trycloudflare\.com$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# -----------------------------------------------------------------------------
# Pydantic Request Schemas
# -----------------------------------------------------------------------------

class RegisterRequest(BaseModel):
    company_name: str = Field(..., min_length=2, max_length=80)
    email: str = Field(..., min_length=5, max_length=120)
    full_name: str = Field(..., min_length=2, max_length=80)
    password: str = Field(..., min_length=6, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)
    password: str = Field(..., min_length=1, max_length=128)


class CompanySettingsRequest(BaseModel):
    name: Optional[str] = None
    default_capacity: Optional[int] = Field(default=None, ge=1, le=50000)
    default_density_alert: Optional[float] = Field(default=None, ge=0.1, le=2.0)
    default_conf: Optional[float] = Field(default=None, ge=0.05, le=0.95)
    default_fall_sensitivity: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class CameraPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    role: str = Field(default="hall", pattern="^(gate|hall)$")
    source_type: str = Field(default="webcam", pattern="^(webcam|simulated)$")
    source_ref: Optional[str] = ""
    counting_line: Optional[Dict[str, Any]] = None
    capacity: int = Field(default=50, ge=1, le=50000)
    density_alert: float = Field(default=0.66, ge=0.1, le=2.0)
    conf: float = Field(default=0.25, ge=0.05, le=0.95)
    fall_sensitivity: float = Field(default=0.60, ge=0.0, le=1.0)


class CameraPatchPayload(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = Field(default=None, pattern="^(gate|hall)$")
    source_type: Optional[str] = Field(default=None, pattern="^(webcam|simulated)$")
    source_ref: Optional[str] = None
    counting_line: Optional[Dict[str, Any]] = None
    capacity: Optional[int] = Field(default=None, ge=1, le=50000)
    density_alert: Optional[float] = Field(default=None, ge=0.1, le=2.0)
    conf: Optional[float] = Field(default=None, ge=0.05, le=0.95)
    fall_sensitivity: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=250)
    source_filter: Optional[str] = None
    top_k: int = Field(default=12, ge=1, le=50)


class AlertPatchPayload(BaseModel):
    status: str = Field(..., pattern="^(new|ack|resolved)$")


# -----------------------------------------------------------------------------
# Public Info & Static Routes
# -----------------------------------------------------------------------------

@app.get("/api/info")
def get_info():
    """Return runtime metadata, device info, and active DATA_DIR status."""
    return {
        "product": "CrowdWatch",
        "subtitle": "Neural Topology Mapping",
        "model": ACTIVE_MODEL_STR,
        "imgsz": DEFAULT_IMGSZ,
        "device": DEVICE_STR,
        "mock": MOCK_MODE,
        "capacity": DEFAULT_CAPACITY,
        "density_alert": DEFAULT_DENSITY_ALERT,
        "conf": DEFAULT_CONF,
        "data_dir": str(DATA_DIR),
        "demo_mode": DEMO_MODE,
        "low_power_mode": LOW_POWER_MODE,
        "max_upload_mb": MAX_UPLOAD_MB,
        "privacy_notice": "Search uses appearance descriptions only, no face recognition.",
        "status": "ONLINE",
        "api_version": "v3.0-CrowdWatch",
    }


@app.get("/")
def serve_landing():
    p = STATIC_DIR / "index.html"
    if not p.exists():
        return JSONResponse({"status": "CrowdWatch UI initializing"}, status_code=404)
    return FileResponse(str(p))


@app.get("/login")
def serve_login():
    p = STATIC_DIR / "login.html"
    if not p.exists():
        return RedirectFallback(STATIC_DIR / "index.html")
    return FileResponse(str(p))


@app.get("/app")
def serve_app():
    p = STATIC_DIR / "app.html"
    if not p.exists():
        return RedirectFallback(STATIC_DIR / "index.html")
    return FileResponse(str(p))


@app.get("/gate-display")
def serve_gate_display():
    p = STATIC_DIR / "gate_display.html"
    if not p.exists():
        return JSONResponse({"status": "Gate display page missing"}, status_code=404)
    return FileResponse(str(p))


def RedirectFallback(path: Path):
    if path.exists():
        return FileResponse(str(path))
    return JSONResponse({"status": "Not found"}, status_code=404)


@app.get("/favicon.ico")
def serve_favicon():
    for cand in (STATIC_DIR / "favicon.ico", STATIC_DIR / "favicon-32.png", STATIC_DIR / "favicon.svg"):
        if cand.exists():
            mt = "image/x-icon" if cand.suffix == ".ico" else ("image/png" if cand.suffix == ".png" else "image/svg+xml")
            return FileResponse(str(cand), media_type=mt)
    return Response(status_code=204)


# -----------------------------------------------------------------------------
# Auth Endpoints
# -----------------------------------------------------------------------------

@app.post("/api/auth/register")
def register(payload: RegisterRequest):
    try:
        user = db_create_company_and_user(
            company_name=payload.company_name,
            email=payload.email,
            full_name=payload.full_name,
            password_hash=hash_password(payload.password),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    token = create_access_token(user)
    company = user.pop("company", None)
    user.pop("password_hash", None)
    return {"access_token": token, "token_type": "bearer", "user": user, "company": company}


@app.post("/api/auth/login")
def login(request: Request, payload: LoginRequest):
    client_ip = request.client.host if request.client else "unknown"
    t_key = f"{client_ip}:{payload.email.strip().lower()}"
    login_throttle.check_allowed(t_key)

    user = db_get_user_by_email(payload.email)
    if not user or not verify_password(payload.password, user.get("password_hash", "")):
        login_throttle.record_failure(t_key)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")

    login_throttle.reset(t_key)
    token = create_access_token(user)
    company = user.pop("company", None)
    user.pop("password_hash", None)
    return {"access_token": token, "token_type": "bearer", "user": user, "company": company}


@app.get("/api/auth/me")
def get_me(claims: Dict[str, Any] = Depends(get_current_claims)):
    user = db_get_user_by_id(claims["sub"], claims["company_id"])
    if not user:
        raise HTTPException(status_code=401, detail="User account no longer active.")
    return {"user": user, "company": user.get("company")}


@app.patch("/api/auth/settings")
def update_settings(payload: CompanySettingsRequest, claims: Dict[str, Any] = Depends(get_current_claims)):
    cid = claims["company_id"]
    before = db_get_company(cid) or {}
    updated = db_update_company_settings(cid, payload.model_dump(exclude_none=True))
    if payload.default_capacity is not None and before.get("default_capacity") != payload.default_capacity:
        db_log_venue_audit(cid, claims.get("email", "admin"), "set_capacity", before.get("default_capacity"), payload.default_capacity, "Settings page")
    evaluate_venue_capacity_alerts(cid, broadcast=True)
    return {"company": updated}


# -----------------------------------------------------------------------------
# Camera CRUD Endpoints (Company-Scoped)
# -----------------------------------------------------------------------------

@app.get("/api/cameras")
def list_cameras(claims: Dict[str, Any] = Depends(get_current_claims)):
    return {"cameras": db_list_cameras(claims["company_id"])}


@app.post("/api/cameras")
def create_camera(payload: CameraPayload, claims: Dict[str, Any] = Depends(get_current_claims)):
    cam = db_create_camera(claims["company_id"], payload.model_dump())
    return {"camera": cam}


@app.patch("/api/cameras/{camera_id}")
def update_camera(camera_id: str, payload: CameraPatchPayload, claims: Dict[str, Any] = Depends(get_current_claims)):
    cam = db_update_camera(camera_id, claims["company_id"], payload.model_dump(exclude_none=True))
    if not cam:
        raise HTTPException(status_code=404, detail="Camera not found.")
    camera_manager.get_or_create_session(cam, mock_mode=MOCK_MODE).refresh_config(cam)
    return {"camera": cam}


@app.delete("/api/cameras/{camera_id}")
def delete_camera(camera_id: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    ok = db_delete_camera(camera_id, claims["company_id"])
    if not ok:
        raise HTTPException(status_code=404, detail="Camera not found.")
    camera_manager.drop_session(camera_id)
    return {"deleted": True, "camera_id": camera_id}


@app.get("/api/cameras/{camera_id}/video")
def get_simulated_camera_video(camera_id: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    """Stream company-owned simulated camera video via HTTP Range requests for Search jump playback."""
    cam = db_get_camera(camera_id, claims["company_id"])
    if not cam or cam.get("source_type") != "simulated":
        raise HTTPException(status_code=404, detail="Simulated video source not found.")
    video_file = resolve_simulated_video(cam.get("source_ref", "test.mp4"), company_id=claims["company_id"])
    if not video_file:
        raise HTTPException(status_code=404, detail="Simulated camera video file missing.")
    return FileResponse(path=str(video_file), media_type="video/mp4", headers={"Accept-Ranges": "bytes"})


@app.get("/api/cameras/{camera_id}/gate-events")
def get_gate_events(camera_id: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    """Return timestamped IN/OUT crossing event log (with thumbnails) for a Gate camera."""
    cam = db_get_camera(camera_id, claims["company_id"])
    if not cam:
        raise HTTPException(status_code=404, detail="Camera not found.")
    sess = camera_manager._sessions.get(camera_id)
    if sess and sess.analyzer.gate_counter is not None:
        return {
            "counts": sess.analyzer.gate_counter.get_counts(),
            "events": list(reversed(sess.analyzer.gate_counter.event_log)),
        }
    return {"counts": (cam.get("latest_metrics") or {}).get("gate") or {"in": 0, "out": 0, "inside": 0}, "events": []}


@app.get("/api/demo/ground-truth")
def get_demo_ground_truth(claims: Dict[str, Any] = Depends(get_current_claims)):
    """Return optional demo_videos/ground_truth.json for Gate calibration comparison."""
    gt_file = DEMO_VIDEOS_DIR / "ground_truth.json"
    if gt_file.exists():
        try:
            return {"present": True, "ground_truth": json.loads(gt_file.read_text(encoding="utf-8"))}
        except Exception:
            pass
    return {"present": False, "ground_truth": {}}


# -----------------------------------------------------------------------------
# Live Camera & Alerts WebSockets (Token Auth + Company-Scoped)
# -----------------------------------------------------------------------------

@app.websocket("/ws/camera/{camera_id}")
async def ws_camera_endpoint(
    websocket: WebSocket,
    camera_id: str,
    token: str = Query(default=""),
    stream: str = Query(default="1"),
    mode: str = Query(default="auto"),
):
    """Bidirectional live analysis WebSocket per camera with latest-frame-only backpressure."""
    try:
        claims = decode_token(token)
    except HTTPException:
        await websocket.close(code=4401)
        return

    cam = db_get_camera(camera_id, claims["company_id"])
    if not cam:
        await websocket.close(code=4403)
        return

    await websocket.accept()
    sess = camera_manager.get_or_create_session(cam, mock_mode=MOCK_MODE)

    # Decide simulated video push loop vs client-pushed JPEG frames
    run_simulated_stream = (cam.get("source_type") == "simulated") and (mode != "push") and (stream != "0")

    if run_simulated_stream:
        video_file = resolve_simulated_video(cam.get("source_ref", "test.mp4"), company_id=claims["company_id"])
        if not video_file:
            await websocket.send_text(json.dumps({"type": "error", "detail": "Simulated video source not found."}))
            await websocket.close(code=1011)
            return

        stop_sim = asyncio.Event()

        async def _recv_controls():
            try:
                while not stop_sim.is_set():
                    txt = await websocket.receive_text()
                    try:
                        msg = json.loads(txt)
                        if msg.get("type") == "refresh":
                            fresh = db_get_camera(camera_id, claims["company_id"])
                            if fresh:
                                sess.refresh_config(fresh)
                    except Exception:
                        pass
            except WebSocketDisconnect:
                stop_sim.set()
            except Exception:
                stop_sim.set()

        recv_task = asyncio.create_task(_recv_controls())
        cap = cv2.VideoCapture(str(video_file))
        target_fps = 8.0
        try:
            while not stop_sim.is_set():
                t_start = time.monotonic()
                ok, frame = cap.read()
                if not ok:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ok, frame = cap.read()
                    if not ok:
                        break
                h, w = frame.shape[:2]
                if w > 640:
                    scale = 640.0 / w
                    frame = cv2.resize(frame, (640, int(h * scale)), interpolation=cv2.INTER_AREA)

                telemetry = await asyncio.to_thread(sess.process_bgr_frame, frame, 0)
                ok_enc, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 68])
                if ok_enc:
                    telemetry["frame_b64"] = base64.b64encode(buf.tobytes()).decode("ascii")
                await websocket.send_text(json.dumps(telemetry))

                elapsed = time.monotonic() - t_start
                await asyncio.sleep(max(0.02, (1.0 / target_fps) - elapsed))
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            stop_sim.set()
            recv_task.cancel()
            cap.release()
        return

    # Live webcam / push-frame path: latest-frame-only slot
    stop_evt = asyncio.Event()
    frame_ready = asyncio.Event()

    async def _processor_loop():
        while not stop_evt.is_set():
            await frame_ready.wait()
            frame_ready.clear()
            raw_bytes, dropped = sess.pop_latest_bytes()
            if not raw_bytes:
                continue
            arr = np.frombuffer(raw_bytes, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if frame is None:
                continue
            h, w = frame.shape[:2]
            if w > 800:
                frame = cv2.resize(frame, (800, int(h * 800.0 / w)), interpolation=cv2.INTER_AREA)
            telemetry = await asyncio.to_thread(sess.process_bgr_frame, frame, dropped)
            try:
                await websocket.send_text(json.dumps(telemetry))
            except Exception:
                stop_evt.set()
                break

    proc_task = asyncio.create_task(_processor_loop())
    try:
        while not stop_evt.is_set():
            data = await websocket.receive()
            if data.get("type") == "websocket.disconnect":
                break
            raw = data.get("bytes")
            if raw is None and data.get("text"):
                try:
                    msg = json.loads(data["text"])
                    if msg.get("type") == "frame" and msg.get("jpeg_b64"):
                        b64_part = msg["jpeg_b64"].split(",")[-1]
                        raw = base64.b64decode(b64_part)
                    elif msg.get("type") == "refresh":
                        fresh = db_get_camera(camera_id, claims["company_id"])
                        if fresh:
                            sess.refresh_config(fresh)
                        continue
                except Exception:
                    continue
            if raw:
                sess.push_latest_bytes(raw)
                frame_ready.set()
    except WebSocketDisconnect:
        pass
    finally:
        stop_evt.set()
        frame_ready.set()
        proc_task.cancel()


@app.websocket("/ws/alerts")
async def ws_alerts_endpoint(websocket: WebSocket, token: str = Query(default="")):
    """Per-company real-time alert & KPI push WebSocket."""
    try:
        claims = decode_token(token)
    except HTTPException:
        await websocket.close(code=4401)
        return

    company_id = claims["company_id"]
    await websocket.accept()
    alert_hub.register(company_id, websocket)
    try:
        recent_alerts = db_list_alerts(company_id, limit=25)
        for a in recent_alerts:
            a["snapshot_url"] = f"/api/snapshots/{a['id']}" if a.get("snapshot_path") else None
        await websocket.send_text(json.dumps({
            "type": "init",
            "alerts": recent_alerts,
            "summary": get_analytics_summary(company_id),
        }))
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        alert_hub.unregister(company_id, websocket)


# -----------------------------------------------------------------------------
# Upload / Sample / Job History Endpoints (Authenticated & Company-Scoped)
# -----------------------------------------------------------------------------

@app.post("/api/upload")
async def upload_video(
    request: Request,
    video: UploadFile = File(...),
    capacity: Optional[int] = Form(None),
    conf: Optional[float] = Form(None),
    imgsz: Optional[int] = Form(None),
    density_alert: Optional[float] = Form(None),
    fall_sensitivity: Optional[float] = Form(None),
    role: Optional[str] = Form("hall"),
    claims: Dict[str, Any] = Depends(get_current_claims),
):
    company_id = claims["company_id"]
    ALLOWED_EXTENSIONS = {".mp4", ".mov", ".avi", ".webm"}
    filename = Path(video.filename or "stream.mp4").name
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Invalid video format. Supported: .mp4, .mov, .avi, .webm")

    job_id = uuid.uuid4().hex[:12]
    saved_upload = UPLOADS_DIR / f"{job_id}{ext}"

    MAX_BYTES = MAX_UPLOAD_MB * 1024 * 1024
    total_bytes = 0
    with open(saved_upload, "wb") as buf:
        while chunk := await video.read(1024 * 1024):
            total_bytes += len(chunk)
            if total_bytes > MAX_BYTES:
                saved_upload.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail=f"File payload exceeds {MAX_UPLOAD_MB}MB upload limit.")
            buf.write(chunk)

    comp = db_get_company(company_id) or {}
    eff_cap = capacity or int(comp.get("default_capacity", DEFAULT_CAPACITY))
    eff_da = density_alert or float(comp.get("default_density_alert", DEFAULT_DENSITY_ALERT))
    eff_conf = conf or float(comp.get("default_conf", DEFAULT_CONF))
    eff_imgsz = int(imgsz or (640 if MOCK_MODE else DEFAULT_IMGSZ))
    eff_fall = fall_sensitivity if fall_sensitivity is not None else float(comp.get("default_fall_sensitivity", 0.60))
    eff_role = role if role in ("gate", "hall") else "hall"

    raw_hash = compute_sha256(saved_upload)
    param_tag = f"_co{company_id}_cap{eff_cap}_da{eff_da}_conf{eff_conf}_sz{eff_imgsz}_fs{eff_fall}_role{eff_role}_m{int(MOCK_MODE)}"
    sha256_hash = hashlib.sha256((raw_hash + param_tag).encode("utf-8")).hexdigest()

    cached_job = db_find_cached_job(sha256_hash, company_id)
    if cached_job:
        cached_video_src = resolve_job_output_file(f"{cached_job['id']}.mp4")
        dest_video = OUTPUTS_DIR / f"{job_id}.mp4"
        if cached_video_src:
            shutil.copyfile(cached_video_src, dest_video)

        cached_alerts = resolve_job_output_file(f"{cached_job['id']}_alerts.csv")
        if cached_alerts:
            shutil.copyfile(cached_alerts, OUTPUTS_DIR / f"{job_id}_alerts.csv")

        cached_summary = resolve_job_output_file(f"{cached_job['id']}_summary.json")
        cached_timeline = []
        cached_gate = None
        if cached_summary:
            shutil.copyfile(cached_summary, OUTPUTS_DIR / f"{job_id}_summary.json")
            try:
                parsed_sum = json.loads(cached_summary.read_text(encoding="utf-8"))
                cached_timeline = parsed_sum.get("timeline", [])
                cached_gate = parsed_sum.get("gate")
            except Exception:
                pass
        if not cached_timeline:
            cached_timeline = generate_fallback_timeline(cached_job.get("max_people") or 46)

        results = {
            "max_people": cached_job["max_people"],
            "peak_density": cached_job["peak_density"],
            "median_speed": cached_job["median_speed"],
            "risk_level": cached_job["risk_level"],
            "total_ids": cached_job.get("total_ids", 0),
            "gate": cached_gate,
            "timeline": cached_timeline,
            "events": cached_job.get("events", []),
            "capacity": eff_cap,
            "density_alert": eff_da,
            "conf": eff_conf,
            "role": eff_role,
            "capacity_events": [],
            "cached": True,
            "mock": bool(cached_job.get("mock", 0)),
        }
        now = utc_now_iso()
        job_state = {
            "id": job_id,
            "company_id": company_id,
            "filename": filename,
            "sha256": sha256_hash,
            "status": "done",
            "progress": 100,
            "frame": 0,
            "total_frames": 0,
            "fps": 25.0,
            "eta_s": 0.0,
            "message": "Loaded instantly from company SHA-256 cache.",
            "cached": True,
            "mock": MOCK_MODE,
            "created_at": now,
            "finished_at": now,
            "upload_path": str(saved_upload),
            "results": results,
            "capacity": eff_cap,
            "density_alert": eff_da,
            "conf": eff_conf,
            "role": eff_role,
        }
        JOBS[job_id] = job_state
        db_insert_job(job_state)
        db_update_job_done(job_id, company_id, results, cached_job.get("model") or ACTIVE_MODEL_STR, cached_job.get("device") or DEVICE_STR)
        return {"job_id": job_id, "cached": True}

    now = utc_now_iso()
    job_state = {
        "id": job_id,
        "company_id": company_id,
        "filename": filename,
        "sha256": sha256_hash,
        "status": "queued",
        "progress": 0,
        "frame": 0,
        "total_frames": 0,
        "fps": 0.0,
        "eta_s": 0.0,
        "message": "Job queued in processing pipeline...",
        "cached": False,
        "mock": MOCK_MODE,
        "created_at": now,
        "finished_at": None,
        "upload_path": str(saved_upload),
        "results": None,
        "capacity": eff_cap,
        "density_alert": eff_da,
        "conf": eff_conf,
        "role": eff_role,
    }
    JOBS[job_id] = job_state
    db_insert_job(job_state)
    job_queue.put({
        "id": job_id,
        "params": {
            "capacity": eff_cap,
            "conf": eff_conf,
            "imgsz": eff_imgsz,
            "density_alert": eff_da,
            "fall_sensitivity": eff_fall,
            "role": eff_role,
        },
    })
    return {"job_id": job_id, "cached": False}


@app.post("/api/sample")
async def load_sample_feed(
    request: Request,
    capacity: Optional[int] = None,
    conf: Optional[float] = None,
    density_alert: Optional[float] = None,
    role: Optional[str] = "hall",
    claims: Dict[str, Any] = Depends(get_current_claims),
):
    company_id = claims["company_id"]
    sample_file = BASE_DIR / "test.mp4"
    if not sample_file.exists():
        raise HTTPException(status_code=404, detail="Sample video 'test.mp4' not found in workspace.")

    try:
        ct = request.headers.get("content-type", "")
        if "application/json" in ct:
            body = await request.json()
            if capacity is None and "capacity" in body:
                capacity = int(body["capacity"])
            if conf is None and "conf" in body:
                conf = float(body["conf"])
            if density_alert is None and "density_alert" in body:
                density_alert = float(body["density_alert"])
            if "role" in body and body["role"] in ("gate", "hall"):
                role = body["role"]
    except Exception:
        pass

    comp = db_get_company(company_id) or {}
    eff_cap = capacity or int(comp.get("default_capacity", DEFAULT_CAPACITY))
    eff_da = density_alert or float(comp.get("default_density_alert", DEFAULT_DENSITY_ALERT))
    eff_conf = conf or float(comp.get("default_conf", DEFAULT_CONF))
    eff_role = role if role in ("gate", "hall") else "hall"

    job_id = uuid.uuid4().hex[:12]
    saved_upload = UPLOADS_DIR / f"{job_id}.mp4"
    shutil.copyfile(sample_file, saved_upload)

    raw_hash = compute_sha256(saved_upload)
    eff_fall = float(comp.get("default_fall_sensitivity", 0.60))
    eff_imgsz = 640 if MOCK_MODE else DEFAULT_IMGSZ
    param_tag = f"_co{company_id}_cap{eff_cap}_da{eff_da}_conf{eff_conf}_sz{eff_imgsz}_fs{eff_fall}_role{eff_role}_m{int(MOCK_MODE)}"
    sha256_hash = hashlib.sha256((raw_hash + param_tag).encode("utf-8")).hexdigest()

    cached_job = db_find_cached_job(sha256_hash, company_id)
    if cached_job:
        cached_video_src = resolve_job_output_file(f"{cached_job['id']}.mp4")
        dest_video = OUTPUTS_DIR / f"{job_id}.mp4"
        if cached_video_src:
            shutil.copyfile(cached_video_src, dest_video)

        cached_alerts = resolve_job_output_file(f"{cached_job['id']}_alerts.csv")
        if cached_alerts:
            shutil.copyfile(cached_alerts, OUTPUTS_DIR / f"{job_id}_alerts.csv")

        cached_summary = resolve_job_output_file(f"{cached_job['id']}_summary.json")
        cached_timeline = []
        cached_gate = None
        if cached_summary:
            shutil.copyfile(cached_summary, OUTPUTS_DIR / f"{job_id}_summary.json")
            try:
                parsed_sum = json.loads(cached_summary.read_text(encoding="utf-8"))
                cached_timeline = parsed_sum.get("timeline", [])
                cached_gate = parsed_sum.get("gate")
            except Exception:
                pass
        if not cached_timeline:
            cached_timeline = generate_fallback_timeline(cached_job.get("max_people") or 46)

        results = {
            "max_people": cached_job["max_people"],
            "peak_density": cached_job["peak_density"],
            "median_speed": cached_job["median_speed"],
            "risk_level": cached_job["risk_level"],
            "total_ids": cached_job.get("total_ids", 0),
            "gate": cached_gate,
            "timeline": cached_timeline,
            "events": cached_job.get("events", []),
            "capacity": eff_cap,
            "density_alert": eff_da,
            "conf": eff_conf,
            "role": eff_role,
            "capacity_events": [],
            "cached": True,
            "mock": bool(cached_job.get("mock", 0)),
        }
        now = utc_now_iso()
        job_state = {
            "id": job_id,
            "company_id": company_id,
            "filename": "test.mp4",
            "sha256": sha256_hash,
            "status": "done",
            "progress": 100,
            "frame": 0,
            "total_frames": 0,
            "fps": 25.0,
            "eta_s": 0.0,
            "message": "Demonstration feed loaded from company telemetry cache.",
            "cached": True,
            "mock": MOCK_MODE,
            "created_at": now,
            "finished_at": now,
            "upload_path": str(saved_upload),
            "results": results,
            "capacity": eff_cap,
            "density_alert": eff_da,
            "conf": eff_conf,
            "role": eff_role,
        }
        JOBS[job_id] = job_state
        db_insert_job(job_state)
        db_update_job_done(job_id, company_id, results, cached_job.get("model") or ACTIVE_MODEL_STR, cached_job.get("device") or DEVICE_STR)
        return {"job_id": job_id, "cached": True}

    now = utc_now_iso()
    job_state = {
        "id": job_id,
        "company_id": company_id,
        "filename": "test.mp4",
        "sha256": sha256_hash,
        "status": "queued",
        "progress": 0,
        "frame": 0,
        "total_frames": 0,
        "fps": 0.0,
        "eta_s": 0.0,
        "message": "Demonstration feed queued for processing...",
        "cached": False,
        "mock": MOCK_MODE,
        "created_at": now,
        "finished_at": None,
        "upload_path": str(saved_upload),
        "results": None,
        "capacity": eff_cap,
        "density_alert": eff_da,
        "conf": eff_conf,
        "role": eff_role,
    }
    JOBS[job_id] = job_state
    db_insert_job(job_state)
    job_queue.put({
        "id": job_id,
        "params": {"capacity": eff_cap, "conf": eff_conf, "density_alert": eff_da, "role": eff_role},
    })
    return {"job_id": job_id, "cached": False}


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    company_id = claims["company_id"]
    job = JOBS.get(job_id)
    if job:
        if job.get("company_id") != company_id:
            raise HTTPException(status_code=404, detail="Job record not found.")
        return {
            "id": job["id"],
            "status": job["status"],
            "progress": job.get("progress", 0),
            "frame": job.get("frame", 0),
            "total_frames": job.get("total_frames", 0),
            "fps": round(job.get("fps", 0.0), 1),
            "eta_s": job.get("eta_s", 0.0),
            "message": job.get("message", ""),
            "cached": job.get("cached", False),
        }

    row = db_get_job(job_id, company_id)
    if not row:
        raise HTTPException(status_code=404, detail="Job record not found.")
    return {
        "id": row["id"],
        "status": row["status"],
        "progress": 100 if row["status"] == "done" else 0,
        "frame": 0,
        "total_frames": 0,
        "eta_s": 0.0,
        "message": f"Historical job state: {row['status']}",
        "cached": True,
    }


@app.get("/api/jobs/{job_id}/video")
def get_job_video(job_id: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    company_id = claims["company_id"]
    job = JOBS.get(job_id)
    if job and job.get("company_id") != company_id:
        raise HTTPException(status_code=404, detail="Video not found.")
    if not job and not db_get_job(job_id, company_id):
        raise HTTPException(status_code=404, detail="Video not found.")

    video_path = resolve_job_output_file(f"{job_id}.mp4")
    if not video_path:
        raise HTTPException(status_code=404, detail="Processed video stream not yet available.")
    return FileResponse(path=str(video_path), media_type="video/mp4", headers={"Accept-Ranges": "bytes"})


@app.get("/api/jobs/{job_id}/results")
def get_job_results(job_id: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    company_id = claims["company_id"]
    job = JOBS.get(job_id)
    if job:
        if job.get("company_id") != company_id:
            raise HTTPException(status_code=404, detail="Results not found.")
        if job.get("results"):
            return job["results"]

    job_data = db_get_job(job_id, company_id)
    if not job_data:
        raise HTTPException(status_code=404, detail="Results not found.")

    summary_path = resolve_job_output_file(f"{job_id}_summary.json")
    s_data: Dict[str, Any] = {}
    if summary_path:
        try:
            s_data = json.loads(summary_path.read_text(encoding="utf-8"))
        except Exception:
            s_data = {}

    timeline = s_data.get("timeline") or generate_fallback_timeline(job_data.get("max_people") or 46)
    total_ids = s_data.get("total_ids") or int((job_data.get("max_people") or 46) * 1.25)

    return {
        "max_people": job_data.get("max_people", 0),
        "peak_density": job_data.get("peak_density", 0.0),
        "median_speed": job_data.get("median_speed"),
        "risk_level": job_data.get("risk_level", "LOW"),
        "total_ids": total_ids,
        "timeline": timeline,
        "events": job_data.get("events", []),
        "gate": s_data.get("gate"),
        "capacity": s_data.get("capacity", job_data.get("capacity", DEFAULT_CAPACITY)),
        "density_alert": s_data.get("density_alert", job_data.get("density_alert", DEFAULT_DENSITY_ALERT)),
        "conf": s_data.get("conf", job_data.get("conf", DEFAULT_CONF)),
        "capacity_events": [],
        "cached": True,
        "mock": bool(job_data.get("mock", 0)),
    }


@app.get("/api/jobs/{job_id}/alerts.csv")
def download_alerts_csv(job_id: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    company_id = claims["company_id"]
    job_data = db_get_job(job_id, company_id)
    if not job_data:
        raise HTTPException(status_code=404, detail="Job not found.")

    csv_path = resolve_job_output_file(f"{job_id}_alerts.csv")
    if not csv_path:
        csv_path = OUTPUTS_DIR / f"{job_id}_alerts.csv"
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            wr = csv.writer(f)
            wr.writerow(["time_s", "alert", "state", "peak_density", "hotspot_people", "median_speed_bh"])
            for r in job_data.get("events", []):
                wr.writerow([r["time_s"], r["alert"], r["state"], r["peak_density"], r["hotspot_people"], r["median_speed_bh"]])

    return FileResponse(path=str(csv_path), media_type="text/csv", filename=f"crowdwatch_alerts_{job_id}.csv")


@app.get("/api/history")
def get_history(claims: Dict[str, Any] = Depends(get_current_claims)):
    return db_get_history(claims["company_id"], limit=25)


# -----------------------------------------------------------------------------
# Person Search, Snapshots, Alerts & Analytics Endpoints (Company-Scoped)
# -----------------------------------------------------------------------------

@app.post("/api/search")
def search_people(payload: SearchRequest, claims: Dict[str, Any] = Depends(get_current_claims)):
    res = search_people_by_description(
        company_id=claims["company_id"],
        query=payload.query,
        source_filter=payload.source_filter,
        top_k=payload.top_k,
        mock_mode=MOCK_MODE,
    )
    cams = {c["id"]: c for c in db_list_cameras(claims["company_id"])}
    for hit in res.get("results", []):
        if hit.get("camera_id") and not hit.get("job_id"):
            cam = cams.get(hit["camera_id"])
            if not cam or cam.get("source_type") != "simulated":
                hit["video_url"] = None
    return res


# -----------------------------------------------------------------------------
# Two-Stage Guided Demo Endpoints (`/api/demo/*`)
# -----------------------------------------------------------------------------

DEMO_PREANALYZE_STATE: Dict[str, Dict[str, Any]] = {}


class DemoPreanalyzePayload(BaseModel):
    reanalyze: bool = False
    hall_capacity: int = Field(default=12, ge=1, le=50000)


@app.get("/api/demo/status")
def get_demo_status(claims: Dict[str, Any] = Depends(get_current_claims)):
    cid = claims["company_id"]
    gate_path, gate_fb = resolve_demo_video_path("gate")
    hall_path, hall_fb = resolve_demo_video_path("hall")
    cams = db_list_cameras(cid)
    gate_cam = next((c for c in cams if c["role"] == "gate"), None)
    hall_cam = next((c for c in cams if c["role"] == "hall"), None)

    gate_cache = DEMO_CACHE_DIR / f"{cid}_gate_replay.json"
    hall_cache = DEMO_CACHE_DIR / f"{cid}_hall_replay.json"
    if not gate_cache.exists() and cid != "demo":
        gate_cache_demo = DEMO_CACHE_DIR / "demo_gate_replay.json"
    else:
        gate_cache_demo = None
    if not hall_cache.exists() and cid != "demo":
        hall_cache_demo = DEMO_CACHE_DIR / "demo_hall_replay.json"
    else:
        hall_cache_demo = None

    return {
        "mock": MOCK_MODE,
        "demo_videos_dir": str(DEMO_VIDEOS_DIR),
        "gate_video": gate_path.name,
        "gate_fallback": gate_fb,
        "hall_video": hall_path.name,
        "hall_fallback": hall_fb,
        "fallback_notice": "demo_videos/gate.mp4 or hall.mp4 missing; using bundled test.mp4 fallback." if (gate_fb or hall_fb) else "",
        "gate_camera": gate_cam,
        "hall_camera": hall_cam,
        "gate_cached": gate_cache.exists(),
        "hall_cached": hall_cache.exists(),
        "preanalyze": DEMO_PREANALYZE_STATE.get(cid, {"status": "idle", "gate_pct": 100 if gate_cache.exists() else 0, "hall_pct": 100 if hall_cache.exists() else 0}),
    }


@app.post("/api/demo/load")
def load_demo_footage(claims: Dict[str, Any] = Depends(get_current_claims)):
    """Auto-register or reset `Main Gate` & `Main Hall` simulated cameras for Stage 2 demo."""
    cid = claims["company_id"]
    cams = ensure_demo_cameras(company_id=cid, hall_capacity=12, force_demo_paths=True)
    return {
        "cameras": cams,
        "status": get_demo_status(claims),
    }


@app.post("/api/demo/preanalyze")
def preanalyze_demo_footage(payload: DemoPreanalyzePayload = DemoPreanalyzePayload(), claims: Dict[str, Any] = Depends(get_current_claims)):
    """Run Stage 2 pre-analysis (`prepare_demo`) in background so dashboard/demo replays instantly."""
    cid = claims["company_id"]
    cur = DEMO_PREANALYZE_STATE.get(cid, {})
    if cur.get("status") == "running":
        return {"status": "running", "state": cur}

    state = {"status": "running", "gate_pct": 0, "hall_pct": 0, "error": None, "summary": None}
    DEMO_PREANALYZE_STATE[cid] = state

    def _job():
        def _prog(role: str, pct: int) -> None:
            state[f"{role}_pct"] = pct

        try:
            summary = run_prepare_demo(
                company_id=cid,
                mock_mode=MOCK_MODE,
                reanalyze=payload.reanalyze,
                hall_capacity=payload.hall_capacity,
                progress_cb=_prog,
            )
            state["summary"] = summary
            state["gate_pct"] = 100
            state["hall_pct"] = 100
            state["status"] = "done"
            evaluate_venue_capacity_alerts(cid, broadcast=True)
            alert_hub.broadcast_threadsafe(cid, {"type": "kpi", "summary": get_analytics_summary(cid)})
        except Exception as exc:
            log.exception("Demo pre-analysis failed for %s", cid)
            state["status"] = "error"
            state["error"] = str(exc)

    threading.Thread(target=_job, daemon=True).start()
    return {"status": "running", "state": state}


@app.get("/api/demo/video/{role}")
def stream_demo_video(role: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    """Stream `demo_videos/{gate|hall}.mp4` (or `test.mp4` fallback) via HTTP 206 Range requests."""
    if role not in ("gate", "hall"):
        raise HTTPException(status_code=404, detail="Role must be 'gate' or 'hall'.")
    video_path, _ = resolve_demo_video_path(role)
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="Demo video not available.")
    return FileResponse(path=str(video_path), media_type="video/mp4", headers={"Accept-Ranges": "bytes"})


@app.get("/api/demo/overlays/{role}")
def get_demo_overlays(role: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    """Return cached timestamp-synchronized overlay JSON for `gate` or `hall` Stage 2 replay."""
    if role not in ("gate", "hall"):
        raise HTTPException(status_code=404, detail="Role must be 'gate' or 'hall'.")
    cid = claims["company_id"]
    cache_file = DEMO_CACHE_DIR / f"{cid}_{role}_replay.json"
    if not cache_file.exists():
        raise HTTPException(status_code=404, detail=f"No cached overlay replay for '{role}'. Run Pre-analyze footage first.")
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    st = db_get_venue_status(cid)
    data["venue_status"] = st
    if "hall_baseline" not in data:
        data["hall_baseline"] = st.get("starting_count", 0)
    return JSONResponse(data)


@app.get("/api/snapshots/thumb/{thumb_name}")
def get_thumbnail_image(thumb_name: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    clean = Path(thumb_name).name
    if not db_get_snapshot_owner(clean, claims["company_id"]):
        raise HTTPException(status_code=404, detail="Thumbnail not found or unauthorized.")
    file_path = THUMBNAILS_DIR / clean
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Thumbnail file missing.")
    return FileResponse(str(file_path), media_type="image/jpeg")


@app.get("/api/snapshots/{alert_id}")
def get_alert_snapshot(alert_id: str, claims: Dict[str, Any] = Depends(get_current_claims)):
    alerts = db_list_alerts(claims["company_id"], limit=500)
    match = next((a for a in alerts if a["id"] == alert_id), None)
    if not match or not match.get("snapshot_path"):
        raise HTTPException(status_code=404, detail="Snapshot not found or unauthorized.")
    snap_path = SNAPSHOTS_DIR / Path(match["snapshot_path"]).name
    if not snap_path.exists():
        raise HTTPException(status_code=404, detail="Snapshot image missing on disk.")
    return FileResponse(str(snap_path), media_type="image/jpeg")


@app.get("/api/alerts")
def list_alerts(
    alert_type: Optional[str] = None,
    status: Optional[str] = None,
    camera_id: Optional[str] = None,
    limit: int = 100,
    claims: Dict[str, Any] = Depends(get_current_claims),
):
    rows = db_list_alerts(claims["company_id"], alert_type=alert_type, status=status, camera_id=camera_id, limit=limit)
    for r in rows:
        r["snapshot_url"] = f"/api/snapshots/{r['id']}" if r.get("snapshot_path") else None
    return {"alerts": rows}


@app.patch("/api/alerts/{alert_id}")
def patch_alert(alert_id: str, payload: AlertPatchPayload, claims: Dict[str, Any] = Depends(get_current_claims)):
    updated = db_update_alert_status(alert_id, claims["company_id"], payload.status)
    if not updated:
        raise HTTPException(status_code=404, detail="Alert not found.")
    updated["snapshot_url"] = f"/api/snapshots/{updated['id']}" if updated.get("snapshot_path") else None
    alert_hub.broadcast_threadsafe(
        claims["company_id"],
        {"type": "alert_updated", "alert": updated, "summary": get_analytics_summary(claims["company_id"])},
    )
    return {"alert": updated}


@app.get("/api/analytics/occupancy")
def analytics_occupancy(claims: Dict[str, Any] = Depends(get_current_claims)):
    return {"series": get_occupancy_series(claims["company_id"])}


@app.get("/api/analytics/traffic")
def analytics_traffic(claims: Dict[str, Any] = Depends(get_current_claims)):
    return {"hourly": get_hourly_traffic(claims["company_id"])}


@app.get("/api/analytics/summary")
def analytics_summary(claims: Dict[str, Any] = Depends(get_current_claims)):
    return get_analytics_summary(claims["company_id"])


@app.get("/api/analytics/summary.csv")
def analytics_summary_csv(claims: Dict[str, Any] = Depends(get_current_claims)):
    csv_body = export_analytics_csv(claims["company_id"])
    return Response(
        content=csv_body,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=crowdwatch_analytics_summary.csv"},
    )


# -----------------------------------------------------------------------------
# Live Venue Capacity Control & Read-Only Gate Display Endpoints (Part 4)
# -----------------------------------------------------------------------------

class VenueCapacityPayload(BaseModel):
    capacity: int = Field(..., ge=1, le=50000)
    mismatch_tolerance: Optional[int] = Field(default=None, ge=0, le=1000)
    reason: str = ""


class VenueAdjustPayload(BaseModel):
    delta: int = Field(default=0, ge=-5000, le=5000)
    starting_count: Optional[int] = Field(default=None, ge=0, le=50000)
    reason: str = ""


class VenueResetPayload(BaseModel):
    reason: str = "Manual reset"


class VenueSimGateInPayload(BaseModel):
    count: int = Field(default=5, ge=1, le=500)


@app.get("/api/venue/status")
def get_venue_status(claims: Dict[str, Any] = Depends(get_current_claims)):
    return db_get_venue_status(claims["company_id"])


@app.get("/api/venue/capacity")
def get_venue_capacity(claims: Dict[str, Any] = Depends(get_current_claims)):
    st = db_get_venue_status(claims["company_id"])
    return {"capacity": st["capacity"], "mismatch_tolerance": st["mismatch_tolerance"], "status": st}


@app.put("/api/venue/capacity")
def put_venue_capacity(payload: VenueCapacityPayload, claims: Dict[str, Any] = Depends(get_current_claims)):
    cid = claims["company_id"]
    db_set_venue_capacity(
        cid,
        capacity=payload.capacity,
        actor_email=claims.get("email", "admin"),
        reason=payload.reason,
        mismatch_tolerance=payload.mismatch_tolerance,
    )
    st = evaluate_venue_capacity_alerts(cid, broadcast=True)
    alert_hub.broadcast_threadsafe(cid, {"type": "kpi", "summary": get_analytics_summary(cid)})
    return {"venue": st}


@app.post("/api/venue/adjust")
def post_venue_adjust(payload: VenueAdjustPayload, claims: Dict[str, Any] = Depends(get_current_claims)):
    cid = claims["company_id"]
    db_adjust_venue_counts(
        cid,
        delta=payload.delta,
        starting_count=payload.starting_count,
        actor_email=claims.get("email", "admin"),
        reason=payload.reason,
    )
    st = evaluate_venue_capacity_alerts(cid, broadcast=True)
    alert_hub.broadcast_threadsafe(cid, {"type": "kpi", "summary": get_analytics_summary(cid)})
    return {"venue": st}


@app.post("/api/venue/reset")
def post_venue_reset(payload: VenueResetPayload = VenueResetPayload(), claims: Dict[str, Any] = Depends(get_current_claims)):
    cid = claims["company_id"]
    camera_manager.reset_gate_sessions(cid)
    db_reset_venue_counts(cid, actor_email=claims.get("email", "admin"), reason=payload.reason)
    st = evaluate_venue_capacity_alerts(cid, broadcast=True)
    alert_hub.broadcast_threadsafe(cid, {"type": "kpi", "summary": get_analytics_summary(cid)})
    return {"venue": st}


@app.post("/api/venue/simulate-gate-in")
def post_venue_simulate_gate_in(payload: VenueSimGateInPayload = VenueSimGateInPayload(), claims: Dict[str, Any] = Depends(get_current_claims)):
    """Simulate real gate IN crossings on the gate camera for live capacity demos."""
    cid = claims["company_id"]
    cams = db_list_cameras(cid)
    gate_cam = next((c for c in cams if c.get("role") == "gate"), None)
    if not gate_cam:
        ensure_demo_cameras(cid, hall_capacity=12, force_demo_paths=False)
        cams = db_list_cameras(cid)
        gate_cam = next((c for c in cams if c.get("role") == "gate"), None)
    if not gate_cam:
        raise HTTPException(status_code=404, detail="No gate camera configured.")
    before_st = db_get_venue_status(cid)
    camera_manager.simulate_gate_in(cid, payload.count)
    metrics = dict(gate_cam.get("latest_metrics") or {})
    g = dict(metrics.get("gate") or {"in": 0, "out": 0, "inside": 0, "net": 0})
    g["in"] = int(g.get("in") or 0) + int(payload.count)
    g["net"] = g["in"] - int(g.get("out") or 0)
    g["inside"] = max(0, int(before_st.get("starting_count") or 0) + g["net"])
    metrics["gate"] = g
    db_set_camera_runtime(gate_cam["id"], status="online", last_frame_at=utc_now_iso(), latest_metrics=metrics)
    db_insert_occupancy_sample(
        company_id=cid,
        camera_id=gate_cam["id"],
        headcount=g["inside"],
        peak_density=float(metrics.get("peak_density") or 0.0),
        median_speed=metrics.get("median_speed"),
        gate_in=g["in"],
        gate_out=int(g.get("out") or 0),
        gate_inside=g["inside"],
    )
    db_log_venue_audit(cid, claims.get("email", "admin"), "simulate_gate_in", g["in"] - payload.count, g["in"], f"+{payload.count} simulated IN")
    st = evaluate_venue_capacity_alerts(cid, camera_id=gate_cam["id"], broadcast=True)
    alert_hub.broadcast_threadsafe(cid, {"type": "kpi", "summary": get_analytics_summary(cid)})
    return {"venue": st, "gate": g}


@app.post("/api/venue/sync-hall-baseline")
def post_sync_hall_baseline(claims: Dict[str, Any] = Depends(get_current_claims)):
    """Capture current Hall camera headcount as initial venue starting_count."""
    cid = claims["company_id"]
    st = db_get_venue_status(cid)
    hall_cnt = st.get("hall_headcount")
    if hall_cnt is None:
        hall_cache = DEMO_CACHE_DIR / f"{cid}_hall_replay.json"
        if hall_cache.exists():
            try:
                hc = json.loads(hall_cache.read_text(encoding="utf-8"))
                frames = hc.get("frames") or []
                hall_cnt = hc.get("hall_baseline") if hc.get("hall_baseline") is not None else (frames[0].get("count", 0) if frames else 0)
            except Exception:
                hall_cnt = 0
        else:
            hall_cnt = 0
    db_latch_hall_baseline(cid, int(hall_cnt), actor_email=claims.get("email", "admin"), reason="Synced baseline from Hall count", force=True)
    st = evaluate_venue_capacity_alerts(cid, broadcast=True)
    alert_hub.broadcast_threadsafe(cid, {"type": "kpi", "summary": get_analytics_summary(cid)})
    return {"venue": st}


@app.get("/api/venue/audit")
def get_venue_audit(limit: int = 50, claims: Dict[str, Any] = Depends(get_current_claims)):
    return {"audit": db_list_venue_audit(claims["company_id"], limit=limit)}


@app.get("/api/venue/display")
def get_venue_display(token: str = Query(..., min_length=8)):
    comp = db_get_company_by_display_token(token)
    if not comp:
        raise HTTPException(status_code=404, detail="Invalid display token.")
    st = db_get_venue_status(comp["id"])
    return {
        "company_name": st["company_name"],
        "starting_count": st["starting_count"],
        "gate_in": st["gate_in"],
        "gate_out": st["gate_out"],
        "inside": st["inside"],
        "capacity": st["capacity"],
        "free": st["free"],
        "over_by": st["over_by"],
        "pct": st["pct"],
        "state": st["state"],
        "advisory_notice": st["advisory_notice"],
        "updated_at": st["updated_at"],
    }


@app.get("/api/export")
def export_company_bundle(claims: Dict[str, Any] = Depends(get_current_claims)):
    cid = claims["company_id"]
    return {
        "exported_at": utc_now_iso(),
        "company": db_get_company(cid),
        "cameras": db_list_cameras(cid),
        "alerts": db_list_alerts(cid, limit=500),
        "summary": get_analytics_summary(cid),
        "jobs": db_get_history(cid, limit=50),
    }


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
