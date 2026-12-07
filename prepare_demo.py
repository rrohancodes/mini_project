"""Demo Footage Pre-Analyzer & Cache Builder (`prepare_demo.py`).

Runs both Stage 2 demo videos (`demo_videos/gate.mp4` and `demo_videos/hall.mp4`,
falling back cleanly to `test.mp4` if either is missing) through the unified
`CrowdAnalyzer` pipeline once, storing under `DATA_DIR`:
  - Synchronized overlay timeline JSON (`DATA_DIR/demo_cache/{gate|hall}_replay.json`)
  - Demo company cameras (`Main Gate` + `Main Hall`) in `crowd.db`
  - Timestamp-accurate alert rows & JPEG snapshots in `DATA_DIR/snapshots`
  - Downsampled occupancy/gate telemetry in `occupancy_samples`
  - CLIP/mock person embeddings & thumbnails for instant `#search` replay

Usage:
  python prepare_demo.py               # Real GPU/CPU inference (uses cache unless --reanalyze)
  python prepare_demo.py --mock        # Fast mock pre-analysis for CPU dev/testing
  python prepare_demo.py --reanalyze   # Force recompute even if cached JSON exists
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import cv2

from core.config import (
    DEMO_CACHE_DIR,
    DEMO_VIDEOS_DIR,
    SNAPSHOTS_DIR,
    resolve_demo_video_path,
)
from core.db import (
    db_clear_people_for_source,
    db_create_alert,
    db_create_camera,
    db_insert_occupancy_sample,
    db_latch_hall_baseline,
    db_list_cameras,
    db_set_camera_runtime,
    db_update_camera,
    init_db,
    utc_now_iso,
)
from core.fall import FallDetector
from core.gate import GateCounter
from core.search import PersonIndexer
from crowd_density import CrowdAnalyzer


def _file_sig(path: Path) -> str:
    h = hashlib.sha256()
    st = path.stat()
    h.update(f"{path.name}:{st.st_size}:{int(st.st_mtime)}".encode("utf-8"))
    return h.hexdigest()[:20]


def _load_ground_truth() -> Dict[str, Any]:
    gt_path = DEMO_VIDEOS_DIR / "ground_truth.json"
    if gt_path.exists():
        try:
            return json.loads(gt_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def ensure_demo_cameras(company_id: str = "demo", hall_capacity: int = 12, force_demo_paths: bool = False) -> Dict[str, Dict[str, Any]]:
    """Auto-register or update `Main Gate` and `Main Hall` simulated cameras for `company_id`."""
    init_db()
    cams = db_list_cameras(company_id)
    gt = _load_ground_truth()
    default_line = gt.get("counting_line") or {
        "x1": 0.12, "y1": 0.52, "x2": 0.88, "y2": 0.52, "in_dx": 0.0, "in_dy": 1.0,
    }
    eff_hall_cap = int(gt.get("hall_capacity", hall_capacity))

    gate_cam = next((c for c in cams if c["role"] == "gate"), None)
    if gate_cam is None:
        gate_cam = db_create_camera(
            company_id,
            {
                "name": "Main Gate",
                "role": "gate",
                "source_type": "simulated",
                "source_ref": "demo_videos/gate.mp4",
                "counting_line": default_line,
                "capacity": 50,
                "density_alert": 0.66,
                "conf": 0.25,
                "fall_sensitivity": 0.60,
                "status": "online",
            },
        )
    elif force_demo_paths:
        gate_cam = db_update_camera(
            gate_cam["id"],
            company_id,
            {
                "name": "Main Gate",
                "source_type": "simulated",
                "source_ref": "demo_videos/gate.mp4",
                "counting_line": default_line,
            },
        ) or gate_cam

    hall_cam = next((c for c in cams if c["role"] == "hall"), None)
    if hall_cam is None:
        hall_cam = db_create_camera(
            company_id,
            {
                "name": "Main Hall",
                "role": "hall",
                "source_type": "simulated",
                "source_ref": "demo_videos/hall.mp4",
                "capacity": eff_hall_cap,
                "density_alert": 0.50,
                "conf": 0.25,
                "fall_sensitivity": 0.65,
                "status": "online",
            },
        )
    elif force_demo_paths:
        hall_cam = db_update_camera(
            hall_cam["id"],
            company_id,
            {
                "name": "Main Hall",
                "source_type": "simulated",
                "source_ref": "demo_videos/hall.mp4",
                "capacity": eff_hall_cap,
            },
        ) or hall_cam

    return {"gate": gate_cam, "hall": hall_cam}


def _map_alert_type(name: str) -> str:
    u = (name or "").upper()
    if "FALL" in u:
        return "fall"
    if "80%" in u or "WARNING" in u:
        return "capacity_warning"
    if "OVER CAPACITY" in u:
        return "over_capacity"
    if "STALLED" in u:
        return "crowd_stalled"
    if "RUNNING" in u or "SURGE" in u:
        return "running"
    return "high_density"


def prepare_role_cache(
    role: str,
    cam: Dict[str, Any],
    company_id: str = "demo",
    *,
    mock_mode: bool = False,
    reanalyze: bool = False,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """Run `CrowdAnalyzer` over demo video for `role` (`gate` or `hall`) and persist replay JSON."""
    video_path, is_fallback = resolve_demo_video_path(role)
    cache_file = DEMO_CACHE_DIR / f"{company_id}_{role}_replay.json"
    sig = _file_sig(video_path)

    if cache_file.exists() and not reanalyze:
        try:
            existing = json.loads(cache_file.read_text(encoding="utf-8"))
            if existing.get("video_sig") == sig and existing.get("mock") == bool(mock_mode) and existing.get("frames"):
                if progress_cb:
                    progress_cb(role, 100)
                return existing
        except Exception:
            pass

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open demo video: {video_path}")

    src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    w_orig = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 640
    h_orig = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 360

    target_w = min(w_orig, 640)
    target_h = max(2, int(h_orig * (target_w / max(w_orig, 1))) // 2 * 2)

    gate_counter = GateCounter.from_config(cam.get("counting_line"), fps=src_fps) if role == "gate" else None
    fall_detector = FallDetector(
        sensitivity=float(cam.get("fall_sensitivity", 0.65)),
        frame_interval=4,
        max_crops_per_frame=4,
    ) if role == "hall" else None
    db_clear_people_for_source(company_id, camera_id=cam["id"])
    indexer = PersonIndexer(
        source_type="camera",
        source_name=cam["name"],
        source_role=role,
        camera_id=cam["id"],
        interval_secs=1.0,
        mock_mode=mock_mode,
    )

    analyzer = CrowdAnalyzer(
        camera_id=cam["id"],
        company_id=company_id,
        role=role,
        model_name="yolov8s.pt" if not mock_mode else "yolov8m.pt",
        conf=float(cam.get("conf", 0.25)),
        imgsz=640,
        density_alert=float(cam.get("density_alert", 0.50 if role == "hall" else 0.66)),
        capacity=int(cam.get("capacity", 12 if role == "hall" else 50)),
        src_fps=src_fps,
        mock_mode=mock_mode,
        gate_counter=gate_counter,
        fall_detector=fall_detector,
        person_indexer=indexer,
    )

    # Store overlays every frame (or every 2nd frame on long >20s clips) for smooth interpolation
    stride_overlay = 1 if total_frames <= 600 else 2
    sample_stride = max(1, int(round(src_fps * 2.0)))
    overlay_frames: List[Dict[str, Any]] = []
    cached_events: List[Dict[str, Any]] = []

    idx = 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            idx += 1
            if frame.shape[1] != target_w or frame.shape[0] != target_h:
                frame_small = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
            else:
                frame_small = frame

            t_s = round(idx / max(src_fps, 1.0), 2)
            res = analyzer.process_frame(
                frame_small,
                timestamp_s=t_s,
                draw=False,
                include_grid=(role == "hall" and (idx % stride_overlay == 1 or stride_overlay == 1)),
            )

            # Persist exact-timestamp START alerts + snapshots into crowd.db
            for ev in res.get("triggered_events", []):
                cached_events.append(ev)
                if ev.get("state") == "START":
                    snap_name = f"snap_{company_id}_{uuid.uuid4().hex[:10]}.jpg"
                    vis = frame_small.copy()
                    if ev.get("bbox"):
                        x1, y1, x2, y2 = ev["bbox"]
                        cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 0, 255), 3)
                    try:
                        cv2.imwrite(str(SNAPSHOTS_DIR / snap_name), vis, [cv2.IMWRITE_JPEG_QUALITY, 80])
                    except Exception:
                        snap_name = None
                    db_create_alert(
                        company_id=company_id,
                        alert_type=ev.get("alert_type") or _map_alert_type(ev.get("alert", "")),
                        severity=ev.get("severity", "warning"),
                        message=f"{ev.get('alert')} ({t_s}s)",
                        camera_id=cam["id"],
                        source_name=cam["name"],
                        snapshot_path=snap_name,
                        metadata={"camera_role": role, "timestamp_s": t_s, "count": res["count"]},
                    )

            if idx % sample_stride == 0:
                g = res.get("gate") or {}
                db_insert_occupancy_sample(
                    company_id=company_id,
                    camera_id=cam["id"],
                    headcount=res["count"],
                    peak_density=res["peak_density"],
                    median_speed=res["median_speed"],
                    gate_in=int(g.get("in", 0)),
                    gate_out=int(g.get("out", 0)),
                    gate_inside=int(g.get("inside", 0)),
                )

            if idx == 1 or idx % stride_overlay == 0 or res.get("triggered_events"):
                compact_boxes = [
                    {
                        "id": b["id"],
                        "norm_bbox": [round(float(v), 3) for v in b["norm_bbox"]],
                        "speed_bh": b["speed_bh"],
                        "in_hotspot": b["in_hotspot"],
                        "falling": b["falling"],
                    }
                    for b in res["boxes"]
                ]
                compact_grid = (
                    [[round(float(val), 2) for val in row] for row in res["density_grid"]]
                    if res["density_grid"]
                    else None
                )
                overlay_frames.append({
                    "t": t_s,
                    "count": res["count"],
                    "capacity": res["capacity"],
                    "peak_density": res["peak_density"],
                    "risk_level": res["risk_level"],
                    "median_speed": res["median_speed"],
                    "pose_keypoints": res["pose_keypoints"],
                    "boxes": compact_boxes,
                    "density_grid": compact_grid,
                    "gate": res["gate"],
                    "active_alerts": res["active_alerts"],
                })

            if progress_cb and total_frames > 0 and idx % 20 == 0:
                progress_cb(role, min(98, int((idx / total_frames) * 100)))
    finally:
        cap.release()

    summary = analyzer.get_summary()
    last_frame_data = overlay_frames[-1] if overlay_frames else {}
    db_set_camera_runtime(
        cam["id"],
        status="online",
        last_frame_at=utc_now_iso(),
        latest_metrics={
            "count": last_frame_data.get("count", 0),
            "capacity": cam.get("capacity", 50),
            "peak_density": summary.get("peak_density", 0.0),
            "risk_level": summary.get("risk_level", "LOW"),
            "median_speed": summary.get("median_speed"),
            "gate": summary.get("gate"),
            "fps": round(src_fps, 1),
        },
    )

    payload = {
        "role": role,
        "camera_id": cam["id"],
        "camera_name": cam["name"],
        "source_file": video_path.name,
        "source_fallback": is_fallback,
        "video_sig": sig,
        "mock": bool(mock_mode),
        "fps": round(src_fps, 2),
        "duration_s": round(idx / max(src_fps, 1.0), 2),
        "width": target_w,
        "height": target_h,
        "counting_line": cam.get("counting_line"),
        "capacity": int(cam.get("capacity", 50)),
        "generated_at": utc_now_iso(),
        "summary": summary,
        "events": cached_events,
        "frames": overlay_frames,
    }
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    if progress_cb:
        progress_cb(role, 100)
    return payload


def _compute_initial_hall_baseline(hall_frames: List[Dict[str, Any]], gt: Dict[str, Any]) -> int:
    if gt.get("hall_baseline") is not None:
        return max(0, int(gt["hall_baseline"]))
    if gt.get("starting_count") is not None:
        return max(0, int(gt["starting_count"]))
    initial_counts = [int(f.get("count", 0)) for f in (hall_frames or [])[:15] if int(f.get("count", 0)) > 0]
    if initial_counts:
        initial_counts.sort()
        return int(initial_counts[len(initial_counts) // 2])
    return int(hall_frames[0].get("count", 0)) if hall_frames else 0


def run_prepare_demo(
    company_id: str = "demo",
    *,
    mock_mode: bool = False,
    reanalyze: bool = False,
    hall_capacity: int = 12,
    progress_cb: Optional[Callable[[str, int], None]] = None,
) -> Dict[str, Any]:
    """Ensure demo cameras exist, detect initial Hall baseline first, then pre-analyze Gate + Hall."""
    cams = ensure_demo_cameras(company_id=company_id, hall_capacity=hall_capacity, force_demo_paths=False)
    gt = _load_ground_truth()
    t0 = time.perf_counter()

    # 1. Analyze Hall first so initial existing Hall occupancy seeds starting_count
    hall_res = prepare_role_cache("hall", cams["hall"], company_id, mock_mode=mock_mode, reanalyze=reanalyze, progress_cb=progress_cb)
    hall_baseline = _compute_initial_hall_baseline(hall_res.get("frames", []), gt)
    db_latch_hall_baseline(
        company_id,
        hall_baseline,
        actor_email="prepare_demo:hall",
        reason=f"Initial Hall count from {hall_res['source_file']}",
        force=True,
    )

    # 2. Analyze Gate and compute consistent Total Inside = hall_baseline + IN - OUT across every frame
    gate_res = prepare_role_cache("gate", cams["gate"], company_id, mock_mode=mock_mode, reanalyze=reanalyze, progress_cb=progress_cb)

    hall_res["hall_baseline"] = hall_baseline
    gate_res["hall_baseline"] = hall_baseline
    for fr in gate_res.get("frames", []):
        g = fr.get("gate")
        if isinstance(g, dict):
            fr["hall_baseline"] = hall_baseline
            fr["venue_inside"] = max(0, hall_baseline + int(g.get("in") or 0) - int(g.get("out") or 0))
    for fr in hall_res.get("frames", []):
        fr["hall_baseline"] = hall_baseline

    (DEMO_CACHE_DIR / f"{company_id}_hall_replay.json").write_text(json.dumps(hall_res), encoding="utf-8")
    (DEMO_CACHE_DIR / f"{company_id}_gate_replay.json").write_text(json.dumps(gate_res), encoding="utf-8")

    # Sync Gate runtime summary inside count consistently
    gate_counts = dict(gate_res.get("summary", {}).get("gate") or {"in": 0, "out": 0, "inside": 0, "net": 0})
    gate_counts["inside"] = max(0, hall_baseline + int(gate_counts.get("in") or 0) - int(gate_counts.get("out") or 0))
    gate_last = gate_res.get("frames", [])[-1] if gate_res.get("frames") else {}
    db_set_camera_runtime(
        cams["gate"]["id"],
        status="online",
        last_frame_at=utc_now_iso(),
        latest_metrics={
            "count": gate_last.get("count", 0),
            "capacity": cams["gate"].get("capacity", 50),
            "peak_density": gate_res.get("summary", {}).get("peak_density", 0.0),
            "risk_level": gate_res.get("summary", {}).get("risk_level", "LOW"),
            "median_speed": gate_res.get("summary", {}).get("median_speed"),
            "gate": gate_counts,
            "fps": gate_res.get("fps", 25.0),
        },
    )

    dt = round(time.perf_counter() - t0, 2)
    return {
        "company_id": company_id,
        "elapsed_s": dt,
        "hall_baseline": hall_baseline,
        "gate": {
            "camera_id": cams["gate"]["id"],
            "source_file": gate_res["source_file"],
            "source_fallback": gate_res["source_fallback"],
            "frames_cached": len(gate_res["frames"]),
            "gate_counts": gate_counts,
        },
        "hall": {
            "camera_id": cams["hall"]["id"],
            "source_file": hall_res["source_file"],
            "source_fallback": hall_res["source_fallback"],
            "frames_cached": len(hall_res["frames"]),
            "max_people": hall_res["summary"].get("max_people"),
            "risk_level": hall_res["summary"].get("risk_level"),
            "events": len(hall_res["events"]),
        },
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Pre-analyze CrowdWatch Stage 2 Demo Footage for instant replay")
    p.add_argument("--mock", action="store_true", help="Use mock detections (CPU / zero GPU)")
    p.add_argument("--reanalyze", action="store_true", help="Force re-running analysis even if cached")
    p.add_argument("--capacity", type=int, default=12, help="Default Main Hall capacity limit")
    p.add_argument("--company", default="demo", help="Target company_id (default: demo)")
    args = p.parse_args()

    out = run_prepare_demo(
        company_id=args.company,
        mock_mode=args.mock,
        reanalyze=args.reanalyze,
        hall_capacity=args.capacity,
    )
    print(f"[PREPARE DEMO] Done in {out['elapsed_s']}s")
    print(f"  Gate: src={out['gate']['source_file']} (fallback={out['gate']['source_fallback']}) frames={out['gate']['frames_cached']} counts={out['gate']['gate_counts']}")
    print(f"  Hall: src={out['hall']['source_file']} (fallback={out['hall']['source_fallback']}) frames={out['hall']['frames_cached']} max_ppl={out['hall']['max_people']} events={out['hall']['events']}")


if __name__ == "__main__":
    main()
