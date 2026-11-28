"""Environment-aware storage paths and runtime settings for CrowdWatch.

Automatically persists SQLite, FAISS indices, snapshots, thumbnails, uploads,
and transcoded outputs under `/content/drive/MyDrive/crowd_data` when Google Drive
is mounted on Colab, or under `./data` locally (or `DATA_DIR` / `CROWD_DATA_DIR`).
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def resolve_data_dir() -> Path:
    env_dir = os.environ.get("DATA_DIR") or os.environ.get("CROWD_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    drive_mount = Path("/content/drive/MyDrive")
    if drive_mount.exists() and drive_mount.is_dir():
        return drive_mount / "crowd_data"
    return BASE_DIR / "data"


DATA_DIR = resolve_data_dir()
DB_PATH = DATA_DIR / "crowd.db"
UPLOADS_DIR = DATA_DIR / "uploads"
OUTPUTS_DIR = DATA_DIR / "outputs"
SNAPSHOTS_DIR = DATA_DIR / "snapshots"
THUMBNAILS_DIR = DATA_DIR / "thumbnails"
FAISS_DIR = DATA_DIR / "faiss"
STATIC_DIR = BASE_DIR / "static"

# Legacy directories kept readable for seamless migration from older server runs
LEGACY_OUTPUTS_DIR = BASE_DIR / "outputs"
LEGACY_UPLOADS_DIR = BASE_DIR / "uploads"

for _d in (DATA_DIR, UPLOADS_DIR, OUTPUTS_DIR, SNAPSHOTS_DIR, THUMBNAILS_DIR, FAISS_DIR, STATIC_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def get_jwt_secret() -> str:
    env_sec = os.environ.get("JWT_SECRET") or os.environ.get("CROWDWATCH_JWT_SECRET")
    if env_sec:
        return env_sec
    secret_file = DATA_DIR / ".jwt_secret"
    if secret_file.exists():
        try:
            txt = secret_file.read_text(encoding="utf-8").strip()
            if len(txt) >= 16:
                return txt
        except Exception:
            pass
    sec = secrets.token_urlsafe(48)
    try:
        secret_file.write_text(sec, encoding="utf-8")
    except Exception:
        pass
    return sec


JWT_SECRET = get_jwt_secret()
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.environ.get("JWT_EXPIRE_HOURS", "24"))
