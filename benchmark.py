"""Per-stage pipeline throughput benchmark (`benchmark.py`).

Measures per-frame latency (ms) and effective FPS across each stage:
  1. Video Decode (cv2.VideoCapture + resize to inference resolution)
  2. Person Detection (YOLOv8 or mock generator)
  3. Tracking + Spatial Density Grid + Speed (MultiObjectTracker + Gaussian grid)
  4. Pose / Fall Heuristic (MediaPipe or bbox fallback)
  5. CLIP Appearance Embedding (OpenCLIP or mock histogram)

Run with `python benchmark.py --mock --frames 60` locally, or `python benchmark.py --frames 100`
on Google Colab T4 GPU to inspect hardware bottlenecks.
"""

from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path
from typing import List

import cv2
import numpy as np

from core.fall import FallDetector
from core.search import SharedCLIPEmbedder
from core.tracker import MultiObjectTracker
from crowd_density import SharedYOLODetector, density_map, downsample_grid, mock_detect_people


def _report_stage(name: str, times_ms: List[float]) -> None:
    if not times_ms:
        print(f"  {name:<26} : skipped")
        return
    avg_ms = statistics.mean(times_ms)
    fps = 1000.0 / max(avg_ms, 1e-4)
    print(f"  {name:<26} : {avg_ms:7.2f} ms/frame  ({fps:6.1f} FPS)")


def run_benchmark(source: str, model_name: str, imgsz: int, max_frames: int, mock_mode: bool) -> None:
    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        raise SystemExit(f"Cannot open video source: {source}")

    tracker = MultiObjectTracker()
    fall_det = FallDetector(frame_interval=1, max_crops_per_frame=4)

    t_decode, t_yolo, t_track_density, t_pose, t_clip = [], [], [], [], []
    print(f"\nRunning CrowdWatch Benchmark ({'MOCK' if mock_mode else model_name}, imgsz={imgsz}, frames={max_frames})...\n")

    for idx in range(max_frames):
        t0 = time.perf_counter()
        ok, frame = cap.read()
        if not ok:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = cap.read()
        h, w = frame.shape[:2]
        if w > imgsz:
            frame = cv2.resize(frame, (imgsz, int(h * imgsz / w)))
        t1 = time.perf_counter()
        t_decode.append((t1 - t0) * 1000.0)

        t0 = time.perf_counter()
        if mock_mode:
            dets = mock_detect_people(frame.shape[:2], idx + 1, role="hall")
        else:
            dets, _ = SharedYOLODetector.predict_persons(frame, model_name=model_name, conf=0.25, imgsz=imgsz)
        t1 = time.perf_counter()
        t_yolo.append((t1 - t0) * 1000.0)

        t0 = time.perf_counter()
        tracks = tracker.update(dets)
        people = [((x1 + x2) * 0.5, (y1 + y2) * 0.5, max(y2 - y1, 1)) for x1, y1, x2, y2, _, _ in tracks]
        dmap = density_map(people, frame.shape[:2], 0.35)
        _ = downsample_grid(dmap, 4.0, 32, 18)
        t1 = time.perf_counter()
        t_track_density.append((t1 - t0) * 1000.0)

        boxes_payload = [{"id": tid, "bbox": [x1, y1, x2, y2]} for x1, y1, x2, y2, tid, _ in tracks[:4]]
        t0 = time.perf_counter()
        fall_det.update(frame, boxes_payload, idx + 1, 25.0, (idx + 1) / 25.0)
        t1 = time.perf_counter()
        t_pose.append((t1 - t0) * 1000.0)

        if idx % 10 == 0 and boxes_payload:
            x1, y1, x2, y2 = boxes_payload[0]["bbox"]
            crop = frame[max(0, y1):y2, max(0, x1):x2]
            if crop.size > 0:
                t0 = time.perf_counter()
                SharedCLIPEmbedder.encode_image(crop, mock_mode=mock_mode)
                t1 = time.perf_counter()
                t_clip.append((t1 - t0) * 1000.0)

    cap.release()
    print("=== Stage Breakdown ===")
    _report_stage("1. Decode + Resize", t_decode)
    _report_stage("2. YOLO Detection", t_yolo)
    _report_stage("3. Tracker + Density Grid", t_track_density)
    _report_stage("4. Fall / Pose Analysis", t_pose)
    _report_stage("5. CLIP Crop Embedding", t_clip)

    total_ms = statistics.mean(t_decode) + statistics.mean(t_yolo) + statistics.mean(t_track_density) + (statistics.mean(t_pose) * 0.25)
    print("-" * 55)
    print(f"  Estimated Live Pipeline  : {total_ms:7.2f} ms/frame  ({1000.0 / max(total_ms, 1e-4):6.1f} FPS) [pose every 4 frames]")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="CrowdWatch Stage Benchmark")
    p.add_argument("--source", default="test.mp4")
    p.add_argument("--model", default="yolov8s.pt")
    p.add_argument("--imgsz", type=int, default=640)
    p.add_argument("--frames", type=int, default=50)
    p.add_argument("--mock", action="store_true")
    args = p.parse_args()
    run_benchmark(args.source, args.model, args.imgsz, args.frames, args.mock)
