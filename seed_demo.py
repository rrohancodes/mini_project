"""Idempotent demo tenant seed script for CrowdWatch.

Ensures the `demo` organization (`demo@crowdwatch.ai` / `demo123`) has two ready-to-stream
simulated cameras backed by bundled `test.mp4`:
  1. Main Gate (`gate` role with virtual counting line)
  2. Main Hall (`hall` role with capacity=25 for immediate 80%/100% surge/fall alerts)

Also pre-warms a few frames from `test.mp4` into occupancy samples, alerts, and Person Search
thumbnails so every dashboard tab works immediately on first sign-in.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2

from core.config import BASE_DIR, DATA_DIR
from core.db import db_create_camera, db_list_alerts, db_list_cameras, init_db
from core.live import CameraSession


def seed_demo(mock_mode: bool = True) -> None:
    init_db()
    cams = db_list_cameras("demo")

    if not any(c["role"] == "gate" for c in cams):
        gate_cam = db_create_camera(
            "demo",
            {
                "name": "Main Gate",
                "role": "gate",
                "source_type": "simulated",
                "source_ref": "test.mp4",
                "counting_line": {"x1": 0.12, "y1": 0.52, "x2": 0.88, "y2": 0.52, "in_dx": 0.0, "in_dy": 1.0},
                "capacity": 50,
                "density_alert": 0.66,
                "conf": 0.25,
                "fall_sensitivity": 0.60,
                "status": "online",
            },
        )
        print(f"[SEED] Created Gate camera: {gate_cam['id']}")
    else:
        gate_cam = next(c for c in cams if c["role"] == "gate")

    if not any(c["role"] == "hall" for c in cams):
        hall_cam = db_create_camera(
            "demo",
            {
                "name": "Main Hall",
                "role": "hall",
                "source_type": "simulated",
                "source_ref": "test.mp4",
                "capacity": 12,
                "density_alert": 0.50,
                "conf": 0.25,
                "fall_sensitivity": 0.65,
                "status": "online",
            },
        )
        print(f"[SEED] Created Hall camera: {hall_cam['id']}")
    else:
        hall_cam = next(c for c in cams if c["role"] == "hall")

    # Warm initial alerts, occupancy points & search index if demo alerts are currently empty
    sample_vid = BASE_DIR / "test.mp4"
    if sample_vid.exists() and len(db_list_alerts("demo", limit=5)) == 0:
        cap = cv2.VideoCapture(str(sample_vid))
        sess_g = CameraSession(gate_cam, mock_mode=mock_mode)
        sess_h = CameraSession(hall_cam, mock_mode=mock_mode)
        try:
            for idx in range(135):
                ok, frame = cap.read()
                if not ok:
                    break
                if idx % 3 != 0:
                    continue
                h, w = frame.shape[:2]
                if w > 640:
                    frame = cv2.resize(frame, (640, int(h * 640.0 / w)))
                sess_g.last_sample_mono = 0.0 if idx % 15 == 0 else sess_g.last_sample_mono
                sess_h.last_sample_mono = 0.0 if idx % 15 == 0 else sess_h.last_sample_mono
                sess_g.process_bgr_frame(frame)
                sess_h.process_bgr_frame(frame)
        finally:
            cap.release()
        print("[SEED] Populated initial telemetry, alerts, and Person Search thumbnails from test.mp4.")

    print(f"[SEED COMPLETE] DATA_DIR={DATA_DIR} | Demo login: demo@crowdwatch.ai / demo123")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--mock", action="store_true", help="Use mock detector during initial frame warm-up")
    args = p.parse_args()
    seed_demo(mock_mode=args.mock)
