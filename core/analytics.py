"""Company-scoped analytics queries (occupancy curves, hourly traffic, summaries & CSV export)."""

from __future__ import annotations

import csv
import datetime
import io
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.db import db_get_venue_status, db_list_alerts, db_list_cameras, db_lock, get_db_connection


def get_occupancy_series(company_id: str, limit: int = 120, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        rows = conn.execute(
            """
            SELECT timestamp, camera_id, job_id, headcount, peak_density, median_speed, gate_in, gate_out, gate_inside
            FROM occupancy_samples
            WHERE company_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (company_id, int(limit)),
        ).fetchall()
        conn.close()
    return [dict(r) for r in reversed(rows)]


def get_hourly_traffic(company_id: str, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Aggregate entries (IN) and exits (OUT) per hour bucket from samples and historical jobs."""
    buckets: Dict[str, Dict[str, int]] = {}
    with db_lock:
        conn = get_db_connection(db_path)
        cam_rows = conn.execute(
            """
            SELECT substr(timestamp, 1, 13) as hour_key,
                   MAX(gate_in) as max_in,
                   MAX(gate_out) as max_out
            FROM occupancy_samples
            WHERE company_id = ? AND (gate_in > 0 OR gate_out > 0)
            GROUP BY hour_key, camera_id
            ORDER BY hour_key ASC
            """,
            (company_id,),
        ).fetchall()
        job_rows = conn.execute(
            """
            SELECT substr(created_at, 1, 13) as hour_key,
                   COALESCE(SUM(gate_in), 0) as j_in,
                   COALESCE(SUM(gate_out), 0) as j_out
            FROM jobs
            WHERE company_id = ? AND status = 'done'
            GROUP BY hour_key
            """,
            (company_id,),
        ).fetchall()
        conn.close()

    for r in cam_rows:
        hk = (r["hour_key"] or "") + ":00"
        b = buckets.setdefault(hk, {"hour": hk, "entries": 0, "exits": 0})
        b["entries"] += int(r["max_in"] or 0)
        b["exits"] += int(r["max_out"] or 0)

    for r in job_rows:
        hk = (r["hour_key"] or "") + ":00"
        b = buckets.setdefault(hk, {"hour": hk, "entries": 0, "exits": 0})
        b["entries"] += int(r["j_in"] or 0)
        b["exits"] += int(r["j_out"] or 0)

    return sorted(buckets.values(), key=lambda x: x["hour"])


def get_analytics_summary(company_id: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    cameras = db_list_cameras(company_id, db_path=db_path)
    alerts = db_list_alerts(company_id, limit=500, db_path=db_path)

    gate_in_total = 0
    gate_out_total = 0
    gate_inside_total = 0
    hall_headcount_total = 0
    has_gate = False
    has_hall = False

    for c in cameras:
        m = c.get("latest_metrics") or {}
        if c["role"] == "gate":
            has_gate = True
            g = m.get("gate") or {}
            gate_in_total += int(g.get("in", 0))
            gate_out_total += int(g.get("out", 0))
            gate_inside_total += int(g.get("inside", 0))
        else:
            has_hall = True
            hall_headcount_total += int(m.get("count", 0))

    with db_lock:
        conn = get_db_connection(db_path)
        peak_row = conn.execute(
            "SELECT headcount, timestamp FROM occupancy_samples WHERE company_id = ? ORDER BY headcount DESC LIMIT 1",
            (company_id,),
        ).fetchone()
        max_job_row = conn.execute(
            "SELECT COALESCE(MAX(max_people), 0) as mp FROM jobs WHERE company_id = ? AND status = 'done'",
            (company_id,),
        ).fetchone()
        conn.close()

    venue = db_get_venue_status(company_id, db_path=db_path)
    starting_count = int(venue.get("starting_count", 0))
    gate_in_total = int(venue.get("gate_in", 0))
    gate_out_total = int(venue.get("gate_out", 0))
    gate_inside_total = int(venue.get("inside", 0))
    hall_headcount_total = int(venue.get("hall_headcount") or 0)

    peak_sample = int(peak_row["headcount"]) if peak_row else 0
    peak_time = str(peak_row["timestamp"]) if peak_row else ""
    peak_today = max(peak_sample, int(max_job_row["mp"] or 0), hall_headcount_total, gate_inside_total)

    alerts_by_type: Dict[str, int] = {}
    active_alerts = 0
    for a in alerts:
        t = a["alert_type"]
        alerts_by_type[t] = alerts_by_type.get(t, 0) + 1
        if a["status"] == "new":
            active_alerts += 1

    inside_now = gate_inside_total
    return {
        "inside_now": inside_now,
        "starting_count": starting_count,
        "hall_baseline": starting_count,
        "hall_headcount": hall_headcount_total,
        "gate_in": gate_in_total,
        "gate_out": gate_out_total,
        "gate_net": gate_in_total - gate_out_total,
        "gate_inside": gate_inside_total,
        "capacity": venue.get("capacity", 43),
        "venue_state": venue.get("state", "NORMAL"),
        "mismatch_flag": bool(venue.get("mismatch_flag")),
        "mismatch_diff": int(venue.get("mismatch_diff") or 0),
        "peak_today": peak_today,
        "peak_time": peak_time,
        "total_entries": gate_in_total,
        "active_alerts": active_alerts,
        "total_alerts": len(alerts),
        "alerts_by_type": alerts_by_type,
        "online_cameras": sum(1 for c in cameras if c.get("status") == "online"),
        "total_cameras": len(cameras),
    }


def export_analytics_csv(company_id: str, db_path: Optional[Path] = None) -> str:
    """Serialize company-scoped occupancy samples & alerts summary to CSV string."""
    samples = get_occupancy_series(company_id, limit=1000, db_path=db_path)
    summary = get_analytics_summary(company_id, db_path=db_path)
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(["Section", "Timestamp / Metric", "Headcount / Value", "Peak Density", "Median Speed (bh/s)", "Gate IN", "Gate OUT", "Gate Net Inside", "Camera ID"])
    wr.writerow(["SUMMARY", "inside_now", summary["inside_now"], "", "", summary["gate_in"], summary["gate_out"], summary["gate_inside"], ""])
    wr.writerow(["SUMMARY", "peak_today", summary["peak_today"], summary["peak_time"], "", "", "", "", ""])
    wr.writerow(["SUMMARY", "active_alerts", summary["active_alerts"], "", "", "", "", "", ""])
    for s in samples:
        wr.writerow([
            "OCCUPANCY",
            s["timestamp"],
            s["headcount"],
            s["peak_density"],
            s["median_speed"] if s["median_speed"] is not None else "",
            s["gate_in"],
            s["gate_out"],
            s["gate_inside"],
            s.get("camera_id") or s.get("job_id") or "",
        ])
    return buf.getvalue()
