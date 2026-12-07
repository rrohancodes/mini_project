"""SQLite persistence, multi-tenant schema migration, and company-scoped queries for CrowdWatch."""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.auth import hash_password
from core.config import BASE_DIR, DB_PATH, LEGACY_OUTPUTS_DIR, OUTPUTS_DIR

db_lock = threading.Lock()


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def get_db_connection(db_path: Optional[Path] = None) -> sqlite3.Connection:
    target = str(db_path or DB_PATH)
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_columns(cur: sqlite3.Cursor, table_name: str) -> set[str]:
    rows = cur.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {r[1] for r in rows}


def init_db(db_path: Optional[Path] = None) -> None:
    """Create tables if absent, safely migrate legacy single-tenant schema, and ensure `demo` tenant."""
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS companies (
                id TEXT PRIMARY KEY,
                name TEXT UNIQUE NOT NULL,
                slug TEXT UNIQUE NOT NULL,
                default_capacity INTEGER DEFAULT 43,
                default_density_alert REAL DEFAULT 0.66,
                default_conf REAL DEFAULT 0.15,
                default_fall_sensitivity REAL DEFAULT 0.60,
                starting_count INTEGER DEFAULT 0,
                hall_baseline_latched INTEGER DEFAULT 0,
                mismatch_tolerance INTEGER DEFAULT 3,
                display_token TEXT,
                created_at TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                company_id TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT DEFAULT 'admin',
                created_at TEXT NOT NULL,
                FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS cameras (
                id TEXT PRIMARY KEY,
                company_id TEXT NOT NULL,
                name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'hall',
                source_type TEXT NOT NULL DEFAULT 'webcam',
                source_ref TEXT DEFAULT '',
                counting_line_json TEXT DEFAULT '{"x1":0.15,"y1":0.55,"x2":0.85,"y2":0.55,"in_dx":0,"in_dy":1}',
                capacity INTEGER DEFAULT 50,
                density_alert REAL DEFAULT 0.66,
                conf REAL DEFAULT 0.25,
                fall_sensitivity REAL DEFAULT 0.60,
                status TEXT DEFAULT 'offline',
                last_frame_at TEXT,
                latest_metrics_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                company_id TEXT NOT NULL DEFAULT 'demo',
                filename TEXT,
                sha256 TEXT,
                status TEXT,
                created_at TEXT,
                finished_at TEXT,
                max_people INTEGER,
                peak_density REAL,
                median_speed REAL,
                risk_level TEXT,
                model TEXT,
                device TEXT,
                mock INTEGER DEFAULT 0,
                capacity INTEGER DEFAULT 500,
                density_alert REAL DEFAULT 0.66,
                conf REAL DEFAULT 0.15,
                role TEXT DEFAULT 'hall',
                gate_in INTEGER DEFAULT 0,
                gate_out INTEGER DEFAULT 0,
                total_ids INTEGER DEFAULT 0
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS alert_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT,
                company_id TEXT NOT NULL DEFAULT 'demo',
                time_s REAL,
                alert TEXT,
                state TEXT,
                peak_density REAL,
                hotspot_people INTEGER,
                median_speed_bh REAL,
                FOREIGN KEY (job_id) REFERENCES jobs (id) ON DELETE CASCADE
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS alerts (
                id TEXT PRIMARY KEY,
                company_id TEXT NOT NULL,
                camera_id TEXT,
                job_id TEXT,
                source_name TEXT NOT NULL DEFAULT '',
                alert_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'warning',
                message TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                snapshot_path TEXT,
                metadata_json TEXT DEFAULT '{}',
                occurrence_count INTEGER DEFAULT 1,
                last_seen_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT,
                FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS occupancy_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id TEXT NOT NULL,
                camera_id TEXT,
                job_id TEXT,
                timestamp TEXT NOT NULL,
                headcount INTEGER NOT NULL,
                peak_density REAL DEFAULT 0.0,
                median_speed REAL,
                gate_in INTEGER DEFAULT 0,
                gate_out INTEGER DEFAULT 0,
                gate_inside INTEGER DEFAULT 0,
                FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS people_index (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vector_id INTEGER NOT NULL,
                company_id TEXT NOT NULL,
                source_type TEXT NOT NULL,
                camera_id TEXT,
                job_id TEXT,
                source_name TEXT NOT NULL DEFAULT '',
                source_role TEXT NOT NULL DEFAULT '',
                track_id INTEGER NOT NULL,
                timestamp_s REAL DEFAULT 0.0,
                wall_time TEXT NOT NULL,
                bbox_json TEXT NOT NULL,
                thumbnail_path TEXT NOT NULL,
                mock_tags TEXT DEFAULT '',
                FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS venue_audit_log (
                id TEXT PRIMARY KEY,
                company_id TEXT NOT NULL,
                actor_email TEXT,
                action TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                reason TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
            )
        """)

        # Non-destructive column migrations for existing pre-multitenant crowd.db files
        comp_cols = _table_columns(cur, "companies")
        for col, ddl in [
            ("starting_count", "INTEGER DEFAULT 0"),
            ("hall_baseline_latched", "INTEGER DEFAULT 0"),
            ("mismatch_tolerance", "INTEGER DEFAULT 3"),
            ("display_token", "TEXT"),
        ]:
            if col not in comp_cols:
                cur.execute(f"ALTER TABLE companies ADD COLUMN {col} {ddl}")
        job_cols = _table_columns(cur, "jobs")
        migrations_jobs = [
            ("company_id", "TEXT DEFAULT 'demo'"),
            ("capacity", "INTEGER DEFAULT 500"),
            ("density_alert", "REAL DEFAULT 0.66"),
            ("conf", "REAL DEFAULT 0.15"),
            ("role", "TEXT DEFAULT 'hall'"),
            ("gate_in", "INTEGER DEFAULT 0"),
            ("gate_out", "INTEGER DEFAULT 0"),
            ("total_ids", "INTEGER DEFAULT 0"),
        ]
        for col, ddl in migrations_jobs:
            if col not in job_cols:
                cur.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")

        ae_cols = _table_columns(cur, "alert_events")
        if "company_id" not in ae_cols:
            cur.execute("ALTER TABLE alert_events ADD COLUMN company_id TEXT DEFAULT 'demo'")

        al_cols = _table_columns(cur, "alerts")
        if "occurrence_count" not in al_cols:
            cur.execute("ALTER TABLE alerts ADD COLUMN occurrence_count INTEGER DEFAULT 1")
        if "last_seen_at" not in al_cols:
            cur.execute("ALTER TABLE alerts ADD COLUMN last_seen_at TEXT")
            cur.execute("UPDATE alerts SET last_seen_at = created_at WHERE last_seen_at IS NULL")

        pi_cols = _table_columns(cur, "people_index")
        if "source_role" not in pi_cols:
            cur.execute("ALTER TABLE people_index ADD COLUMN source_role TEXT NOT NULL DEFAULT ''")

        # Ensure `demo` company exists FIRST before backfilling legacy rows
        now = utc_now_iso()
        cur.execute(
            """
            INSERT OR IGNORE INTO companies (id, name, slug, default_capacity, default_density_alert, default_conf, default_fall_sensitivity, starting_count, mismatch_tolerance, display_token, created_at)
            VALUES ('demo', 'CrowdWatch Demo Venue', 'demo', 43, 0.66, 0.25, 0.60, 0, 3, ?, ?)
            """,
            (uuid.uuid4().hex, now),
        )
        cur.execute("UPDATE jobs SET company_id = 'demo' WHERE company_id IS NULL OR company_id = ''")
        cur.execute("UPDATE alert_events SET company_id = 'demo' WHERE company_id IS NULL OR company_id = ''")

        # Seed default demo login if missing
        demo_user = cur.execute("SELECT id FROM users WHERE email = 'demo@crowdwatch.ai'").fetchone()
        if not demo_user:
            cur.execute(
                """
                INSERT INTO users (id, company_id, email, full_name, password_hash, role, created_at)
                VALUES (?, 'demo', 'demo@crowdwatch.ai', 'Demo Safety Operator', ?, 'admin', ?)
                """,
                (uuid.uuid4().hex[:12], hash_password("demo123"), now),
            )

        # Indices
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_sha256 ON jobs (sha256)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_jobs_company_sha ON jobs (company_id, sha256)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_alerts_company_status ON alerts (company_id, status, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_occ_company_ts ON occupancy_samples (company_id, timestamp)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_people_company_vec ON people_index (company_id, vector_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cameras_company ON cameras (company_id)")

        conn.commit()
        conn.close()


# ---------------------------------------------------------------------------
# Auth & Company Helpers
# ---------------------------------------------------------------------------

def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or f"org-{uuid.uuid4().hex[:6]}"


def db_create_company_and_user(
    company_name: str,
    email: str,
    full_name: str,
    password_hash: str,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    now = utc_now_iso()
    email_norm = email.strip().lower()
    base_slug = _slugify(company_name)
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.cursor()
        if cur.execute("SELECT id FROM users WHERE email = ?", (email_norm,)).fetchone():
            conn.close()
            raise ValueError("An account with this email already exists.")

        existing_company = cur.execute("SELECT * FROM companies WHERE LOWER(name) = LOWER(?)", (company_name.strip(),)).fetchone()
        if existing_company:
            conn.close()
            raise ValueError("A company with that name already exists.")

        slug = base_slug
        if cur.execute("SELECT id FROM companies WHERE slug = ?", (slug,)).fetchone():
            slug = f"{base_slug}-{uuid.uuid4().hex[:4]}"

        company_id = uuid.uuid4().hex[:12]
        user_id = uuid.uuid4().hex[:12]
        display_tok = uuid.uuid4().hex
        cur.execute(
            """
            INSERT INTO companies (id, name, slug, default_capacity, default_density_alert, default_conf, default_fall_sensitivity, starting_count, mismatch_tolerance, display_token, created_at)
            VALUES (?, ?, ?, 43, 0.66, 0.25, 0.60, 0, 3, ?, ?)
            """,
            (company_id, company_name.strip(), slug, display_tok, now),
        )
        cur.execute(
            """
            INSERT INTO users (id, company_id, email, full_name, password_hash, role, created_at)
            VALUES (?, ?, ?, ?, ?, 'admin', ?)
            """,
            (user_id, company_id, email_norm, full_name.strip(), password_hash, now),
        )
        conn.commit()
        user_row = dict(cur.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())
        comp_row = dict(cur.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone())
        conn.close()
        user_row["company"] = comp_row
        return user_row


def db_get_user_by_email(email: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email.strip(),)).fetchone()
        if not row:
            conn.close()
            return None
        user = dict(row)
        comp = conn.execute("SELECT * FROM companies WHERE id = ?", (user["company_id"],)).fetchone()
        conn.close()
        user["company"] = dict(comp) if comp else None
        return user


def db_get_user_by_id(user_id: str, company_id: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT * FROM users WHERE id = ? AND company_id = ?", (user_id, company_id)).fetchone()
        if not row:
            conn.close()
            return None
        user = dict(row)
        user.pop("password_hash", None)
        comp = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        conn.close()
        user["company"] = dict(comp) if comp else None
        return user


def db_get_company(company_id: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        conn.close()
        return dict(row) if row else None


def db_update_company_settings(company_id: str, updates: Dict[str, Any], db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    allowed = {"name", "default_capacity", "default_density_alert", "default_conf", "default_fall_sensitivity"}
    fields = {k: v for k, v in updates.items() if k in allowed and v is not None}
    if not fields:
        return db_get_company(company_id, db_path)
    assigns = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [company_id]
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(f"UPDATE companies SET {assigns} WHERE id = ?", vals)
        conn.commit()
        row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        conn.close()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Camera Registry CRUD (Tenant-Scoped)
# ---------------------------------------------------------------------------

def _deserialize_camera(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["counting_line"] = json.loads(d.get("counting_line_json") or "{}")
    except Exception:
        d["counting_line"] = {"x1": 0.15, "y1": 0.55, "x2": 0.85, "y2": 0.55, "in_dx": 0, "in_dy": 1}
    try:
        d["latest_metrics"] = json.loads(d.get("latest_metrics_json") or "{}")
    except Exception:
        d["latest_metrics"] = {}
    return d


def db_list_cameras(company_id: str, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        rows = conn.execute(
            "SELECT * FROM cameras WHERE company_id = ? ORDER BY created_at ASC",
            (company_id,),
        ).fetchall()
        conn.close()
        return [_deserialize_camera(r) for r in rows]


def db_get_camera(camera_id: str, company_id: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute(
            "SELECT * FROM cameras WHERE id = ? AND company_id = ?",
            (camera_id, company_id),
        ).fetchone()
        conn.close()
        return _deserialize_camera(row) if row else None


def db_create_camera(company_id: str, payload: Dict[str, Any], db_path: Optional[Path] = None) -> Dict[str, Any]:
    cam_id = payload.get("id") or uuid.uuid4().hex[:12]
    now = utc_now_iso()
    cl = payload.get("counting_line") or {"x1": 0.15, "y1": 0.55, "x2": 0.85, "y2": 0.55, "in_dx": 0, "in_dy": 1}
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            """
            INSERT INTO cameras (id, company_id, name, role, source_type, source_ref, counting_line_json, capacity, density_alert, conf, fall_sensitivity, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cam_id,
                company_id,
                payload.get("name", "Camera"),
                payload.get("role", "hall"),
                payload.get("source_type", "webcam"),
                payload.get("source_ref", ""),
                json.dumps(cl),
                int(payload.get("capacity", 50)),
                float(payload.get("density_alert", 0.66)),
                float(payload.get("conf", 0.25)),
                float(payload.get("fall_sensitivity", 0.60)),
                payload.get("status", "offline"),
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM cameras WHERE id = ?", (cam_id,)).fetchone()
        conn.close()
        return _deserialize_camera(row)


def db_update_camera(camera_id: str, company_id: str, payload: Dict[str, Any], db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    updates: Dict[str, Any] = {}
    for k in ("name", "role", "source_type", "source_ref", "status"):
        if k in payload and payload[k] is not None:
            updates[k] = str(payload[k])
    if "capacity" in payload and payload["capacity"] is not None:
        updates["capacity"] = int(payload["capacity"])
    for k in ("density_alert", "conf", "fall_sensitivity"):
        if k in payload and payload[k] is not None:
            updates[k] = float(payload[k])
    if "counting_line" in payload and payload["counting_line"] is not None:
        updates["counting_line_json"] = json.dumps(payload["counting_line"])

    if not updates:
        return db_get_camera(camera_id, company_id, db_path)

    assigns = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [camera_id, company_id]
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(f"UPDATE cameras SET {assigns} WHERE id = ? AND company_id = ?", vals)
        conn.commit()
        row = conn.execute("SELECT * FROM cameras WHERE id = ? AND company_id = ?", (camera_id, company_id)).fetchone()
        conn.close()
        return _deserialize_camera(row) if row else None


def db_delete_camera(camera_id: str, company_id: str, db_path: Optional[Path] = None) -> bool:
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.execute("DELETE FROM cameras WHERE id = ? AND company_id = ?", (camera_id, company_id))
        conn.commit()
        conn.close()
        return cur.rowcount > 0


def db_set_camera_runtime(
    camera_id: str,
    status: str,
    last_frame_at: Optional[str] = None,
    latest_metrics: Optional[Dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> None:
    with db_lock:
        conn = get_db_connection(db_path)
        if latest_metrics is not None and last_frame_at is not None:
            conn.execute(
                "UPDATE cameras SET status = ?, last_frame_at = ?, latest_metrics_json = ? WHERE id = ?",
                (status, last_frame_at, json.dumps(latest_metrics), camera_id),
            )
        else:
            conn.execute("UPDATE cameras SET status = ? WHERE id = ?", (status, camera_id))
        conn.commit()
        conn.close()


# ---------------------------------------------------------------------------
# Upload / Batch Video Jobs (Tenant-Scoped + Legacy Readable)
# ---------------------------------------------------------------------------

def resolve_job_output_file(filename: str) -> Optional[Path]:
    """Locate a processed job artifact across current `DATA_DIR/outputs` or legacy `./outputs`."""
    p_new = OUTPUTS_DIR / filename
    if p_new.exists():
        return p_new
    p_old = LEGACY_OUTPUTS_DIR / filename
    if p_old.exists():
        return p_old
    return None


def db_find_cached_job(file_sha256: str, company_id: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.cursor()
        row = cur.execute(
            """
            SELECT * FROM jobs
            WHERE sha256 = ? AND company_id = ? AND status = 'done'
            ORDER BY finished_at DESC LIMIT 1
            """,
            (file_sha256, company_id),
        ).fetchone()
        if not row:
            conn.close()
            return None

        job_data = dict(row)
        if not resolve_job_output_file(f"{job_data['id']}.mp4"):
            conn.close()
            return None

        events = [
            dict(r)
            for r in cur.execute(
                "SELECT time_s, alert, state, peak_density, hotspot_people, median_speed_bh FROM alert_events WHERE job_id = ? ORDER BY time_s ASC",
                (job_data["id"],),
            ).fetchall()
        ]
        conn.close()
        job_data["events"] = events
        return job_data


def db_insert_job(job: Dict[str, Any], db_path: Optional[Path] = None) -> None:
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            """
            INSERT OR REPLACE INTO jobs
            (id, company_id, filename, sha256, status, created_at, finished_at, max_people, peak_density, median_speed, risk_level, model, device, mock, capacity, density_alert, conf, role, total_ids)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job["id"],
                job.get("company_id", "demo"),
                job["filename"],
                job.get("sha256"),
                job["status"],
                job["created_at"],
                job.get("finished_at"),
                job.get("max_people"),
                job.get("peak_density"),
                job.get("median_speed"),
                job.get("risk_level"),
                job.get("model", "YOLOv8m"),
                job.get("device", "CPU"),
                1 if job.get("mock") else 0,
                int(job.get("capacity", 500)),
                float(job.get("density_alert", 0.66)),
                float(job.get("conf", 0.15)),
                job.get("role", "hall"),
                int(job.get("total_ids", 0)),
            ),
        )
        conn.commit()
        conn.close()


def db_update_job_done(job_id: str, company_id: str, results: Dict[str, Any], model_str: str, device_str: str, db_path: Optional[Path] = None) -> None:
    finished_at = utc_now_iso()
    gate_stats = results.get("gate") or {}
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE jobs SET
                status = 'done',
                finished_at = ?,
                max_people = ?,
                peak_density = ?,
                median_speed = ?,
                risk_level = ?,
                model = ?,
                device = ?,
                total_ids = ?,
                gate_in = ?,
                gate_out = ?
            WHERE id = ? AND company_id = ?
            """,
            (
                finished_at,
                results.get("max_people", 0),
                results.get("peak_density", 0.0),
                results.get("median_speed"),
                results.get("risk_level", "LOW"),
                model_str,
                device_str,
                int(results.get("total_ids", 0)),
                int(gate_stats.get("in", 0)),
                int(gate_stats.get("out", 0)),
                job_id,
                company_id,
            ),
        )
        cur.execute("DELETE FROM alert_events WHERE job_id = ?", (job_id,))
        for ev in results.get("events", []):
            cur.execute(
                """
                INSERT INTO alert_events (job_id, company_id, time_s, alert, state, peak_density, hotspot_people, median_speed_bh)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    company_id,
                    ev.get("time_s", 0.0),
                    ev.get("alert", ""),
                    ev.get("state", ""),
                    ev.get("peak_density", 0.0),
                    ev.get("hotspot_people", 0),
                    ev.get("median_speed_bh"),
                ),
            )
        conn.commit()
        conn.close()


def db_update_job_error(job_id: str, company_id: str, message: str, db_path: Optional[Path] = None) -> None:
    finished_at = utc_now_iso()
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            "UPDATE jobs SET status = 'error', finished_at = ? WHERE id = ? AND company_id = ?",
            (finished_at, job_id, company_id),
        )
        conn.commit()
        conn.close()


def db_get_job(job_id: str, company_id: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT * FROM jobs WHERE id = ? AND company_id = ?", (job_id, company_id)).fetchone()
        if not row:
            conn.close()
            return None
        job_data = dict(row)
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT time_s, alert, state, peak_density, hotspot_people, median_speed_bh FROM alert_events WHERE job_id = ? ORDER BY time_s ASC",
                (job_id,),
            ).fetchall()
        ]
        conn.close()
        job_data["events"] = events
        return job_data


def db_get_history(company_id: str, limit: int = 25, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        rows = conn.execute(
            """
            SELECT j.*, COUNT(e.id) as alert_count
            FROM jobs j
            LEFT JOIN alert_events e ON j.id = e.job_id AND e.state = 'START'
            WHERE j.company_id = ?
            GROUP BY j.id
            ORDER BY j.created_at DESC
            LIMIT ?
            """,
            (company_id, limit),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Unified Alerts (Tenant-Scoped)
# ---------------------------------------------------------------------------

def db_create_alert(
    company_id: str,
    alert_type: str,
    severity: str,
    message: str,
    *,
    camera_id: Optional[str] = None,
    job_id: Optional[str] = None,
    source_name: str = "",
    snapshot_path: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Insert a new alert OR deduplicate against an existing active (`new`/`ack`) alert.

    When an active alert of the same `(company_id, camera_id/job_id, alert_type)` already
    exists, increments `occurrence_count` and updates `last_seen_at` / `message` / `metadata_json`
    instead of inserting duplicate rows, setting `deduplicated=True` on the returned dict.
    """
    now = utc_now_iso()
    with db_lock:
        conn = get_db_connection(db_path)
        existing = None
        if camera_id:
            existing = conn.execute(
                """
                SELECT * FROM alerts
                WHERE company_id = ? AND camera_id = ? AND alert_type = ? AND status IN ('new', 'ack')
                ORDER BY created_at DESC LIMIT 1
                """,
                (company_id, camera_id, alert_type),
            ).fetchone()
        elif job_id:
            existing = conn.execute(
                """
                SELECT * FROM alerts
                WHERE company_id = ? AND job_id = ? AND alert_type = ? AND status IN ('new', 'ack')
                ORDER BY created_at DESC LIMIT 1
                """,
                (company_id, job_id, alert_type),
            ).fetchone()

        if existing:
            aid = existing["id"]
            new_count = int(existing["occurrence_count"] or 1) + 1
            conn.execute(
                """
                UPDATE alerts
                SET occurrence_count = ?, last_seen_at = ?, updated_at = ?, message = ?, metadata_json = ?
                WHERE id = ?
                """,
                (new_count, now, now, message, json.dumps(metadata or {}), aid),
            )
            conn.commit()
            row = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (aid,)).fetchone())
            conn.close()
            row["deduplicated"] = True
            return row

        alert_id = uuid.uuid4().hex[:12]
        conn.execute(
            """
            INSERT INTO alerts (id, company_id, camera_id, job_id, source_name, alert_type, severity, message, status, snapshot_path, metadata_json, occurrence_count, last_seen_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, 1, ?, ?, ?)
            """,
            (
                alert_id,
                company_id,
                camera_id,
                job_id,
                source_name,
                alert_type,
                severity,
                message,
                snapshot_path,
                json.dumps(metadata or {}),
                now,
                now,
                now,
            ),
        )
        conn.commit()
        row = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone())
        conn.close()
        row["deduplicated"] = False
        return row


def db_list_alerts(
    company_id: str,
    alert_type: Optional[str] = None,
    status: Optional[str] = None,
    camera_id: Optional[str] = None,
    limit: int = 100,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: List[Any] = [company_id]
    if alert_type and alert_type != "all":
        clauses.append("alert_type = ?")
        params.append(alert_type)
    if status and status != "all":
        clauses.append("status = ?")
        params.append(status)
    if camera_id:
        clauses.append("camera_id = ?")
        params.append(camera_id)
    params.append(limit)
    sql = f"SELECT * FROM alerts WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?"
    with db_lock:
        conn = get_db_connection(db_path)
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["metadata"] = json.loads(d.get("metadata_json") or "{}")
            except Exception:
                d["metadata"] = {}
            out.append(d)
        return out


# ---------------------------------------------------------------------------
# Venue Capacity Control & Audit Helpers (Part 4)
# ---------------------------------------------------------------------------

def db_log_venue_audit(
    company_id: str,
    actor_email: str,
    action: str,
    old_value: Any,
    new_value: Any,
    reason: str = "",
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    now = utc_now_iso()
    entry_id = uuid.uuid4().hex[:12]
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            """
            INSERT INTO venue_audit_log (id, company_id, actor_email, action, old_value, new_value, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (entry_id, company_id, actor_email, action, str(old_value), str(new_value), reason or "", now),
        )
        conn.commit()
        row = dict(conn.execute("SELECT * FROM venue_audit_log WHERE id = ?", (entry_id,)).fetchone())
        conn.close()
        return row


def db_list_venue_audit(company_id: str, limit: int = 50, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        rows = conn.execute(
            "SELECT * FROM venue_audit_log WHERE company_id = ? ORDER BY created_at DESC LIMIT ?",
            (company_id, int(limit)),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def db_get_or_create_display_token(company_id: str, db_path: Optional[Path] = None) -> str:
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT display_token FROM companies WHERE id = ?", (company_id,)).fetchone()
        tok = row["display_token"] if row and row["display_token"] else ""
        if not tok:
            tok = uuid.uuid4().hex
            conn.execute("UPDATE companies SET display_token = ? WHERE id = ?", (tok, company_id))
            conn.commit()
        conn.close()
        return tok


def db_get_company_by_display_token(token: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT * FROM companies WHERE display_token = ?", (token.strip(),)).fetchone()
        conn.close()
        return dict(row) if row else None


def db_get_venue_status(company_id: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    with db_lock:
        conn = get_db_connection(db_path)
        comp = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not comp:
            conn.close()
            raise ValueError("Company not found")
        comp_d = dict(comp)
        if not comp_d.get("display_token"):
            tok = uuid.uuid4().hex
            conn.execute("UPDATE companies SET display_token = ? WHERE id = ?", (tok, company_id))
            conn.commit()
            comp_d["display_token"] = tok

        cams = conn.execute("SELECT id, name, role, latest_metrics_json, status FROM cameras WHERE company_id = ?", (company_id,)).fetchall()
        conn.close()

    capacity = max(1, int(comp_d.get("default_capacity") or 43))
    starting_count = int(comp_d.get("starting_count") or 0)
    mismatch_tol = max(0, int(comp_d.get("mismatch_tolerance") if comp_d.get("mismatch_tolerance") is not None else 3))

    gate_in = 0
    gate_out = 0
    hall_headcount: Optional[int] = None
    for c in cams:
        try:
            m = json.loads(c["latest_metrics_json"] or "{}")
        except Exception:
            m = {}
        role = (c["role"] or "").lower()
        if role == "gate":
            g = m.get("gate") or {}
            gate_in += int(g.get("in") or 0)
            gate_out += int(g.get("out") or 0)
        elif role == "hall":
            if m.get("count") is not None:
                hall_headcount = (hall_headcount or 0) + int(m.get("count") or 0)

    inside = max(0, starting_count + gate_in - gate_out)
    free = max(0, capacity - inside)
    over_by = max(0, inside - capacity)
    pct = round((inside / max(1, capacity)) * 100.0, 1)
    if inside >= capacity:
        state = "FULL"
    elif pct >= 80.0:
        state = "WARNING"
    else:
        state = "NORMAL"

    mismatch_flag = hall_headcount is not None and abs(inside - hall_headcount) > mismatch_tol
    mismatch_diff = (inside - hall_headcount) if hall_headcount is not None else 0

    return {
        "company_id": company_id,
        "company_name": comp_d.get("name", "Venue"),
        "capacity": capacity,
        "starting_count": starting_count,
        "hall_baseline": starting_count,
        "hall_baseline_latched": bool(comp_d.get("hall_baseline_latched", 0)),
        "gate_in": gate_in,
        "gate_out": gate_out,
        "gate_net": gate_in - gate_out,
        "inside": inside,
        "free": free,
        "over_by": over_by,
        "pct": pct,
        "state": state,
        "hall_headcount": hall_headcount,
        "mismatch_tolerance": mismatch_tol,
        "mismatch_flag": mismatch_flag,
        "mismatch_diff": mismatch_diff,
        "display_token": comp_d.get("display_token"),
        "advisory_notice": "Advisory only: alerts and signage do not physically block entry.",
        "updated_at": utc_now_iso(),
    }


def db_set_venue_capacity(
    company_id: str,
    capacity: int,
    actor_email: str = "system",
    reason: str = "",
    mismatch_tolerance: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    cap = max(1, int(capacity))
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT default_capacity, mismatch_tolerance FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not row:
            conn.close()
            raise ValueError("Company not found")
        old_cap = int(row["default_capacity"] or 43)
        if mismatch_tolerance is not None:
            conn.execute(
                "UPDATE companies SET default_capacity = ?, mismatch_tolerance = ? WHERE id = ?",
                (cap, max(0, int(mismatch_tolerance)), company_id),
            )
        else:
            conn.execute("UPDATE companies SET default_capacity = ? WHERE id = ?", (cap, company_id))
        conn.commit()
        conn.close()
    db_log_venue_audit(company_id, actor_email, "set_capacity", old_cap, cap, reason or "Capacity updated", db_path=db_path)
    return db_get_venue_status(company_id, db_path=db_path)


def db_adjust_venue_counts(
    company_id: str,
    delta: int = 0,
    starting_count: Optional[int] = None,
    actor_email: str = "system",
    reason: str = "",
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    before = db_get_venue_status(company_id, db_path=db_path)
    net_gate = before["gate_in"] - before["gate_out"]
    if starting_count is not None:
        new_start = max(0, int(starting_count))
        action = "set_starting_count"
        old_v, new_v = before["starting_count"], new_start
    else:
        target_inside = max(0, before["inside"] + int(delta))
        new_start = target_inside - net_gate
        action = "manual_adjust"
        old_v, new_v = before["inside"], target_inside

    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            "UPDATE companies SET starting_count = ?, hall_baseline_latched = 1 WHERE id = ?",
            (new_start, company_id),
        )
        conn.commit()
        conn.close()

    db_log_venue_audit(company_id, actor_email, action, old_v, new_v, reason or f"delta={delta}", db_path=db_path)
    return db_get_venue_status(company_id, db_path=db_path)


def db_latch_hall_baseline(
    company_id: str,
    hall_count: int,
    actor_email: str = "hall-auto",
    reason: str = "Initial hall occupancy baseline",
    force: bool = False,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Seed starting_count from initial Hall headcount if not yet latched (or when forced)."""
    val = max(0, int(hall_count))
    updated = False
    old_val = 0
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT starting_count, hall_baseline_latched FROM companies WHERE id = ?", (company_id,)).fetchone()
        if row and (force or int(row["hall_baseline_latched"] or 0) == 0):
            old_val = int(row["starting_count"] or 0)
            conn.execute(
                "UPDATE companies SET starting_count = ?, hall_baseline_latched = 1 WHERE id = ?",
                (val, company_id),
            )
            conn.commit()
            updated = True
        conn.close()
    if updated and old_val != val:
        db_log_venue_audit(company_id, actor_email, "hall_baseline_detected", old_val, val, reason, db_path=db_path)
    return db_get_venue_status(company_id, db_path=db_path)


def db_reset_venue_counts(
    company_id: str,
    actor_email: str = "system",
    reason: str = "Manual reset",
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    before = db_get_venue_status(company_id, db_path=db_path)
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute("UPDATE companies SET starting_count = 0, hall_baseline_latched = 1 WHERE id = ?", (company_id,))
        cams = conn.execute("SELECT id, latest_metrics_json FROM cameras WHERE company_id = ? AND role = 'gate'", (company_id,)).fetchall()
        for c in cams:
            try:
                m = json.loads(c["latest_metrics_json"] or "{}")
            except Exception:
                m = {}
            m["gate"] = {"in": 0, "out": 0, "inside": 0, "net": 0}
            conn.execute("UPDATE cameras SET latest_metrics_json = ? WHERE id = ?", (json.dumps(m), c["id"]))
        conn.commit()
        conn.close()
    db_log_venue_audit(company_id, actor_email, "reset_counts", before["inside"], 0, reason, db_path=db_path)
    return db_get_venue_status(company_id, db_path=db_path)


def db_resolve_alerts_by_type(
    company_id: str,
    alert_type: str,
    db_path: Optional[Path] = None,
) -> int:
    now = utc_now_iso()
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.execute(
            """
            UPDATE alerts
            SET status = 'resolved', updated_at = ?
            WHERE company_id = ? AND alert_type = ? AND status != 'resolved'
            """,
            (now, company_id, alert_type),
        )
        conn.commit()
        n = cur.rowcount
        conn.close()
        return int(n)


def db_update_alert_status(alert_id: str, company_id: str, new_status: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    now = utc_now_iso()
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            "UPDATE alerts SET status = ?, updated_at = ? WHERE id = ? AND company_id = ?",
            (new_status, now, alert_id, company_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM alerts WHERE id = ? AND company_id = ?", (alert_id, company_id)).fetchone()
        conn.close()
        return dict(row) if row else None


def db_get_snapshot_owner(snapshot_name: str, company_id: str, db_path: Optional[Path] = None) -> bool:
    """Confirm that `snapshot_name` belongs strictly to an alert or thumbnail owned by `company_id`."""
    clean = Path(snapshot_name).name
    if not clean:
        return False
    with db_lock:
        conn = get_db_connection(db_path)
        a_rows = conn.execute(
            "SELECT snapshot_path FROM alerts WHERE company_id = ? AND snapshot_path IS NOT NULL",
            (company_id,),
        ).fetchall()
        if any(Path(r[0]).name == clean for r in a_rows):
            conn.close()
            return True
        p_rows = conn.execute(
            "SELECT thumbnail_path FROM people_index WHERE company_id = ? AND thumbnail_path IS NOT NULL",
            (company_id,),
        ).fetchall()
        conn.close()
        return any(Path(r[0]).name == clean for r in p_rows)


def db_company_owns_upload(filename: str, company_id: str, db_path: Optional[Path] = None) -> bool:
    """Verify whether `<job_id>.<ext>` corresponds to a job belonging to `company_id`."""
    job_id = Path(filename).stem
    if not job_id:
        return False
    with db_lock:
        conn = get_db_connection(db_path)
        hit = conn.execute(
            "SELECT id FROM jobs WHERE id = ? AND company_id = ? LIMIT 1",
            (job_id, company_id),
        ).fetchone()
        conn.close()
        return hit is not None


# ---------------------------------------------------------------------------
# Occupancy Samples & People Search Index (Tenant-Scoped)
# ---------------------------------------------------------------------------

def db_insert_occupancy_sample(
    company_id: str,
    headcount: int,
    peak_density: float = 0.0,
    median_speed: Optional[float] = None,
    gate_in: int = 0,
    gate_out: int = 0,
    gate_inside: int = 0,
    camera_id: Optional[str] = None,
    job_id: Optional[str] = None,
    timestamp: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> None:
    ts = timestamp or utc_now_iso()
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            """
            INSERT INTO occupancy_samples (company_id, camera_id, job_id, timestamp, headcount, peak_density, median_speed, gate_in, gate_out, gate_inside)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (company_id, camera_id, job_id, ts, int(headcount), float(peak_density), median_speed, int(gate_in), int(gate_out), int(gate_inside)),
        )
        conn.commit()
        conn.close()


def db_insert_person_entry(
    vector_id: int,
    company_id: str,
    source_type: str,
    source_name: str,
    track_id: int,
    timestamp_s: float,
    wall_time: str,
    bbox: List[float],
    thumbnail_path: str,
    camera_id: Optional[str] = None,
    job_id: Optional[str] = None,
    source_role: str = "",
    mock_tags: str = "",
    db_path: Optional[Path] = None,
) -> int:
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.execute(
            """
            INSERT INTO people_index (vector_id, company_id, source_type, camera_id, job_id, source_name, source_role, track_id, timestamp_s, wall_time, bbox_json, thumbnail_path, mock_tags)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(vector_id),
                company_id,
                source_type,
                camera_id,
                job_id,
                source_name,
                source_role,
                int(track_id),
                float(timestamp_s),
                wall_time,
                json.dumps(bbox),
                thumbnail_path,
                mock_tags,
            ),
        )
        conn.commit()
        rid = cur.lastrowid
        conn.close()
        return int(rid)


def db_clear_people_for_source(
    company_id: str,
    *,
    camera_id: Optional[str] = None,
    job_id: Optional[str] = None,
    source_role: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> int:
    """Remove stale `people_index` rows for a camera/job/role prior to re-indexing."""
    clauses = ["company_id = ?"]
    params: List[Any] = [company_id]
    if camera_id:
        clauses.append("camera_id = ?")
        params.append(camera_id)
    elif job_id:
        clauses.append("job_id = ?")
        params.append(job_id)
    elif source_role:
        clauses.append("source_role = ?")
        params.append(source_role)
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.execute(f"DELETE FROM people_index WHERE {' AND '.join(clauses)}", params)
        conn.commit()
        n = cur.rowcount
        conn.close()
        return int(n)


def db_get_people_for_company(
    company_id: str,
    source_filter: Optional[str] = None,
    vector_ids: Optional[List[int]] = None,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    clauses = ["company_id = ?"]
    params: List[Any] = [company_id]
    sf = (source_filter or "").strip().lower()
    if sf in ("live", "camera"):
        clauses.append("source_type = 'camera'")
    elif sf in ("uploaded", "job"):
        clauses.append("source_type = 'job'")
    elif sf in ("gate", "hall"):
        clauses.append("(LOWER(source_role) = ? OR LOWER(source_name) LIKE ?)")
        params.extend([sf, f"%{sf}%"])
    if vector_ids is not None:
        if not vector_ids:
            return []
        placeholders = ",".join("?" for _ in vector_ids)
        clauses.append(f"vector_id IN ({placeholders})")
        params.extend(vector_ids)

    sql = f"SELECT * FROM people_index WHERE {' AND '.join(clauses)} ORDER BY id DESC"
    with db_lock:
        conn = get_db_connection(db_path)
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["bbox"] = json.loads(d.get("bbox_json") or "[0,0,0,0]")
            except Exception:
                d["bbox"] = [0, 0, 0, 0]
            out.append(d)
        return out


# ---------------------------------------------------------------------------
# Venue Capacity Control & Audit Helpers (Part 4)
# ---------------------------------------------------------------------------

def db_log_venue_audit(
    company_id: str,
    actor_email: str,
    action: str,
    old_value: Any,
    new_value: Any,
    reason: str = "",
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    now = utc_now_iso()
    entry_id = uuid.uuid4().hex[:12]
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            """
            INSERT INTO venue_audit_log (id, company_id, actor_email, action, old_value, new_value, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (entry_id, company_id, actor_email, action, str(old_value), str(new_value), reason or "", now),
        )
        conn.commit()
        row = dict(conn.execute("SELECT * FROM venue_audit_log WHERE id = ?", (entry_id,)).fetchone())
        conn.close()
        return row


def db_list_venue_audit(company_id: str, limit: int = 50, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    with db_lock:
        conn = get_db_connection(db_path)
        rows = conn.execute(
            "SELECT * FROM venue_audit_log WHERE company_id = ? ORDER BY created_at DESC LIMIT ?",
            (company_id, int(limit)),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def db_get_or_create_display_token(company_id: str, db_path: Optional[Path] = None) -> str:
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT display_token FROM companies WHERE id = ?", (company_id,)).fetchone()
        tok = row["display_token"] if row and row["display_token"] else ""
        if not tok:
            tok = uuid.uuid4().hex
            conn.execute("UPDATE companies SET display_token = ? WHERE id = ?", (tok, company_id))
            conn.commit()
        conn.close()
        return tok


def db_get_company_by_display_token(token: str, db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT * FROM companies WHERE display_token = ?", (token.strip(),)).fetchone()
        conn.close()
        return dict(row) if row else None


def db_get_venue_status(company_id: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    with db_lock:
        conn = get_db_connection(db_path)
        comp = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not comp:
            conn.close()
            raise ValueError("Company not found")
        comp_d = dict(comp)
        if not comp_d.get("display_token"):
            tok = uuid.uuid4().hex
            conn.execute("UPDATE companies SET display_token = ? WHERE id = ?", (tok, company_id))
            conn.commit()
            comp_d["display_token"] = tok

        cams = conn.execute("SELECT id, name, role, latest_metrics_json, status FROM cameras WHERE company_id = ?", (company_id,)).fetchall()
        conn.close()

    capacity = max(1, int(comp_d.get("default_capacity") or 43))
    starting_count = int(comp_d.get("starting_count") or 0)
    mismatch_tol = max(0, int(comp_d.get("mismatch_tolerance") if comp_d.get("mismatch_tolerance") is not None else 3))

    gate_in = 0
    gate_out = 0
    hall_headcount: Optional[int] = None
    for c in cams:
        try:
            m = json.loads(c["latest_metrics_json"] or "{}")
        except Exception:
            m = {}
        role = (c["role"] or "").lower()
        if role == "gate":
            g = m.get("gate") or {}
            gate_in += int(g.get("in") or 0)
            gate_out += int(g.get("out") or 0)
        elif role == "hall":
            if m.get("count") is not None:
                hall_headcount = (hall_headcount or 0) + int(m.get("count") or 0)

    inside = max(0, starting_count + gate_in - gate_out)
    free = max(0, capacity - inside)
    over_by = max(0, inside - capacity)
    pct = round((inside / max(1, capacity)) * 100.0, 1)
    if inside >= capacity:
        state = "FULL"
    elif pct >= 80.0:
        state = "WARNING"
    else:
        state = "NORMAL"

    mismatch_flag = hall_headcount is not None and abs(inside - hall_headcount) > mismatch_tol
    mismatch_diff = (inside - hall_headcount) if hall_headcount is not None else 0

    return {
        "company_id": company_id,
        "company_name": comp_d.get("name", "Venue"),
        "capacity": capacity,
        "starting_count": starting_count,
        "hall_baseline": starting_count,
        "hall_baseline_latched": bool(comp_d.get("hall_baseline_latched", 0)),
        "gate_in": gate_in,
        "gate_out": gate_out,
        "gate_net": gate_in - gate_out,
        "inside": inside,
        "free": free,
        "over_by": over_by,
        "pct": pct,
        "state": state,
        "hall_headcount": hall_headcount,
        "mismatch_tolerance": mismatch_tol,
        "mismatch_flag": mismatch_flag,
        "mismatch_diff": mismatch_diff,
        "display_token": comp_d.get("display_token"),
        "advisory_notice": "Advisory only: alerts and signage do not physically block entry.",
        "updated_at": utc_now_iso(),
    }


def db_set_venue_capacity(
    company_id: str,
    capacity: int,
    actor_email: str = "system",
    reason: str = "",
    mismatch_tolerance: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    cap = max(1, int(capacity))
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT default_capacity, mismatch_tolerance FROM companies WHERE id = ?", (company_id,)).fetchone()
        if not row:
            conn.close()
            raise ValueError("Company not found")
        old_cap = int(row["default_capacity"] or 43)
        if mismatch_tolerance is not None:
            conn.execute(
                "UPDATE companies SET default_capacity = ?, mismatch_tolerance = ? WHERE id = ?",
                (cap, max(0, int(mismatch_tolerance)), company_id),
            )
        else:
            conn.execute("UPDATE companies SET default_capacity = ? WHERE id = ?", (cap, company_id))
        conn.commit()
        conn.close()
    db_log_venue_audit(company_id, actor_email, "set_capacity", old_cap, cap, reason or "Capacity updated", db_path=db_path)
    return db_get_venue_status(company_id, db_path=db_path)


def db_adjust_venue_counts(
    company_id: str,
    delta: int = 0,
    starting_count: Optional[int] = None,
    actor_email: str = "system",
    reason: str = "",
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    before = db_get_venue_status(company_id, db_path=db_path)
    net_gate = before["gate_in"] - before["gate_out"]
    if starting_count is not None:
        new_start = max(0, int(starting_count))
        action = "set_starting_count"
        old_v, new_v = before["starting_count"], new_start
    else:
        target_inside = max(0, before["inside"] + int(delta))
        new_start = target_inside - net_gate
        action = "manual_adjust"
        old_v, new_v = before["inside"], target_inside

    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute(
            "UPDATE companies SET starting_count = ?, hall_baseline_latched = 1 WHERE id = ?",
            (new_start, company_id),
        )
        conn.commit()
        conn.close()

    db_log_venue_audit(company_id, actor_email, action, old_v, new_v, reason or f"delta={delta}", db_path=db_path)
    return db_get_venue_status(company_id, db_path=db_path)


def db_latch_hall_baseline(
    company_id: str,
    hall_count: int,
    actor_email: str = "hall-auto",
    reason: str = "Initial hall occupancy baseline",
    force: bool = False,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Seed starting_count from initial Hall headcount if not yet latched (or when forced)."""
    val = max(0, int(hall_count))
    updated = False
    old_val = 0
    with db_lock:
        conn = get_db_connection(db_path)
        row = conn.execute("SELECT starting_count, hall_baseline_latched FROM companies WHERE id = ?", (company_id,)).fetchone()
        if row and (force or int(row["hall_baseline_latched"] or 0) == 0):
            old_val = int(row["starting_count"] or 0)
            conn.execute(
                "UPDATE companies SET starting_count = ?, hall_baseline_latched = 1 WHERE id = ?",
                (val, company_id),
            )
            conn.commit()
            updated = True
        conn.close()
    if updated and old_val != val:
        db_log_venue_audit(company_id, actor_email, "hall_baseline_detected", old_val, val, reason, db_path=db_path)
    return db_get_venue_status(company_id, db_path=db_path)


def db_reset_venue_counts(
    company_id: str,
    actor_email: str = "system",
    reason: str = "Manual reset",
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    before = db_get_venue_status(company_id, db_path=db_path)
    with db_lock:
        conn = get_db_connection(db_path)
        conn.execute("UPDATE companies SET starting_count = 0, hall_baseline_latched = 1 WHERE id = ?", (company_id,))
        cams = conn.execute("SELECT id, latest_metrics_json FROM cameras WHERE company_id = ? AND role = 'gate'", (company_id,)).fetchall()
        for c in cams:
            try:
                m = json.loads(c["latest_metrics_json"] or "{}")
            except Exception:
                m = {}
            m["gate"] = {"in": 0, "out": 0, "inside": 0, "net": 0}
            conn.execute("UPDATE cameras SET latest_metrics_json = ? WHERE id = ?", (json.dumps(m), c["id"]))
        conn.commit()
        conn.close()
    db_log_venue_audit(company_id, actor_email, "reset_counts", before["inside"], 0, reason, db_path=db_path)
    return db_get_venue_status(company_id, db_path=db_path)


def db_resolve_alerts_by_type(
    company_id: str,
    alert_type: str,
    db_path: Optional[Path] = None,
) -> int:
    now = utc_now_iso()
    with db_lock:
        conn = get_db_connection(db_path)
        cur = conn.execute(
            """
            UPDATE alerts
            SET status = 'resolved', updated_at = ?
            WHERE company_id = ? AND alert_type = ? AND status != 'resolved'
            """,
            (now, company_id, alert_type),
        )
        conn.commit()
        n = cur.rowcount
        conn.close()
        return int(n)
