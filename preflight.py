"""Pre-flight environment & readiness verification for CrowdWatch.

Usage:
  python preflight.py          # Real GPU/model readiness check (Google Colab T4)
  python preflight.py --mock   # CPU-only check (skips GPU/model weights)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List

import cv2

from core.config import (
    BASE_DIR,
    DATA_DIR,
    DEMO_MODE,
    DEMO_VIDEOS_DIR,
    HOST,
    PORT,
    resolve_demo_video_path,
)


@dataclass
class PreflightItem:
    idx: int
    name: str
    ok: bool
    detail: str


def _check_port_free(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1" if host == "0.0.0.0" else host, int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def run_preflight(mock_mode: bool = False, require_gt: bool = False) -> List[PreflightItem]:
    items: List[PreflightItem] = []

    # 1. GPU Check
    if mock_mode:
        items.append(PreflightItem(1, "GPU / CUDA runtime", True, "MOCK mode (GPU check skipped)"))
    else:
        try:
            import torch

            if torch.cuda.is_available():
                name = torch.cuda.get_device_name(0)
                vram = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
                items.append(PreflightItem(1, "GPU / CUDA runtime", True, f"{name} ({vram:.1f} GB VRAM)"))
            else:
                items.append(PreflightItem(1, "GPU / CUDA runtime", False, "torch installed but CUDA unavailable (CPU fallback only)"))
        except Exception as exc:
            items.append(PreflightItem(1, "GPU / CUDA runtime", False, f"PyTorch missing: {exc}"))

    # 2. Model Weights & ML Libraries (YOLO, MediaPipe, OpenCLIP, FAISS)
    if mock_mode:
        items.append(PreflightItem(2, "YOLO / MediaPipe / OpenCLIP / FAISS", True, "MOCK simulation engines active"))
    else:
        ml_errs: List[str] = []
        loaded: List[str] = []
        try:
            from ultralytics import YOLO
            model_live = os.environ.get("CROWDWATCH_LIVE_MODEL", "yolov8s.pt")
            YOLO(model_live)
            loaded.append(f"YOLO({model_live})")
        except Exception as exc:
            ml_errs.append(f"YOLO: {exc}")

        try:
            import mediapipe as mp
            _ = mp.solutions.pose
            loaded.append("MediaPipePose")
        except Exception as exc:
            ml_errs.append(f"MediaPipe: {exc}")

        try:
            import open_clip
            open_clip.create_model_and_transforms("ViT-B-32", pretrained="laion2b_s34b_b79k")
            loaded.append("OpenCLIP(ViT-B-32)")
        except Exception as exc:
            ml_errs.append(f"OpenCLIP: {exc}")

        try:
            import faiss  # noqa: F401
            loaded.append("FAISS")
        except Exception as exc:
            ml_errs.append(f"FAISS: {exc}")

        items.append(PreflightItem(
            2,
            "YOLO / MediaPipe / OpenCLIP / FAISS",
            len(ml_errs) == 0,
            ", ".join(loaded) if not ml_errs else f"loaded={loaded} errors={ml_errs}",
        ))

    # 3. DATA_DIR writable & Drive check
    writable = False
    try:
        probe = DATA_DIR / ".preflight_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        writable = True
    except Exception:
        writable = False
    on_drive = "/content/drive" in str(DATA_DIR).replace("\\", "/")
    items.append(PreflightItem(
        3,
        "DATA_DIR writable & persistence",
        writable,
        f"path={DATA_DIR} writable={writable} google_drive={on_drive}",
    ))

    # 4. FFmpeg availability
    ff_bin = shutil.which("ffmpeg")
    if not ff_bin:
        try:
            import imageio_ffmpeg
            ff_bin = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ff_bin = None
    items.append(PreflightItem(4, "FFmpeg H.264 encoder", bool(ff_bin), f"bin={ff_bin or 'missing'}"))

    # 5. Configured port free
    port_free = _check_port_free(HOST, PORT)
    items.append(PreflightItem(5, f"Server port {PORT} free", port_free, f"host={HOST} port={PORT} free={port_free}"))

    # 6. Demo videos readable
    vid_details: List[str] = []
    vids_ok = True
    for role in ("gate", "hall"):
        vp, is_fb = resolve_demo_video_path(role)
        cap = cv2.VideoCapture(str(vp))
        opened = cap.isOpened()
        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0) if opened else 0
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) if opened else 0.0
        cap.release()
        if not opened or frames <= 0:
            vids_ok = False
        vid_details.append(f"{role}={vp.name}({frames}f@{fps:.1f}fps,fb={is_fb})")
    test_mp4 = BASE_DIR / "test.mp4"
    if not test_mp4.exists():
        vids_ok = False
        vid_details.append("test.mp4=MISSING")
    items.append(PreflightItem(6, "Demo videos (gate/hall/test)", vids_ok, "; ".join(vid_details)))

    # 7. ground_truth.json check
    gt_file = DEMO_VIDEOS_DIR / "ground_truth.json"
    if gt_file.exists():
        try:
            gt = json.loads(gt_file.read_text(encoding="utf-8"))
            gt_ok = isinstance(gt, dict)
            detail = f"valid keys={list(gt.keys())[:6]}"
        except Exception as exc:
            gt_ok = False
            detail = f"invalid JSON: {exc}"
    else:
        gt_ok = not require_gt
        detail = "not present (optional; manual comparison available)"
    items.append(PreflightItem(7, "ground_truth.json", gt_ok, detail))

    # 8. Config & Demo Mode flag
    items.append(PreflightItem(
        8,
        "Environment & DEMO_MODE config",
        True,
        f"DEMO_MODE={DEMO_MODE} DEMO_VIDEOS_DIR={DEMO_VIDEOS_DIR}",
    ))
    return items


def print_table(items: List[PreflightItem], mock_mode: bool) -> int:
    print("\n" + "=" * 92)
    print(f"  CROWDWATCH PREFLIGHT CHECK ({'MOCK / CPU' if mock_mode else 'REAL GPU PIPELINE'})")
    print("=" * 92)
    print(f"  {'#':<3} {'Check':<36} {'Status':<8} {'Details'}")
    print("-" * 92)
    passed = 0
    for it in items:
        st = "PASS" if it.ok else "FAIL"
        if it.ok:
            passed += 1
        print(f"  {it.idx:<3} {it.name:<36} {st:<8} {it.detail}")
    print("-" * 92)
    print(f"  SUMMARY: {passed}/{len(items)} passed, {len(items) - passed} failed")
    print("=" * 92 + "\n")
    return 0 if passed == len(items) else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="CrowdWatch preflight environment check")
    p.add_argument("--mock", action="store_true", help="Skip GPU/ML weight checks")
    p.add_argument("--require-gt", action="store_true", help="Fail if demo_videos/ground_truth.json is absent")
    args = p.parse_args()
    raise SystemExit(print_table(run_preflight(mock_mode=args.mock, require_gt=args.require_gt), mock_mode=args.mock))
