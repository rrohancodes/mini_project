"""Idempotent demo tenant seed script for CrowdWatch.

Ensures the `demo` organization (`demo@crowdwatch.ai` / `demo123`) has two ready-to-stream
simulated cameras (`Main Gate` from `demo_videos/gate.mp4` and `Main Hall` from
`demo_videos/hall.mp4`, falling back cleanly to `test.mp4`), and populates initial
alerts, occupancy samples, and Person Search embeddings cleanly via `prepare_demo`.
"""

from __future__ import annotations

import argparse

from core.config import DATA_DIR, resolve_demo_video_path
from core.db import db_list_alerts, init_db
from prepare_demo import ensure_demo_cameras, run_prepare_demo


def seed_demo(mock_mode: bool = True) -> None:
    init_db()
    cams = ensure_demo_cameras(company_id="demo", hall_capacity=12, force_demo_paths=True)
    print(f"[SEED] Gate camera ready: {cams['gate']['id']} ({resolve_demo_video_path('gate')[0].name})")
    print(f"[SEED] Hall camera ready: {cams['hall']['id']} ({resolve_demo_video_path('hall')[0].name})")

    if len(db_list_alerts("demo", limit=5)) == 0:
        out = run_prepare_demo(company_id="demo", mock_mode=mock_mode, reanalyze=False, hall_capacity=12)
        print(f"[SEED] Pre-warmed Stage 2 demo telemetry & Person Search crops in {out['elapsed_s']}s.")

    print(f"[SEED COMPLETE] DATA_DIR={DATA_DIR} | Demo login: demo@crowdwatch.ai / demo123")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--mock", action="store_true", help="Use mock detector during initial warm-up")
    args = p.parse_args()
    seed_demo(mock_mode=args.mock)
