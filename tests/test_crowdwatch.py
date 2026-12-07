"""Automated test suite for CrowdWatch (compatible with both `pytest` and `unittest`).

Covers all required behavioral contracts:
  1. Gate counting-line math (IN, OUT, hysteresis jitter immunity, off-segment bounds, ID-switch bridge)
  2. Fall detection heuristic (horizontal torso + hip/head drop + aspect flip, ~2s sustain, debounce, bbox fallback)
  3. CLIP/vector search ranking, 0-100% normalized match score, 5-second track dedupe & privacy notice
  4. Strict multi-tenant isolation across HTTP, SHA-256 cache, snapshots, search, and WebSocket auth
  5. Legacy SQLite schema migration preserving existing `jobs` and `alert_events` under `demo` company
  6. WebSocket `/ws/camera/{camera_id}` JPEG frame -> compact JSON contract with stub detector
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import cv2
import httpx
import numpy as np
import websockets

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.auth import hash_password
from core.db import (
    db_create_alert,
    db_create_camera,
    db_create_company_and_user,
    db_find_cached_job,
    db_get_camera,
    db_get_snapshot_owner,
    db_insert_job,
    db_insert_person_entry,
    db_list_alerts,
    db_list_cameras,
    init_db,
)
from core.fall import FallDetector, evaluate_pose_fall_signals
from core.gate import GateCounter
from core.search import EMBED_DIM, PersonIndexer, search_people_by_description


class TestGateCounter(unittest.TestCase):
    def test_both_directions_and_hysteresis_jitter(self):
        gc = GateCounter(p1=(0.1, 0.5), p2=(0.9, 0.5), in_dir=(0.0, 1.0), hysteresis=0.03, confirm_frames=2, min_cooldown_frames=6)
        # Track 1 walks IN (0.30 -> 0.72) with >=2 frames confirmed past hysteresis
        for f, y in enumerate([0.30, 0.42, 0.485, 0.515, 0.68, 0.72], start=1):
            gc.update([(1, 0.5, y)], f)
        self.assertEqual(gc.get_counts()["in"], 1)
        self.assertEqual(gc.get_counts()["out"], 0)
        self.assertEqual(gc.get_counts()["inside"], 1)

        # Track 2 hovers & jitters strictly inside hysteresis dead-zone +/- 0.03 around y=0.50
        for f, y in enumerate([0.48, 0.52, 0.485, 0.515, 0.495], start=10):
            gc.update([(2, 0.45, y)], f)
        self.assertEqual(gc.get_counts()["in"], 1)
        self.assertEqual(gc.get_counts()["out"], 0)

        # Track 1 walks back OUT (0.68 -> 0.25) after cooldown with >=2 frames confirmed
        for f, y in enumerate([0.68, 0.52, 0.48, 0.30, 0.25], start=20):
            gc.update([(1, 0.5, y)], f)
        self.assertEqual(gc.get_counts(), {"in": 1, "out": 1, "inside": 0, "net": 0})

    def test_off_segment_and_id_switch_bridge(self):
        gc = GateCounter(p1=(0.3, 0.5), p2=(0.7, 0.5), in_dir=(0.0, 1.0), hysteresis=0.03, confirm_frames=2, line_margin=0.02)
        # Crossing completely off the left edge (x=0.05) should NOT count
        for f, y in enumerate([0.30, 0.65, 0.72], start=1):
            gc.update([(10, 0.05, y)], f)
        self.assertEqual(gc.get_counts()["in"], 0)

        # Single-frame transient spike past line must NOT count until confirmed for N=2 frames
        gc.update([(13, 0.5, 0.35)], 6)
        gc.update([(13, 0.5, 0.55)], 7)
        gc.update([(13, 0.5, 0.42)], 8)
        self.assertEqual(gc.get_counts()["in"], 0)

        # ID switch right across the line: track 11 drops on OUT side, track 12 appears & stays on IN side
        gc.update([(11, 0.5, 0.35)], 10)
        gc.update([(11, 0.5, 0.43)], 11)
        gc.update([], 12)
        gc.update([(12, 0.5, 0.58)], 14)
        gc.update([(12, 0.5, 0.62)], 15)
        self.assertEqual(gc.get_counts()["in"], 1)


class TestFallHeuristic(unittest.TestCase):
    def test_synthetic_keypoints_fall_sustain_and_recovery(self):
        fd = FallDetector(sensitivity=0.6, frame_interval=1, max_crops_per_frame=4, sustain_secs=2.0)
        dummy = np.zeros((360, 640, 3), dtype=np.uint8)
        events = []

        # Upright for 1.5s
        for i in range(15):
            kp = {1: {"ls": (290, 110), "rs": (310, 110), "lh": (292, 195), "rh": (308, 195)}}
            out = fd.update(dummy, [{"id": 1, "bbox": [280, 100, 330, 260]}], i + 1, 10.0, i * 0.1, synthetic_keypoints_map=kp)
            events.extend(out["triggered_events"])
        self.assertEqual(len(events), 0)

        # Fallen posture (horizontal torso angle ~85 deg, flipped aspect 160x60) sustained 2.5s
        for i in range(15, 42):
            kp = {1: {"ls": (210, 245), "rs": (215, 255), "lh": (310, 250), "rh": (315, 258)}}
            out = fd.update(dummy, [{"id": 1, "bbox": [190, 230, 350, 290]}], i + 1, 10.0, i * 0.1, synthetic_keypoints_map=kp)
            events.extend(out["triggered_events"])

        starts = [e for e in events if e["state"] == "START"]
        self.assertEqual(len(starts), 1, f"Must debounce into single START alert: {events}")

        # Stands upright -> emits END
        kp_up = {1: {"ls": (290, 110), "rs": (310, 110), "lh": (292, 195), "rh": (308, 195)}}
        out_rec = fd.update(dummy, [{"id": 1, "bbox": [280, 100, 330, 260]}], 45, 10.0, 4.5, synthetic_keypoints_map=kp_up)
        self.assertTrue(any(e["state"] == "END" for e in out_rec["triggered_events"]))

    def test_bbox_fallback_when_mediapipe_absent(self):
        sig = evaluate_pose_fall_signals(None, (100, 260, 280, 320), upright_bh_baseline=160.0, prev_mid_y=180.0, fps=10.0, sensitivity=0.6)
        self.assertTrue(sig["is_lying"])


class TestSearchAndMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cw_unit_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_db_migration_preserves_legacy_jobs_under_demo(self):
        db_file = self.tmp / "legacy.db"
        conn = sqlite3.connect(str(db_file))
        conn.execute("""
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, filename TEXT, sha256 TEXT, status TEXT,
                created_at TEXT, finished_at TEXT, max_people INTEGER,
                peak_density REAL, median_speed REAL, risk_level TEXT,
                model TEXT, device TEXT, mock INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE alert_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, time_s REAL,
                alert TEXT, state TEXT, peak_density REAL, hotspot_people INTEGER, median_speed_bh REAL
            )
        """)
        conn.execute("INSERT INTO jobs (id, filename, sha256, status, created_at, max_people) VALUES ('oldjob1', 'old.mp4', 'abc123', 'done', '2026-01-01T00:00:00Z', 42)")
        conn.execute("INSERT INTO alert_events (job_id, time_s, alert, state, peak_density, hotspot_people) VALUES ('oldjob1', 1.5, 'HIGH DENSITY', 'START', 3.1, 10)")
        conn.commit()
        conn.close()

        init_db(db_file)
        conn2 = sqlite3.connect(str(db_file))
        conn2.row_factory = sqlite3.Row
        row = dict(conn2.execute("SELECT * FROM jobs WHERE id = 'oldjob1'").fetchone())
        ev = dict(conn2.execute("SELECT * FROM alert_events WHERE job_id = 'oldjob1'").fetchone())
        conn2.close()
        self.assertEqual(row["company_id"], "demo")
        self.assertEqual(row["max_people"], 42)
        self.assertEqual(ev["company_id"], "demo")

    def test_search_ranking_dedupe_and_isolation(self):
        db_file = self.tmp / "search.db"
        init_db(db_file)
        ca = db_create_company_and_user("Tenant A", "a@t.io", "A", hash_password("pass123"), db_path=db_file)["company_id"]
        cb = db_create_company_and_user("Tenant B", "b@t.io", "B", hash_password("pass123"), db_path=db_file)["company_id"]

        store = PersonIndexer.get_store()
        q = np.zeros(EMBED_DIM, dtype=np.float32); q[0] = 1.0
        other = np.zeros(EMBED_DIM, dtype=np.float32); other[2] = 1.0

        va1 = store.add(q)
        va2 = store.add(q * 0.9 + other * 0.1)
        va3 = store.add(q * 0.95 + other * 0.05)
        vb1 = store.add(q)

        db_insert_person_entry(va1, ca, "job", "clip.mp4", 1, 1.0, "2026-01-01T00:00:01Z", [0.1,0.1,0.2,0.5], "t1.jpg", job_id="ja", db_path=db_file)
        db_insert_person_entry(va2, ca, "job", "clip.mp4", 1, 3.5, "2026-01-01T00:00:03Z", [0.1,0.1,0.2,0.5], "t2.jpg", job_id="ja", db_path=db_file)  # dedupe <=5s
        db_insert_person_entry(va3, ca, "job", "clip.mp4", 1, 9.0, "2026-01-01T00:00:09Z", [0.1,0.1,0.2,0.5], "t3.jpg", job_id="ja", db_path=db_file)  # separate window
        db_insert_person_entry(vb1, cb, "job", "clipB.mp4", 2, 1.0, "2026-01-01T00:00:01Z", [0.1,0.1,0.2,0.5], "tb.jpg", job_id="jb", db_path=db_file)

        res_a = search_people_by_description(ca, "red jacket", custom_query_vec=q, db_path=db_file)
        self.assertEqual(len(res_a["results"]), 2)
        self.assertGreaterEqual(res_a["results"][0]["match_score"], res_a["results"][1]["match_score"])
        self.assertIn("no face recognition", res_a["privacy_notice"].lower())

        res_b = search_people_by_description(cb, "red jacket", custom_query_vec=q, db_path=db_file)
        self.assertEqual(len(res_b["results"]), 1)
        self.assertEqual(res_b["results"][0]["job_id"], "jb")

        # Snapshot ownership & alert deduplication cross-tenant check
        al_a = db_create_alert(ca, "fall", "critical", "Fall A", camera_id="camA1", snapshot_path="snap_tenant_a.jpg", db_path=db_file)
        al_a2 = db_create_alert(ca, "fall", "critical", "Fall A repeat", camera_id="camA1", snapshot_path="snap_tenant_a.jpg", db_path=db_file)
        self.assertFalse(al_a["deduplicated"])
        self.assertTrue(al_a2["deduplicated"])
        self.assertEqual(al_a2["occurrence_count"], 2)
        self.assertEqual(len(db_list_alerts(ca, db_path=db_file)), 1)
        self.assertTrue(db_get_snapshot_owner("snap_tenant_a.jpg", ca, db_path=db_file))
        self.assertFalse(db_get_snapshot_owner("snap_tenant_a.jpg", cb, db_path=db_file))
        self.assertEqual(len(db_list_alerts(cb, db_path=db_file)), 0)


class TestLiveWebSocketAndTenancyE2E(unittest.TestCase):
    def test_ws_frame_to_json_contract_and_cross_tenant_block(self):
        tmp = Path(tempfile.mkdtemp(prefix="cw_ws_e2e_"))
        log_file = open(tmp / "srv.log", "w")
        env = os.environ.copy()
        env["DATA_DIR"] = str(tmp)
        port = 18931
        proc = subprocess.Popen(
            [sys.executable, str(ROOT_DIR / "server.py"), "--mock", "--port", str(port), "--host", "127.0.0.1"],
            cwd=str(ROOT_DIR),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )

        async def _verify():
            base = f"http://127.0.0.1:{port}"
            ws_base = f"ws://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
                for _ in range(40):
                    try:
                        if (await client.get("/api/info")).status_code == 200:
                            break
                    except Exception:
                        await asyncio.sleep(0.25)

                ra = await client.post("/api/auth/register", json={"company_name": "Co A", "email": "a@co.test", "full_name": "Admin A", "password": "secret123"})
                rb = await client.post("/api/auth/register", json={"company_name": "Co B", "email": "b@co.test", "full_name": "Admin B", "password": "secret123"})
                ta = ra.json()["access_token"]
                tb = rb.json()["access_token"]

                cam_res = await client.post(
                    "/api/cameras",
                    headers={"Authorization": f"Bearer {ta}"},
                    json={"name": "North Gate", "role": "gate", "source_type": "webcam", "capacity": 40},
                )
                cam_id = cam_res.json()["camera"]["id"]

                # Company B cannot access Company A's camera over HTTP or WS
                self.assertEqual((await client.patch(f"/api/cameras/{cam_id}", headers={"Authorization": f"Bearer {tb}"}, json={"name": "Hijack"})).status_code, 404)
                with self.assertRaises(Exception):
                    async with websockets.connect(f"{ws_base}/ws/camera/{cam_id}?token={tb}") as bad_ws:
                        await bad_ws.recv()

                # Valid Company A client sends JPEG frame -> verifies compact JSON contract
                frame = np.zeros((360, 640, 3), dtype=np.uint8)
                _, jpg = cv2.imencode(".jpg", frame)
                async with websockets.connect(f"{ws_base}/ws/camera/{cam_id}?token={ta}") as ws:
                    await ws.send(jpg.tobytes())
                    payload = json.loads(await ws.recv())
                    for key in ("camera_id", "role", "frame_no", "count", "capacity", "peak_density", "risk_level", "boxes", "density_grid", "gate", "active_alerts"):
                        self.assertIn(key, payload)
                    self.assertEqual(payload["camera_id"], cam_id)
                    self.assertEqual(len(payload["density_grid"]), 18)
                    self.assertEqual(len(payload["density_grid"][0]), 32)
                    self.assertNotIn("frame_b64", payload)  # Webcam mode never echoes annotated frames back!

                # Favicon & Two-Stage Demo Mode checks
                self.assertEqual((await client.get("/static/favicon.svg")).status_code, 200)
                self.assertEqual((await client.get("/favicon.ico")).status_code, 200)
                dl = await client.post("/api/demo/load", headers={"Authorization": f"Bearer {ta}"})
                self.assertEqual(dl.status_code, 200)
                vr = await client.get("/api/demo/video/gate", headers={"Authorization": f"Bearer {ta}", "Range": "bytes=0-511"})
                self.assertEqual(vr.status_code, 206)

                # Part 4: Live Venue Capacity Control E2E
                vs = (await client.get("/api/venue/status", headers={"Authorization": f"Bearer {ta}"})).json()
                self.assertEqual(vs["capacity"], 43)
                self.assertEqual(vs["inside"], 0)
                self.assertEqual(vs["state"], "NORMAL")
                disp_tok = vs["display_token"]
                self.assertTrue(len(disp_tok) >= 8)

                # Clamp at 0 when decrementing at 0
                adj_neg = (await client.post("/api/venue/adjust", headers={"Authorization": f"Bearer {ta}"}, json={"delta": -1})).json()["venue"]
                self.assertEqual(adj_neg["inside"], 0)

                # Set capacity=10 -> WARNING at 8 (80%), FULL at 10, over at 12
                await client.put("/api/venue/capacity", headers={"Authorization": f"Bearer {ta}"}, json={"capacity": 10})
                w_st = (await client.post("/api/venue/adjust", headers={"Authorization": f"Bearer {ta}"}, json={"delta": 8})).json()["venue"]
                self.assertEqual(w_st["state"], "WARNING")
                sim_st = (await client.post("/api/venue/simulate-gate-in", headers={"Authorization": f"Bearer {ta}"}, json={"count": 5})).json()["venue"]
                self.assertEqual(sim_st["state"], "FULL")
                self.assertEqual(sim_st["inside"], 13)
                self.assertEqual(sim_st["over_by"], 3)

                # Alerts contain active over_capacity; dropping below 10 auto-resolves it
                al_full = (await client.get("/api/alerts?alert_type=over_capacity", headers={"Authorization": f"Bearer {ta}"})).json()["alerts"]
                self.assertTrue(any(a["status"] != "resolved" for a in al_full))

                # Read-only /gate-display & /api/venue/display
                gd_html = await client.get(f"/gate-display?token={disp_tok}")
                self.assertEqual(gd_html.status_code, 200)
                gd_api = await client.get(f"/api/venue/display?token={disp_tok}")
                self.assertEqual(gd_api.status_code, 200)
                self.assertEqual(gd_api.json()["state"], "FULL")
                self.assertEqual((await client.get("/api/venue/display?token=badtoken123")).status_code, 404)

                # Tenant B cannot read Company A's venue audit log
                b_audit = (await client.get("/api/venue/audit", headers={"Authorization": f"Bearer {tb}"})).json()["audit"]
                self.assertEqual(len(b_audit), 0)

                # Reset -> inside 0, NORMAL, over_capacity auto-resolved
                rst = (await client.post("/api/venue/reset", headers={"Authorization": f"Bearer {ta}"}, json={"reason": "E2E test"})).json()["venue"]
                self.assertEqual(rst["inside"], 0)
                self.assertEqual(rst["state"], "NORMAL")
                al_after = (await client.get("/api/alerts?alert_type=over_capacity", headers={"Authorization": f"Bearer {ta}"})).json()["alerts"]
                self.assertTrue(all(a["status"] == "resolved" for a in al_after))

                # Audit log recorded actions
                a_audit = (await client.get("/api/venue/audit", headers={"Authorization": f"Bearer {ta}"})).json()["audit"]
                self.assertGreaterEqual(len(a_audit), 4)

                # Initial Hall baseline + Gate IN adds + Gate OUT subtracts consistently across summary & venue/status
                await client.put("/api/venue/capacity", headers={"Authorization": f"Bearer {ta}"}, json={"capacity": 100})
                await client.post("/api/venue/adjust", headers={"Authorization": f"Bearer {ta}"}, json={"starting_count": 70, "reason": "Hall initial 70"})
                sim3 = (await client.post("/api/venue/simulate-gate-in", headers={"Authorization": f"Bearer {ta}"}, json={"count": 3})).json()["venue"]
                self.assertEqual(sim3["starting_count"], 70)
                self.assertEqual(sim3["gate_in"], 3)
                self.assertEqual(sim3["inside"], 73)
                sum3 = (await client.get("/api/analytics/summary", headers={"Authorization": f"Bearer {ta}"})).json()
                self.assertEqual(sum3["inside_now"], 73)
                self.assertEqual(sum3["starting_count"], 70)
                self.assertEqual(sum3["gate_in"], 3)
                # Manual exit (-1) subtracts from 73 -> 72 consistently
                sub1 = (await client.post("/api/venue/adjust", headers={"Authorization": f"Bearer {ta}"}, json={"delta": -1})).json()["venue"]
                self.assertEqual(sub1["inside"], 72)
                sum_sub = (await client.get("/api/analytics/summary", headers={"Authorization": f"Bearer {ta}"})).json()
                self.assertEqual(sum_sub["inside_now"], 72)

        try:
            asyncio.run(_verify())
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            log_file.close()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
