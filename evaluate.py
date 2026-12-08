"""Generate `results/evaluation.md` and `results/evaluation.json` from real measured runs.

Usage:
  python evaluate.py           # Real GPU/CPU inference (run on Colab T4 GPU)
  python evaluate.py --mock    # CPU mock verification run (clearly labeled MOCK)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

import cv2
import httpx
import numpy as np
import websockets

from core.config import BASE_DIR, DEMO_VIDEOS_DIR, resolve_demo_video_path
from core.fall import FallDetector
from core.search import SharedCLIPEmbedder
from core.tracker import MultiObjectTracker
from crowd_density import CrowdAnalyzer, SharedYOLODetector, density_map, downsample_grid, mock_detect_people
from prepare_demo import run_prepare_demo


def _measure_stages(video_path: Path, max_frames: int, mock_mode: bool) -> Dict[str, Any]:
    cap = cv2.VideoCapture(str(video_path))
    tracker = MultiObjectTracker()
    fall_det = FallDetector(frame_interval=1, max_crops_per_frame=4)
    t_dec, t_det, t_trk, t_pose, t_clip = [], [], [], [], []
    for i in range(max_frames):
        t0 = time.perf_counter()
        ok, frame = cap.read()
        if not ok:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = cap.read()
        h, w = frame.shape[:2]
        if w > 640:
            frame = cv2.resize(frame, (640, int(h * 640 / w)))
        t1 = time.perf_counter()
        if mock_mode:
            dets = mock_detect_people(frame.shape[:2], i + 1, role="hall")
        else:
            dets, _ = SharedYOLODetector.predict_persons(frame, model_name="yolov8s.pt", conf=0.25, imgsz=640)
        t2 = time.perf_counter()
        tracks = tracker.update(dets)
        people = [((x1 + x2) * 0.5, (y1 + y2) * 0.5, max(y2 - y1, 1)) for x1, y1, x2, y2, _, _ in tracks]
        dmap = density_map(people, frame.shape[:2], 0.35)
        _ = downsample_grid(dmap, 4.0, 32, 18)
        t3 = time.perf_counter()
        boxes_payload = [{"id": tid, "bbox": [x1, y1, x2, y2]} for x1, y1, x2, y2, tid, _ in tracks[:4]]
        if boxes_payload:
            fall_det.update(frame, boxes_payload, i + 1, 25.0, (i + 1) / 25.0)
        t4 = time.perf_counter()
        if boxes_payload and i % 10 == 0:
            x1, y1, x2, y2 = [int(v) for v in boxes_payload[0]["bbox"]]
            crop = frame[max(0, y1):max(1, y2), max(0, x1):max(1, x2)]
            if crop.size > 0:
                SharedCLIPEmbedder.encode_image(crop, mock_mode=mock_mode)
            t5 = time.perf_counter()
            t_clip.append((t5 - t4) * 1000.0)
        t_dec.append((t1 - t0) * 1000.0)
        t_det.append((t2 - t1) * 1000.0)
        t_trk.append((t3 - t2) * 1000.0)
        t_pose.append((t4 - t3) * 1000.0)
    cap.release()
    total_ms = statistics.mean(t_dec) + statistics.mean(t_det) + statistics.mean(t_trk) + statistics.mean(t_pose)
    return {
        "decode_ms": round(statistics.mean(t_dec), 2),
        "detect_ms": round(statistics.mean(t_det), 2),
        "track_density_ms": round(statistics.mean(t_trk), 2),
        "pose_ms": round(statistics.mean(t_pose), 2),
        "clip_ms": round(statistics.mean(t_clip), 2) if t_clip else 0.0,
        "end_to_end_fps": round(1000.0 / max(total_ms, 0.01), 1),
    }


async def _measure_live_ws(port: int, gate_vid: Path, hall_vid: Path, mock_mode: bool) -> Dict[str, Any]:
    tmp = Path(tempfile.mkdtemp(prefix="cw_eval_"))
    env = os.environ.copy()
    env["DATA_DIR"] = str(tmp)
    cmd = [os.sys.executable, str(BASE_DIR / "server.py"), "--host", "127.0.0.1", "--port", str(port)]
    if mock_mode:
        cmd.append("--mock")
    proc = subprocess.Popen(cmd, cwd=str(BASE_DIR), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    ws_base = f"ws://127.0.0.1:{port}"
    out: Dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(base_url=base, timeout=30.0) as client:
            for _ in range(50):
                try:
                    if (await client.get("/api/info")).status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.25)
            reg = await client.post("/api/auth/register", json={
                "company_name": "Eval Venue", "email": "eval@test.io", "full_name": "Eval", "password": "password123",
            })
            tok = reg.json()["access_token"]
            h = {"Authorization": f"Bearer {tok}"}
            c1 = (await client.post("/api/cameras", headers=h, json={"name": "Gate", "role": "gate", "source_type": "webcam"})).json()["camera"]["id"]
            c2 = (await client.post("/api/cameras", headers=h, json={"name": "Hall", "role": "hall", "source_type": "webcam"})).json()["camera"]["id"]

            async def _stream(cid: str, vp: Path) -> Dict[str, Any]:
                cap = cv2.VideoCapture(str(vp))
                lats: List[float] = []
                fps_vals: List[float] = []
                async with websockets.connect(f"{ws_base}/ws/camera/{cid}?token={tok}") as ws:
                    for _ in range(15):
                        ok, fr = cap.read()
                        if not ok:
                            break
                        fr = cv2.resize(fr, (640, 360))
                        _, jpg = cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])
                        t0 = time.perf_counter()
                        await ws.send(jpg.tobytes())
                        msg = json.loads(await ws.recv())
                        lats.append((time.perf_counter() - t0) * 1000.0)
                        fps_vals.append(float(msg.get("fps") or 0.0))
                cap.release()
                return {"avg_latency_ms": round(statistics.mean(lats), 1), "avg_fps": round(statistics.mean(fps_vals), 1)}

            r1, r2 = await asyncio.gather(_stream(c1, gate_vid), _stream(c2, hall_vid))
            out["ws_dual_camera"] = {"gate": r1, "hall": r2}

            await client.post("/api/demo/load", headers=h)
            await client.post("/api/demo/preanalyze", headers=h, json={"reanalyze": True})
            for _ in range(120):
                st = (await client.get("/api/demo/status", headers=h)).json()
                if st.get("gate_cached") and st.get("hall_cached") and st.get("preanalyze", {}).get("status") == "done":
                    break
                await asyncio.sleep(0.3)

            sr = (await client.post("/api/search", headers=h, json={"query": "man in a red hoodie", "source_filter": "hall", "top_k": 5})).json()
            out["search_red_hoodie_top3"] = [
                {"source_role": x.get("source_role"), "video_url": x.get("video_url"), "match_score": x.get("match_score"), "timestamp_s": x.get("timestamp_s")}
                for x in (sr.get("results") or [])[:3]
            ]
            al = (await client.get("/api/alerts", headers=h)).json().get("alerts", [])
            out["fall_alerts"] = [
                {"message": a.get("message"), "snapshot": a.get("snapshot_path")}
                for a in al if a.get("alert_type") == "fall"
            ]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except Exception:
            proc.kill()
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--mock", action="store_true", help="Run evaluation in mock mode")
    args = p.parse_args()

    gate_vid, gate_fb = resolve_demo_video_path("gate")
    hall_vid, hall_fb = resolve_demo_video_path("hall")
    gt_path = DEMO_VIDEOS_DIR / "ground_truth.json"
    gt = json.loads(gt_path.read_text(encoding="utf-8")) if gt_path.exists() else {}

    demo_out = run_prepare_demo("demo", mock_mode=args.mock, reanalyze=True, hall_capacity=12)
    stage_timings = _measure_stages(hall_vid, 40, args.mock)
    live_metrics = asyncio.run(_measure_live_ws(18948, gate_vid, hall_vid, args.mock))

    gate_cnt = demo_out["gate"]["gate_counts"] or {}
    gt_in = gt.get("gate_in")
    gt_out = gt.get("gate_out")
    in_err = (gate_cnt.get("in", 0) - gt_in) if isinstance(gt_in, int) else None
    out_err = (gate_cnt.get("out", 0) - gt_out) if isinstance(gt_out, int) else None

    report = {
        "mode": "MOCK (CPU)" if args.mock else "REAL GPU PIPELINE",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "videos": {"gate": gate_vid.name, "gate_fallback": gate_fb, "hall": hall_vid.name, "hall_fallback": hall_fb},
        "gate_counts": gate_cnt,
        "ground_truth": {"gate_in": gt_in, "gate_out": gt_out, "in_error": in_err, "out_error": out_err},
        "hall_summary": demo_out["hall"],
        "hall_baseline": demo_out.get("hall_baseline", 0),
        "stage_timings_ms": stage_timings,
        **live_metrics,
    }

    res_dir = BASE_DIR / "results"
    res_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / "evaluation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    md = [
        "# CrowdWatch v1.0 — Evaluation Report",
        "",
        f"> **Run Mode:** `{report['mode']}` · Generated `{report['generated_at']}`",
        "",
        "## 1. Gate Counting vs Ground Truth",
        f"- **Source:** `{gate_vid.name}` (fallback={gate_fb})",
        f"- **Detected:** IN=`{gate_cnt.get('in', 0)}`, OUT=`{gate_cnt.get('out', 0)}`, Net=`{gate_cnt.get('net', 0)}`, Inside (with Hall baseline `{report['hall_baseline']}`)=`{gate_cnt.get('inside', 0)}`",
        f"- **Ground Truth (`ground_truth.json`):** IN=`{gt_in if gt_in is not None else 'Not provided'}`, OUT=`{gt_out if gt_out is not None else 'Not provided'}`",
        "",
        "## 2. Hall Monitoring & Fall Detection",
        f"- **Source:** `{hall_vid.name}` (fallback={hall_fb})",
        f"- **Initial Hall Baseline:** `{report['hall_baseline']}` | **Max Headcount:** `{demo_out['hall'].get('max_people')}` | **Risk:** `{demo_out['hall'].get('risk_level')}` | **Events:** `{demo_out['hall'].get('events')}`",
        f"- **Fall Alerts Recorded:** `{len(report.get('fall_alerts', []))}` (`{report.get('fall_alerts', [])}`)",
        "",
        "## 3. Person Search (`\"man in a red hoodie\"`, Hall filter)",
        "```json",
        json.dumps(report.get("search_red_hoodie_top3", []), indent=2),
        "```",
        "",
        "## 4. Per-Stage Latency & Dual-Camera WebSocket Performance",
        f"- **Decode:** `{stage_timings['decode_ms']} ms` | **Detect:** `{stage_timings['detect_ms']} ms` | **Track + Density:** `{stage_timings['track_density_ms']} ms` | **Pose:** `{stage_timings['pose_ms']} ms` | **CLIP:** `{stage_timings['clip_ms']} ms`",
        f"- **Single-stream throughput:** `{stage_timings['end_to_end_fps']} FPS`",
        f"- **Dual-camera WS (Gate + Hall simultaneously):** `{report.get('ws_dual_camera')}`",
        "",
        "## 5. Honest Failure Cases & Notes",
        "- In `--mock` mode, detections use deterministic synthetic pedestrians; run `python evaluate.py` on Colab T4 GPU to populate real YOLOv8 + MediaPipe + OpenCLIP metrics.",
        "- Heavy overhead occlusion near the virtual gate line or tight crowds beneath 64 px crop height can cause missed crossings or pose fallback false positives.",
    ]
    (res_dir / "evaluation.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"Wrote {res_dir / 'evaluation.md'} and {res_dir / 'evaluation.json'}")


if __name__ == "__main__":
    main()
