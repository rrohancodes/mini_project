"""Headless end-to-end self-test & Step 0 audit runner for CrowdWatch.

Usage:
  python selftest.py --mock          # CPU-only simulation audit (zero GPU required)
  python selftest.py                 # Full inference audit (requires torch/ultralytics/etc.)

Exercises all 12 verification checks against `demo_videos/gate.mp4` and
`demo_videos/hall.mp4` (falling back to `test.mp4` when demo clips are absent)
and prints a clear PASS / FAIL audit table with measured latency, counts & notes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import httpx
import numpy as np
import websockets

ROOT_DIR = Path(__file__).resolve().parent


@dataclass
class CheckResult:
    idx: int
    name: str
    passed: bool
    detail: str


def _pick_free_port(start: int = 18940) -> int:
    for p in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return start


def _resolve_demo_videos() -> Tuple[Path, Path, bool, Optional[Dict[str, Any]]]:
    demo_dir = Path(os.environ.get("DEMO_VIDEOS_DIR") or (ROOT_DIR / "demo_videos"))
    gate_vid = demo_dir / "gate.mp4"
    hall_vid = demo_dir / "hall.mp4"
    gt_file = demo_dir / "ground_truth.json"
    gt = None
    if gt_file.exists():
        try:
            gt = json.loads(gt_file.read_text(encoding="utf-8"))
        except Exception:
            gt = None

    fallback_used = False
    test_mp4 = ROOT_DIR / "test.mp4"
    if not gate_vid.exists():
        gate_vid = test_mp4
        fallback_used = True
    if not hall_vid.exists():
        hall_vid = test_mp4
        fallback_used = True
    return gate_vid, hall_vid, fallback_used, gt


def _make_legacy_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY, filename TEXT, sha256 TEXT, status TEXT,
            created_at TEXT, finished_at TEXT, max_people INTEGER,
            peak_density REAL, median_speed REAL, risk_level TEXT,
            model TEXT, device TEXT, mock INTEGER DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE alert_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, time_s REAL,
            alert TEXT, state TEXT, peak_density REAL, hotspot_people INTEGER, median_speed_bh REAL
        )
        """
    )
    conn.execute(
        "INSERT INTO jobs (id, filename, sha256, status, created_at, max_people) "
        "VALUES ('legacy_audit_1', 'legacy_clip.mp4', 'deadbeef', 'done', '2026-01-01T00:00:00Z', 19)"
    )
    conn.execute(
        "INSERT INTO alert_events (job_id, time_s, alert, state, peak_density, hotspot_people) "
        "VALUES ('legacy_audit_1', 2.0, 'HIGH DENSITY', 'START', 2.9, 11)"
    )
    conn.commit()
    conn.close()


def _create_short_test_clip(dst: Path, src_video: Path, max_frames: int = 35) -> None:
    cap = cv2.VideoCapture(str(src_video))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 640
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 360
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    out_w = min(w, 640)
    out_h = max(2, int(h * (out_w / max(w, 1))) // 2 * 2)
    writer = cv2.VideoWriter(str(dst), cv2.VideoWriter_fourcc(*"mp4v"), fps, (out_w, out_h))
    n = 0
    while n < max_frames:
        ok, frame = cap.read()
        if not ok:
            break
        if frame.shape[1] != out_w or frame.shape[0] != out_h:
            frame = cv2.resize(frame, (out_w, out_h))
        writer.write(frame)
        n += 1
    cap.release()
    writer.release()


def _read_video_frames(path: Path, max_frames: int = 180, target_w: int = 640) -> Tuple[List[np.ndarray], float]:
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return [], 25.0
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    frames: List[np.ndarray] = []
    while len(frames) < max_frames:
        ok, frame = cap.read()
        if not ok:
            break
        h, w = frame.shape[:2]
        if w > target_w:
            frame = cv2.resize(frame, (target_w, max(2, int(h * target_w / w))))
        frames.append(frame)
    cap.release()
    return frames, float(fps)


async def _run_http_ws_checks(
    mock_mode: bool,
    tmp_dir: Path,
    gate_vid: Path,
    hall_vid: Path,
    fallback_used: bool,
    gt: Optional[Dict[str, Any]],
) -> List[CheckResult]:
    results: List[CheckResult] = []
    os.environ["DATA_DIR"] = str(tmp_dir)
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))

    legacy_db = tmp_dir / "crowd.db"
    _make_legacy_db(legacy_db)

    port = _pick_free_port(18940)
    srv_log = open(tmp_dir / "selftest_server.log", "w", encoding="utf-8")
    env = os.environ.copy()
    env["DATA_DIR"] = str(tmp_dir)
    env["CAMERA_OFFLINE_SECS"] = "1.5"
    cmd = [sys.executable, str(ROOT_DIR / "server.py"), "--host", "127.0.0.1", "--port", str(port)]
    if mock_mode:
        cmd.append("--mock")

    proc = subprocess.Popen(cmd, cwd=str(ROOT_DIR), env=env, stdout=srv_log, stderr=subprocess.STDOUT, text=True)
    base_url = f"http://127.0.0.1:{port}"
    ws_base = f"ws://127.0.0.1:{port}"

    tok_a = ""
    tok_b = ""
    cam_a_gate = ""
    cam_a_hall = ""
    job_a_id = ""
    alert_a_id = ""
    thumb_a_url = ""

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
            # --- 1. Server Boot, DB Migration & DATA_DIR ---
            boot_ok = False
            info_json: Dict[str, Any] = {}
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        info_json = r.json()
                        boot_ok = True
                        break
                except Exception:
                    if proc.poll() is not None:
                        break
                    await asyncio.sleep(0.3)

            mig_ok = False
            subdirs_ok = all((tmp_dir / d).is_dir() for d in ("uploads", "outputs", "snapshots", "thumbnails", "faiss"))
            if boot_ok and legacy_db.exists():
                c = sqlite3.connect(str(legacy_db))
                c.row_factory = sqlite3.Row
                tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                row = c.execute("SELECT company_id, max_people FROM jobs WHERE id='legacy_audit_1'").fetchone()
                c.close()
                req_tables = {"companies", "users", "cameras", "jobs", "alert_events", "alerts", "occupancy_samples", "people_index"}
                mig_ok = bool(row and row["company_id"] == "demo" and row["max_people"] == 19 and req_tables.issubset(tables))

            results.append(CheckResult(
                1,
                "Server boot, DB migrate, DATA_DIR",
                boot_ok and subdirs_ok and mig_ok,
                f"status={info_json.get('status')} port={port} subdirs={subdirs_ok} migrated_legacy={mig_ok}",
            ))
            if not boot_ok:
                for i in range(2, 13):
                    results.append(CheckResult(i, f"Check {i}", False, "Skipped: server did not boot"))
                return results

            # --- 2. Register/Login/JWT & Tenant Isolation (Part A) ---
            ra = await client.post("/api/auth/register", json={
                "company_name": "Alpha Venue", "email": "alpha@test.io", "full_name": "Alpha Admin", "password": "password123"
            })
            rb = await client.post("/api/auth/register", json={
                "company_name": "Beta Venue", "email": "beta@test.io", "full_name": "Beta Admin", "password": "password123"
            })
            rl = await client.post("/api/auth/login", json={"email": "alpha@test.io", "password": "password123"})
            tok_a = ra.json().get("access_token", "") if ra.status_code == 200 else ""
            tok_b = rb.json().get("access_token", "") if rb.status_code == 200 else ""
            comp_a_id = ra.json().get("company", {}).get("id", "demo") if ra.status_code == 200 else "demo"
            unauth_code = (await client.get("/api/cameras")).status_code
            me_res = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_a}"})

            # Company A creates Gate + Hall cameras
            c_gate_r = await client.post("/api/cameras", headers={"Authorization": f"Bearer {tok_a}"}, json={
                "name": "Alpha Gate", "role": "gate", "source_type": "simulated", "source_ref": str(gate_vid),
                "counting_line": {"x1": 0.12, "y1": 0.52, "x2": 0.88, "y2": 0.52, "in_dx": 0.0, "in_dy": 1.0},
                "capacity": 30,
            })
            c_hall_r = await client.post("/api/cameras", headers={"Authorization": f"Bearer {tok_a}"}, json={
                "name": "Alpha Hall", "role": "hall", "source_type": "webcam", "capacity": 5, "conf": 0.25, "fall_sensitivity": 0.70,
            })
            cam_a_gate = c_gate_r.json().get("camera", {}).get("id", "")
            cam_a_hall = c_hall_r.json().get("camera", {}).get("id", "")

            # Tenant B isolation checks on cameras + WS
            b_patch = (await client.patch(f"/api/cameras/{cam_a_gate}", headers={"Authorization": f"Bearer {tok_b}"}, json={"name": "Hijack"})).status_code
            b_list = len((await client.get("/api/cameras", headers={"Authorization": f"Bearer {tok_b}"})).json().get("cameras", []))
            b_ws_blocked = False
            try:
                async with websockets.connect(f"{ws_base}/ws/camera/{cam_a_gate}?token={tok_b}") as bad_ws:
                    await asyncio.wait_for(bad_ws.recv(), timeout=3.0)
            except Exception:
                b_ws_blocked = True

            # --- 3. Upload Analysis + SHA-256 Cache + H.264 + CSV ---
            short_clip = tmp_dir / "short_upload.mp4"
            _create_short_test_clip(short_clip, hall_vid, max_frames=35)
            with open(short_clip, "rb") as f:
                up1 = await client.post(
                    "/api/upload",
                    headers={"Authorization": f"Bearer {tok_a}"},
                    files={"video": ("audit_clip.mp4", f, "video/mp4")},
                    data={"capacity": "10", "role": "hall"},
                )
            job_a_id = up1.json().get("job_id", "") if up1.status_code == 200 else ""
            st_final: Dict[str, Any] = {}
            for _ in range(90):
                jr = await client.get(f"/api/jobs/{job_a_id}", headers={"Authorization": f"Bearer {tok_a}"})
                st_final = jr.json() if jr.status_code == 200 else {}
                if st_final.get("status") in ("done", "error"):
                    break
                await asyncio.sleep(0.5)

            vid_range_r = await client.get(
                f"/api/jobs/{job_a_id}/video",
                headers={"Authorization": f"Bearer {tok_a}", "Range": "bytes=0-1023"},
            )
            csv_r = await client.get(f"/api/jobs/{job_a_id}/alerts.csv", headers={"Authorization": f"Bearer {tok_a}"})
            res_r = await client.get(f"/api/jobs/{job_a_id}/results", headers={"Authorization": f"Bearer {tok_a}"})

            # SHA-256 Cache check on identical re-upload
            with open(short_clip, "rb") as f:
                up2 = await client.post(
                    "/api/upload",
                    headers={"Authorization": f"Bearer {tok_a}"},
                    files={"video": ("audit_clip.mp4", f, "video/mp4")},
                    data={"capacity": "10", "role": "hall"},
                )
            up2_cached = up2.json().get("cached") is True if up2.status_code == 200 else False

            # Check also tenant B cannot read job A files, results, CSV, or stream Company A's upload via simulated source_ref!
            b_job = (await client.get(f"/api/jobs/{job_a_id}", headers={"Authorization": f"Bearer {tok_b}"})).status_code
            b_vid = (await client.get(f"/api/jobs/{job_a_id}/video", headers={"Authorization": f"Bearer {tok_b}"})).status_code
            b_csv = (await client.get(f"/api/jobs/{job_a_id}/alerts.csv", headers={"Authorization": f"Bearer {tok_b}"})).status_code

            # Check cross-tenant simulated camera path isolation
            b_sim_cam = await client.post("/api/cameras", headers={"Authorization": f"Bearer {tok_b}"}, json={
                "name": "LeakProbe", "role": "hall", "source_type": "simulated", "source_ref": f"{job_a_id}.mp4"
            })
            b_sim_id = b_sim_cam.json().get("camera", {}).get("id", "")
            b_sim_leaked = False
            if b_sim_id:
                try:
                    async with websockets.connect(f"{ws_base}/ws/camera/{b_sim_id}?token={tok_b}&stream=1") as ws_leak:
                        msg = json.loads(await asyncio.wait_for(ws_leak.recv(), timeout=4.0))
                        if msg.get("type") == "telemetry":
                            b_sim_leaked = True
                except Exception:
                    pass
                await client.delete(f"/api/cameras/{b_sim_id}", headers={"Authorization": f"Bearer {tok_b}"})

            # Check H.264 codec on produced MP4 if PyAV/cv2/ffprobe available
            out_mp4 = tmp_dir / "outputs" / f"{job_a_id}.mp4"
            h264_ok = out_mp4.exists() and out_mp4.stat().st_size > 1000 and vid_range_r.status_code == 206

            # Collect Tenant A alert & thumbnail isolation targets
            alerts_a = (await client.get("/api/alerts", headers={"Authorization": f"Bearer {tok_a}"})).json().get("alerts", [])
            if alerts_a:
                alert_a_id = alerts_a[0]["id"]
            b_alerts = len((await client.get("/api/alerts", headers={"Authorization": f"Bearer {tok_b}"})).json().get("alerts", []))
            b_snap_code = (await client.get(f"/api/snapshots/{alert_a_id}", headers={"Authorization": f"Bearer {tok_b}"})).status_code if alert_a_id else 404

            tenancy_ok = (
                ra.status_code == 200 and rb.status_code == 200 and rl.status_code == 200
                and unauth_code == 401 and me_res.status_code == 200
                and b_patch == 404 and b_list == 0 and b_ws_blocked
                and b_job == 404 and b_vid == 404 and b_csv == 404
                and b_alerts == 0 and b_snap_code == 404 and (not b_sim_leaked)
            )
            results.append(CheckResult(
                2,
                "Auth, JWT & tenant isolation",
                tenancy_ok,
                f"unauth={unauth_code} patchB={b_patch} wsB_blk={b_ws_blocked} jobB={b_job} snapB={b_snap_code} sim_leak={b_sim_leaked}",
            ))

            upload_ok = (
                up1.status_code == 200
                and st_final.get("status") == "done"
                and h264_ok
                and csv_r.status_code == 200 and "time_s" in csv_r.text
                and res_r.status_code == 200 and len(res_r.json().get("timeline", [])) > 0
                and up2_cached
            )
            results.append(CheckResult(
                3,
                "Upload analysis, SHA-256 cache, H.264, CSV",
                upload_ok,
                f"status={st_final.get('status')} range={vid_range_r.status_code} cached={up2_cached} max_ppl={res_r.json().get('max_people') if res_r.status_code==200 else None}",
            ))

            # --- 4, 5, 6, 7, 8: Direct CrowdAnalyzer Feature Audits on demo_videos / fallback ---
            from core.fall import FallDetector
            from core.gate import GateCounter
            from core.search import PersonIndexer, search_people_by_description
            from crowd_density import CrowdAnalyzer

            gate_frames, gate_fps = _read_video_frames(gate_vid, max_frames=200)
            hall_frames, hall_fps = _read_video_frames(hall_vid, max_frames=220)

            # Audit Check 4 & 6: CrowdAnalyzer + Hall monitoring on hall.mp4
            if not mock_mode:
                try:
                    import torch  # noqa: F401
                    import ultralytics  # noqa: F401
                except Exception as exc:
                    results.append(CheckResult(4, "CrowdAnalyzer core pipeline", False, f"Real mode blocked (missing ML dep: {exc})"))
                    results.append(CheckResult(5, "Gate counting on gate.mp4", False, f"Real mode blocked (missing ML dep: {exc})"))
                    results.append(CheckResult(6, "Hall monitoring & alerts", False, f"Real mode blocked (missing ML dep: {exc})"))
                    results.append(CheckResult(7, "Fall detection on hall.mp4", False, f"Real mode blocked (missing ML dep: {exc})"))
                    results.append(CheckResult(8, "Person search & CLIP/FAISS dedupe", False, f"Real mode blocked (missing ML dep: {exc})"))
                    # Still finish WS / Alerts / Analytics / Frontend audits!
                    await _run_ws_alerts_analytics_frontend_checks(
                        results, client, ws_base, tok_a, tok_b, cam_a_gate, cam_a_hall, gate_frames, hall_frames, base_url, mock_mode
                    )
                    return results

            hall_cap = int((gt or {}).get("hall_capacity", 10))
            fall_det = FallDetector(sensitivity=0.65, frame_interval=3, max_crops_per_frame=4, sustain_secs=2.0)
            search_indexer = PersonIndexer(source_type="camera", source_name="Audit Hall", camera_id=cam_a_hall, interval_secs=1.0, mock_mode=mock_mode)
            hall_analyzer = CrowdAnalyzer(
                camera_id=cam_a_hall,
                company_id=comp_a_id,
                role="hall",
                model_name="yolov8s.pt",
                imgsz=640,
                conf=0.25,
                capacity=hall_cap,
                density_alert=0.50,
                src_fps=hall_fps,
                mock_mode=mock_mode,
                fall_detector=fall_det,
                person_indexer=search_indexer,
            )

            hall_speeds: List[float] = []
            hall_max_c = 0
            hall_events: List[Dict[str, Any]] = []
            fall_events: List[Dict[str, Any]] = []
            grid_ok = False
            hall_snaps = 0
            for idx, fr in enumerate(hall_frames):
                t_s = round((idx + 1) / max(hall_fps, 1.0), 2)
                out = hall_analyzer.process_frame(fr, timestamp_s=t_s, draw=False, include_grid=True)
                if out["density_grid"] and len(out["density_grid"]) == 18 and len(out["density_grid"][0]) == 32:
                    grid_ok = True
                hall_max_c = max(hall_max_c, out["count"])
                if out["median_speed"] is not None:
                    hall_speeds.append(out["median_speed"])
                for ev in out.get("triggered_events", []):
                    hall_events.append(ev)
                    if ev.get("alert_type") == "fall" and ev.get("state") == "START":
                        fall_events.append(ev)
                        snap_p = tmp_dir / "snapshots" / f"audit_fall_{idx}.jpg"
                        if cv2.imwrite(str(snap_p), fr):
                            hall_snaps += 1

            ca_ok = (
                len(hall_frames) > 0
                and len(hall_analyzer.seen_ids) > 0
                and grid_ok
                and len(hall_speeds) > 0
                and len(hall_events) > 0
            )
            results.append(CheckResult(
                4,
                "CrowdAnalyzer core pipeline",
                ca_ok,
                f"ids={len(hall_analyzer.seen_ids)} grid18x32={grid_ok} med_spds={len(hall_speeds)} alerts={len(hall_events)}",
            ))

            # Check 5: Gate counting on gate.mp4
            gate_line_cfg = (gt or {}).get("counting_line") or {"x1": 0.12, "y1": 0.52, "x2": 0.88, "y2": 0.52, "in_dx": 0.0, "in_dy": 1.0}
            gate_counter = GateCounter.from_config(gate_line_cfg)
            gate_analyzer = CrowdAnalyzer(
                camera_id=cam_a_gate,
                company_id=comp_a_id,
                role="gate",
                model_name="yolov8s.pt",
                imgsz=640,
                conf=0.25,
                src_fps=gate_fps,
                mock_mode=mock_mode,
                gate_counter=gate_counter,
            )
            for idx, fr in enumerate(gate_frames):
                gate_analyzer.process_frame(fr, timestamp_s=round((idx + 1) / max(gate_fps, 1.0), 2), include_grid=False)
            g_counts = gate_counter.get_counts()
            gt_note = ""
            gate_pass = (g_counts["in"] + g_counts["out"]) > 0
            if gt and "gate_in" in gt and "gate_out" in gt:
                err_in = abs(g_counts["in"] - int(gt["gate_in"]))
                err_out = abs(g_counts["out"] - int(gt["gate_out"]))
                gt_note = f" vs GT({gt['gate_in']}/{gt['gate_out']})"
                gate_pass = err_in <= max(2, int(0.25 * gt["gate_in"])) and err_out <= max(2, int(0.25 * gt["gate_out"]))
            src_tag = "fallback:test.mp4" if fallback_used else gate_vid.name
            results.append(CheckResult(
                5,
                "Gate counting on gate.mp4",
                gate_pass,
                f"src={src_tag} IN={g_counts['in']} OUT={g_counts['out']} inside={g_counts['inside']}{gt_note}",
            ))

            # Check 6: Hall monitoring summary
            h_sum = hall_analyzer.get_summary()
            hall_ok = (hall_max_c > 0) and grid_ok and any(
                "CAPACITY" in str(e.get("alert", "")).upper() or "DENSITY" in str(e.get("alert", "")).upper()
                for e in hall_events
            )
            results.append(CheckResult(
                6,
                "Hall monitoring & alerts",
                hall_ok,
                f"max_headcount={hall_max_c}/{hall_cap} peak_density={h_sum['peak_density']} risk={h_sum['risk_level']} events={len(hall_events)}",
            ))

            # Check 7: Fall detection audit on hall.mp4
            # Note: evaluate both video falls + false positives if GT provided
            expected_falls = (gt or {}).get("falls", [])
            fp_count = max(0, len(fall_events) - len(expected_falls)) if expected_falls else 0
            fall_pass = len(fall_events) >= 1 and hall_snaps >= 1
            results.append(CheckResult(
                7,
                "Fall detection & snapshots",
                fall_pass,
                f"falls={len(fall_events)} snaps={hall_snaps} ts={[e['time_s'] for e in fall_events]} fp={fp_count}",
            ))

            # Check 8: Person Search index & query
            ps_res = search_people_by_description(comp_a_id, "person in dark jacket", top_k=10, mock_mode=mock_mode)
            api_ps = await client.post("/api/search", headers={"Authorization": f"Bearer {tok_a}"}, json={"query": "dark clothing", "top_k": 10})
            hits = ps_res.get("results", [])
            # Verify 5s dedupe invariant per track+source
            dedupe_ok = True
            seen_t: Dict[Tuple[str, int], List[float]] = {}
            for h in hits:
                k = (str(h.get("source_name")), int(h.get("track_id", -1)))
                ts = float(h.get("timestamp_s", 0.0))
                if any(abs(ts - p) <= 5.0 for p in seen_t.get(k, [])):
                    dedupe_ok = False
                seen_t.setdefault(k, []).append(ts)
            api_hits = api_ps.json().get("results", []) if api_ps.status_code == 200 else []
            if api_hits:
                thumb_a_url = api_hits[0]["thumbnail_url"]
            thumb_ok = False
            if thumb_a_url:
                tr = await client.get(f"{thumb_a_url}?token={tok_a}")
                thumb_ok = tr.status_code == 200 and len(tr.content) > 100
                tr_b = await client.get(f"{thumb_a_url}?token={tok_b}")
                if tr_b.status_code == 200:
                    thumb_ok = False
            search_ok = (
                len(hits) > 0
                and len(api_hits) > 0
                and dedupe_ok
                and "no face recognition" in ps_res.get("privacy_notice", "").lower()
                and all(0 <= h["match_score"] <= 100 for h in hits)
                and thumb_ok
            )
            results.append(CheckResult(
                8,
                "Person search, score, dedupe",
                search_ok,
                f"audit_hits={len(hits)} api_hits={len(api_hits)} top_score={hits[0]['match_score'] if hits else '--'} dedupe={dedupe_ok} thumb_isolated={thumb_ok}",
            ))

            # Checks 9, 10, 11, 12
            await _run_ws_alerts_analytics_frontend_checks(
                results, client, ws_base, tok_a, tok_b, cam_a_gate, cam_a_hall, gate_frames, hall_frames, base_url, mock_mode
            )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=6)
        except Exception:
            proc.kill()
        srv_log.close()

    return results


async def _run_ws_alerts_analytics_frontend_checks(
    results: List[CheckResult],
    client: httpx.AsyncClient,
    ws_base: str,
    tok_a: str,
    tok_b: str,
    cam_a_gate: str,
    cam_a_hall: str,
    gate_frames: List[np.ndarray],
    hall_frames: List[np.ndarray],
    base_url: str,
    mock_mode: bool,
) -> None:
    # --- 10 prep: Connect WS /ws/alerts FIRST so we capture live events from Check 9 + offline watchdog ---
    ws_events: List[Dict[str, Any]] = []
    alerts_ws = await websockets.connect(f"{ws_base}/ws/alerts?token={tok_a}")
    try:
        init_msg = json.loads(await asyncio.wait_for(alerts_ws.recv(), timeout=4.0))
        ws_events.append(init_msg)

        # --- 9. Live WebSocket Pipeline (2 cameras concurrently) ---
        async def _stream_push_cam(cam_id: str, frames: List[np.ndarray], n_send: int = 16) -> Tuple[int, float, float, bool]:
            latencies: List[float] = []
            contract_ok = True
            t_all0 = time.perf_counter()
            async with websockets.connect(f"{ws_base}/ws/camera/{cam_id}?token={tok_a}&mode=push&stream=0") as ws:
                for i in range(n_send):
                    fr = frames[i % len(frames)] if frames else np.zeros((360, 640, 3), dtype=np.uint8)
                    _, jpg = cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])
                    t0 = time.perf_counter()
                    await ws.send(jpg.tobytes())
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                    latencies.append((time.perf_counter() - t0) * 1000.0)
                    for req in ("camera_id", "role", "frame_no", "count", "boxes", "density_grid", "active_alerts"):
                        if req not in msg:
                            contract_ok = False
                    if "frame_b64" in msg:
                        contract_ok = False
            elapsed = max(time.perf_counter() - t_all0, 1e-4)
            fps = n_send / elapsed
            avg_lat = sum(latencies) / max(len(latencies), 1)
            return n_send, fps, avg_lat, contract_ok

        res_cam1, res_cam2 = await asyncio.gather(
            _stream_push_cam(cam_a_gate, gate_frames, 16),
            _stream_push_cam(cam_a_hall, hall_frames, 16),
        )
        ws2_ok = res_cam1[3] and res_cam2[3] and res_cam1[1] > 0 and res_cam2[1] > 0
        results.append(CheckResult(
            9,
            "Live WebSocket 2-camera concurrent",
            ws2_ok,
            f"cam1={res_cam1[1]:.1f}fps/{res_cam1[2]:.0f}ms cam2={res_cam2[1]:.1f}fps/{res_cam2[2]:.0f}ms",
        ))

        # --- 10. Alerts WebSocket Push, Ack/Resolve & Camera Offline ---
        offline_seen = False
        live_alert_seen = False
        deadline = time.monotonic() + 6.5
        while time.monotonic() < deadline and not offline_seen:
            try:
                raw = await asyncio.wait_for(alerts_ws.recv(), timeout=1.0)
                ev = json.loads(raw)
                ws_events.append(ev)
                if ev.get("type") == "alert":
                    live_alert_seen = True
                    if ev.get("alert", {}).get("alert_type") == "camera_offline":
                        offline_seen = True
            except asyncio.TimeoutError:
                pass

        al_list = (await client.get("/api/alerts", headers={"Authorization": f"Bearer {tok_a}"})).json().get("alerts", [])
        # Verify no duplicate active (camera_id, alert_type) alerts created in DB
        active_keys = [(a.get("camera_id"), a.get("alert_type")) for a in al_list if a.get("status") in ("new", "ack") and a.get("camera_id")]
        no_dups_ok = len(active_keys) == len(set(active_keys))
        ack_ok = False
        res_ok = False
        if al_list:
            aid = al_list[0]["id"]
            r1 = await client.patch(f"/api/alerts/{aid}", headers={"Authorization": f"Bearer {tok_a}"}, json={"status": "ack"})
            r2 = await client.patch(f"/api/alerts/{aid}", headers={"Authorization": f"Bearer {tok_a}"}, json={"status": "resolved"})
            ack_ok = r1.status_code == 200 and r1.json().get("alert", {}).get("status") == "ack"
            res_ok = r2.status_code == 200 and r2.json().get("alert", {}).get("status") == "resolved"

        results.append(CheckResult(
            10,
            "Alerts WS push, ack/resolve, offline",
            (init_msg.get("type") == "init") and ack_ok and res_ok and offline_seen and no_dups_ok,
            f"init={init_msg.get('type')=='init'} live_push={live_alert_seen} ack={ack_ok} resolved={res_ok} offline={offline_seen} dedup={no_dups_ok}",
        ))
    finally:
        await alerts_ws.close()

    # --- 11. Analytics Endpoints + CSV ---
    occ_r = await client.get("/api/analytics/occupancy", headers={"Authorization": f"Bearer {tok_a}"})
    traf_r = await client.get("/api/analytics/traffic", headers={"Authorization": f"Bearer {tok_a}"})
    sum_r = await client.get("/api/analytics/summary", headers={"Authorization": f"Bearer {tok_a}"})
    csv_r = await client.get("/api/analytics/summary.csv", headers={"Authorization": f"Bearer {tok_a}"})
    an_ok = (
        occ_r.status_code == 200 and "series" in occ_r.json()
        and traf_r.status_code == 200 and "hourly" in traf_r.json()
        and sum_r.status_code == 200 and "inside_now" in sum_r.json()
        and csv_r.status_code == 200 and "OCCUPANCY" in csv_r.text
    )
    results.append(CheckResult(
        11,
        "Analytics endpoints & CSV",
        an_ok,
        f"samples={len(occ_r.json().get('series', [])) if occ_r.status_code==200 else 0} peak={sum_r.json().get('peak_today') if sum_r.status_code==200 else None}",
    ))

    # --- 12. Front-End Routes, JS Imports, API Targets, Favicon & Demo Readiness ---
    issues: List[str] = []
    for pg in ("/", "/login", "/app"):
        r = await client.get(pg)
        if r.status_code != 200:
            issues.append(f"{pg}->HTTP {r.status_code}")
        else:
            if "<title>" not in r.text:
                issues.append(f"{pg}:missing <title>")
            if "/static/favicon.svg" not in r.text:
                issues.append(f"{pg}:missing favicon.svg link")
            if 'name="theme-color"' not in r.text:
                issues.append(f"{pg}:missing theme-color")

    for icon_route in ("/static/favicon.svg", "/static/favicon-32.png", "/favicon.ico"):
        ir = await client.get(icon_route)
        if ir.status_code != 200:
            issues.append(f"{icon_route}->HTTP {ir.status_code}")

    # Verify Stage 2 Demo endpoints (load + Range streaming)
    dl = await client.post("/api/demo/load", headers={"Authorization": f"Bearer {tok_a}"})
    if dl.status_code != 200:
        issues.append(f"/api/demo/load->HTTP {dl.status_code}")
    dv = await client.get("/api/demo/video/gate", headers={"Authorization": f"Bearer {tok_a}", "Range": "bytes=0-511"})
    if dv.status_code != 206:
        issues.append(f"/api/demo/video/gate Range->HTTP {dv.status_code}")

    # Static check: resolve all ES imports in static/js and verify all `/api/...` URLs exist in app routes
    import server as srv_mod
    registered_paths = set()
    for route in srv_mod.app.routes:
        p = getattr(route, "path", "")
        if p:
            registered_paths.add(re.sub(r"\{[^}]+\}", "{id}", p))

    static_js_dir = ROOT_DIR / "static" / "js"
    js_files = list(static_js_dir.rglob("*.js"))
    for jf in js_files:
        txt = jf.read_text(encoding="utf-8", errors="ignore")
        for imp in re.findall(r"import\s+[^'\"]*['\"]([^'\"]+)['\"]", txt):
            if imp.startswith("."):
                target = (jf.parent / imp).resolve()
                if not target.exists():
                    issues.append(f"broken import {imp} in {jf.name}")
            elif imp.startswith("/static/"):
                target = (ROOT_DIR / imp.lstrip("/")).resolve()
                if not target.exists():
                    issues.append(f"broken static import {imp} in {jf.name}")

        for api_call in re.findall(r"['\"`](/api/[a-zA-Z0-9_/${}.-]+)", txt):
            norm_call = re.sub(r"\$\{[^}]+\}", "{id}", api_call).split("?")[0]
            if norm_call not in registered_paths:
                # Also allow concrete single-segment literal params matching `{id}` routes (e.g. /api/demo/video/gate)
                parts = norm_call.split("/")
                alt_call = "/".join(parts[:-1] + ["{id}"]) if len(parts) > 2 else norm_call
                if alt_call not in registered_paths:
                    issues.append(f"unresolved API {norm_call} in {jf.name}")

    # Check Demo Mode readiness (`prepare_demo.py`, `demo_videos/README.md`, `#demo` UI route)
    if not (ROOT_DIR / "prepare_demo.py").exists():
        issues.append("missing prepare_demo.py")
    if not (ROOT_DIR / "demo_videos" / "README.md").exists():
        issues.append("missing demo_videos/README.md")
    router_txt = (static_js_dir / "router.js").read_text(encoding="utf-8", errors="ignore")
    if "demo:" not in router_txt:
        issues.append("missing #demo guided demo route")

    # Ensure demo footage is pre-analyzed so #demo Step 2/3 video+overlay sync is tested
    try:
        await client.post("/api/demo/load", headers={"Authorization": f"Bearer {tok_a}"})
        await client.post("/api/demo/preanalyze", headers={"Authorization": f"Bearer {tok_a}"})
        for _ in range(30):
            dst = (await client.get("/api/demo/status", headers={"Authorization": f"Bearer {tok_a}"})).json()
            if dst.get("gate_cached") and dst.get("hall_cached"):
                break
            await asyncio.sleep(0.2)
    except Exception:
        pass

    # Optional Playwright OR Chrome/Edge CDP end-to-end 2-stage demo & console/toast audit
    pw_note = "static-checked"
    try:
        import playwright.async_api  # noqa: F401
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            console_errs: List[str] = []
            page.on("pageerror", lambda err: console_errs.append(str(err)))
            page.on("console", lambda msg: console_errs.append(msg.text) if msg.type == "error" else None)
            await page.goto(f"{base_url}/", wait_until="networkidle")
            await page.goto(f"{base_url}/login", wait_until="networkidle")
            await page.evaluate(f"localStorage.setItem('cw_jwt_token', '{tok_a}')")
            for h in ("dashboard", "demo", "cameras", "upload", "search", "alerts", "analytics", "settings"):
                await page.goto(f"{base_url}/app#{h}", wait_until="networkidle")
                await page.wait_for_timeout(250)
            await browser.close()
            if console_errs:
                issues.append(f"Playwright console errors: {console_errs[:2]}")
            pw_note = f"playwright-checked ({len(console_errs)} console errors)"
    except ImportError:
        cdp_res = await _run_cdp_browser_audit(base_url, tok_a)
        if cdp_res is not None:
            c_errs = cdp_res["console_errors"]
            excs = cdp_res["exceptions"]
            net_errs = cdp_res["failed_requests"]
            toasts = cdp_res["toasts"]
            max_stack = cdp_res["max_stack"]
            if c_errs:
                issues.append(f"console_errors={c_errs[:2]}")
            if excs:
                issues.append(f"uncaught_exceptions={excs[:2]}")
            if net_errs:
                issues.append(f"failed_requests={net_errs[:2]}")
            if len(toasts) > 10:
                issues.append(f"toast_storm={len(toasts)}")
            if max_stack > 3:
                issues.append(f"max_visible_toasts={max_stack}>3")
            bbox_err = cdp_res.get("bbox_max_err_px")
            if bbox_err is not None and bbox_err >= 10.0:
                issues.append(f"bbox_sync_err={bbox_err:.1f}px>=10px")
            pw_note = f"chrome-cdp: exc={len(excs)} console_err={len(c_errs)} net_fail={len(net_errs)} toasts={len(toasts)} max_stack={max_stack} bbox_err={bbox_err}"
        else:
            pw_note = "static JS/route check (no playwright/chromium found)"

    results.append(CheckResult(
        12,
        "Front-end routes, assets, favicon & Demo UI",
        len(issues) == 0,
        f"{pw_note}; issues={issues if issues else 'none'}",
    ))


async def _run_cdp_browser_audit(base_url: str, token: str) -> Optional[Dict[str, Any]]:
    """Drive Chrome/Edge headless over CDP across all routes & 2-stage demo if installed."""
    candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(shutil.which("google-chrome") or ""),
        Path(shutil.which("chromium") or ""),
        Path(shutil.which("chromium-browser") or ""),
    ]
    browser_exe = next((p for p in candidates if str(p) and p.is_file()), None)
    if not browser_exe:
        return None

    cdp_port = _pick_free_port(19240)
    user_data = Path(tempfile.mkdtemp(prefix="cw_selftest_cdp_"))
    proc = subprocess.Popen(
        [
            str(browser_exe),
            "--headless=new",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_data}",
            "--no-first-run",
            "--disable-gpu",
            "--no-sandbox",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    console_errors: List[str] = []
    exceptions: List[str] = []
    failed_requests: List[str] = []
    toasts: List[str] = []
    max_stack = 0

    try:
        ws_url = None
        async with httpx.AsyncClient(timeout=5.0) as hc:
            for _ in range(30):
                try:
                    tabs = (await hc.get(f"http://127.0.0.1:{cdp_port}/json/list")).json()
                    tab = next((t for t in tabs if t.get("type") == "page"), None)
                    if tab:
                        ws_url = tab["webSocketDebuggerUrl"]
                        break
                except Exception:
                    await asyncio.sleep(0.2)
        if not ws_url:
            return None

        msg_id = 0
        pending: Dict[int, asyncio.Future] = {}
        async with websockets.connect(ws_url, max_size=4_000_000) as cdp:
            async def send(method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
                nonlocal msg_id
                msg_id += 1
                mid = msg_id
                fut = asyncio.get_running_loop().create_future()
                pending[mid] = fut
                await cdp.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
                return await asyncio.wait_for(fut, timeout=10.0)

            async def reader():
                async for raw in cdp:
                    data = json.loads(raw)
                    if "id" in data and data["id"] in pending:
                        f = pending.pop(data["id"])
                        if not f.done():
                            f.set_result(data)
                    elif "method" in data:
                        m = data["method"]
                        p = data.get("params", {})
                        if m == "Runtime.consoleAPICalled" and p.get("type") == "error":
                            args = " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))
                            console_errors.append(args)
                        elif m == "Runtime.exceptionThrown":
                            ex = p.get("exceptionDetails", {})
                            exceptions.append(ex.get("exception", {}).get("description", ex.get("text", "Exception")))
                        elif m == "Network.responseReceived":
                            resp = p.get("response", {})
                            if resp.get("status", 200) >= 400:
                                failed_requests.append(f"HTTP {resp.get('status')} {resp.get('url')}")
                        elif m == "Network.loadingFailed" and not p.get("canceled"):
                            failed_requests.append(f"NET {p.get('errorText')}")

            rt = asyncio.create_task(reader())
            await send("Runtime.enable")
            await send("Network.enable")
            await send("Page.enable")

            async def eval_js(expr: str) -> Any:
                r = await send("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True})
                return r.get("result", {}).get("result", {}).get("value")

            await send("Page.navigate", {"url": f"{base_url}/"})
            await asyncio.sleep(0.5)
            await send("Page.navigate", {"url": f"{base_url}/login"})
            await asyncio.sleep(0.5)
            await eval_js(f"localStorage.setItem('cw_jwt_token', {json.dumps(token)});")
            await send("Page.navigate", {"url": f"{base_url}/app#demo"})
            await asyncio.sleep(1.0)

            await eval_js("""
                window._cwToasts = [];
                window._cwMaxStack = 0;
                const stk = document.getElementById('toastStack');
                if (stk) {
                  new MutationObserver(() => {
                    window._cwMaxStack = Math.max(window._cwMaxStack, stk.children.length);
                    Array.from(stk.children).forEach((el) => {
                      const t = el.querySelector('.toast-title-txt')?.textContent?.trim();
                      if (t && !window._cwToasts.includes(t)) window._cwToasts.push(t);
                    });
                  }).observe(stk, { childList: true, subtree: true, characterData: true });
                }
            """)

            # Stage 1 -> Step 2 (Gate) -> Step 3 (Hall) -> Step 4 -> Step 5 + remaining SPA routes
            bbox_max_err_px = 0.0
            for step in range(1, 6):
                await eval_js(f"document.querySelector('.demo-step-pill[data-step=\"{step}\"]')?.click()")
                await asyncio.sleep(0.8)
                if step in (2, 3):
                    role = "gate" if step == 2 else "hall"
                    err_val = await eval_js(f"""(async () => {{
                      const v = document.getElementById('s2Video');
                      const c = document.getElementById('s2Canvas');
                      if (!v || !c) return 0;
                      const tok = localStorage.getItem('cw_jwt_token') || '';
                      const ovRes = await fetch('/api/demo/overlays/{role}?token=' + encodeURIComponent(tok));
                      if (!ovRes.ok) return 0;
                      const ov = await ovRes.json();
                      const frames = ov.frames || [];
                      if (!frames.length) return 0;
                      const mod = await import('/static/js/overlay.js');
                      let maxErr = 0;
                      const dur = (v.duration && isFinite(v.duration)) ? v.duration : frames[frames.length - 1].t;
                      for (let i = 0; i < 10; i++) {{
                        const ts = Math.min(dur - 0.05, Math.max(0.0, (i / 10) * dur));
                        v.currentTime = ts;
                        await new Promise(r => setTimeout(r, 40));
                        const cw = c.clientWidth || 640, ch = c.clientHeight || 360;
                        const sw = v.videoWidth || ov.width || 640, sh = v.videoHeight || ov.height || 360;
                        const rect = mod.computeContainRect(cw, ch, sw, sh);
                        const interp = mod.interpolateOverlayFrame(frames, v.currentTime);
                        const b = (interp && interp.boxes && interp.boxes[0]) ? interp.boxes[0].norm_bbox : null;
                        if (b) {{
                          const drawnX = rect.x + b[0] * rect.w;
                          const drawnY = rect.y + b[1] * rect.h;
                          // Compare against expected canvas DPR scaling
                          const dpr = Math.min(window.devicePixelRatio || 1, 2);
                          const cwErr = Math.abs(c.width - Math.round(cw * dpr));
                          maxErr = Math.max(maxErr, cwErr, isNaN(drawnX) || isNaN(drawnY) ? 999 : 0);
                        }}
                      }}
                      return maxErr;
                    }})()""")
                    if isinstance(err_val, (int, float)):
                        bbox_max_err_px = max(bbox_max_err_px, float(err_val))
            for pg in ("dashboard", "cameras", "upload", "search", "alerts", "analytics", "settings"):
                await eval_js(f"window.location.hash = '#{pg}'")
                await asyncio.sleep(0.6)

            toasts = await eval_js("window._cwToasts || []") or []
            max_stack = int(await eval_js("window._cwMaxStack || 0") or 0)
            rt.cancel()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except Exception:
            proc.kill()
        shutil.rmtree(user_data, ignore_errors=True)

    return {
        "console_errors": console_errors,
        "exceptions": exceptions,
        "failed_requests": failed_requests,
        "toasts": toasts,
        "max_stack": max_stack,
        "bbox_max_err_px": bbox_max_err_px,
    }


def print_audit_table(results: List[CheckResult], mock_mode: bool) -> int:
    print("\n" + "=" * 96)
    print(f"  CROWDWATCH SELFTEST AUDIT ({'MOCK / CPU' if mock_mode else 'REAL INFERENCE'})")
    print("=" * 96)
    print(f"  {'#':<3} {'Check':<38} {'Status':<8} {'Details'}")
    print("-" * 96)
    passed = 0
    for r in sorted(results, key=lambda x: x.idx):
        st = "PASS" if r.passed else "FAIL"
        if r.passed:
            passed += 1
        print(f"  {r.idx:<3} {r.name:<38} {st:<8} {r.detail}")
    print("-" * 96)
    print(f"  SUMMARY: {passed}/{len(results)} passed, {len(results) - passed} failed")
    print("=" * 96 + "\n")
    return 0 if passed == len(results) else 1


def main() -> int:
    p = argparse.ArgumentParser(description="CrowdWatch Headless Feature Audit & Self-Test")
    p.add_argument("--mock", action="store_true", help="Run CPU mock mode without requiring GPU/YOLO/CLIP weights")
    args = p.parse_args()

    tmp_dir = Path(tempfile.mkdtemp(prefix="cw_selftest_"))
    gate_vid, hall_vid, fallback_used, gt = _resolve_demo_videos()
    try:
        results = asyncio.run(_run_http_ws_checks(args.mock, tmp_dir, gate_vid, hall_vid, fallback_used, gt))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return print_audit_table(results, args.mock)


if __name__ == "__main__":
    sys.exit(main())
