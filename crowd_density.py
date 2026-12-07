"""CrowdWatch Core Computer-Vision Engine (`CrowdAnalyzer`).

Transforms monocular CCTV streams or uploaded video files into:
  - Per-camera ByteTrack pedestrian trajectories (isolated per analyzer instance)
  - Adaptive 2D Gaussian spatial crowd density topology & downsampled heatmap grids
  - Perspective-invariant pedestrian flow velocity in Body-Heights/sec (bh/s)
  - Debounced multi-condition anomaly alerts (HIGH DENSITY, CROWD STALLED, RUNNING, OVER CAPACITY)
  - Pluggable Gate line-crossing counter, MediaPipe Pose fall detector, and CLIP person indexer

Used by BOTH the live multi-camera WebSocket pipeline in `server.py` (with one shared
YOLO model protected by a GPU lock) and the batch video / CLI pipeline (`CrowdAnalyzer.process_video`).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from core.tracker import MultiObjectTracker

FONT = cv2.FONT_HERSHEY_SIMPLEX

LEVELS = [
    (0.33, "LOW", (0, 200, 0)),
    (0.66, "MEDIUM", (0, 215, 255)),
    (1.0, "HIGH", (0, 120, 255)),
    (float("inf"), "CRITICAL", (0, 0, 255)),
]


def risk_level(peak: float, sat: float) -> Tuple[str, Tuple[int, int, int]]:
    ratio = peak / max(sat, 1e-6)
    for limit, name, color in LEVELS:
        if ratio < limit:
            return name, color
    return "CRITICAL", (0, 0, 255)


def density_map(people: List[Tuple[float, float, float]], shape: Tuple[int, int], alpha: float, scale: int = 4) -> np.ndarray:
    """Compute perspective-adaptive 2D Gaussian spatial crowd density field.

    Each detected person (cx, cy, body_height) contributes a Gaussian kernel whose
    spread sigma = alpha * body_height automatically scales with camera perspective.
    """
    h, w = shape
    sh, sw = max(h // scale, 1), max(w // scale, 1)
    grid = np.zeros((sh, sw), np.float32)
    for cx, cy, bh in people:
        s = max(alpha * bh / scale, 1.0)
        r = int(3 * s)
        gx, gy = cx / scale, cy / scale
        x0, x1 = max(int(gx) - r, 0), min(int(gx) + r + 1, sw)
        y0, y1 = max(int(gy) - r, 0), min(int(gy) + r + 1, sh)
        if x0 >= x1 or y0 >= y1:
            continue
        xs = np.arange(x0, x1) - gx
        ys = np.arange(y0, y1) - gy
        grid[y0:y1, x0:x1] += np.exp(-(xs[None, :] ** 2 + ys[:, None] ** 2) / (2 * s * s))
    return cv2.resize(grid, (w, h), interpolation=cv2.INTER_LINEAR)


def downsample_grid(density: np.ndarray, sat: float, grid_w: int = 32, grid_h: int = 18) -> List[List[float]]:
    """Return a compact 18x32 normalized density grid (0..1+) for WebSocket live overlay rendering."""
    if density is None or density.size == 0:
        return []
    small = cv2.resize(density, (grid_w, grid_h), interpolation=cv2.INTER_AREA)
    norm = np.round(np.clip(small / max(sat, 1e-6), 0.0, 2.0), 3)
    return norm.tolist()


def overlay_heatmap(frame: np.ndarray, density: np.ndarray, sat: float, alpha: float = 0.55) -> np.ndarray:
    norm = np.clip(density / max(sat, 1e-6), 0, 1)
    color = cv2.applyColorMap((norm * 255).astype(np.uint8), cv2.COLORMAP_JET)
    blended = cv2.addWeighted(frame, 1 - alpha, color, alpha, 0)
    mask = (norm > 0.08)[..., None]
    return np.where(mask, blended, frame)


def draw_hud(
    frame: np.ndarray,
    count: int,
    total: int,
    peak: float,
    fps: float,
    sat: float,
    k: float,
    med_speed: Optional[float],
    capacity: Optional[int] = None,
    gate_stats: Optional[Dict[str, int]] = None,
) -> None:
    name, color = risk_level(peak, sat)
    t = max(int(k), 1)
    speed_text = "--" if med_speed is None else f"{med_speed:.2f} bh/s"

    # 1. Main Telemetry HUD Card (Top-Left)
    card_w = int(350 * k)
    card_h = int((185 if gate_stats else 160) * k)
    cv2.rectangle(frame, (int(10 * k), int(10 * k)), (int(10 * k) + card_w, int(10 * k) + card_h), (0, 0, 0), -1)
    cv2.rectangle(frame, (int(10 * k), int(10 * k)), (int(10 * k) + card_w, int(10 * k) + card_h), color, t + 1)
    cap_txt = f"/{capacity}" if capacity is not None else ""
    lines = [
        (f"PEOPLE IN SCREEN: {count}{cap_txt}", 0.68, (0, 255, 255), 2),
        (f"Cumulative IDs seen: {total}", 0.52, (200, 200, 200), 1),
        (f"Peak density: {peak:.1f}", 0.52, (200, 200, 200), 1),
        (f"Median speed: {speed_text}", 0.52, (200, 200, 200), 1),
        (f"Risk level: {name}", 0.65, color, 2),
    ]
    if gate_stats:
        lines.append((f"Gate IN:{gate_stats.get('in',0)} OUT:{gate_stats.get('out',0)} NET:{gate_stats.get('inside',0)}", 0.52, (29, 107, 242), 1))

    y = 38
    for text, size, col, th in lines:
        cv2.putText(frame, text, (int(20 * k), int(y * k)), FONT, size * k, col, th * t)
        y += 24

    # 2. Prominent Live Headcount Banner (Top-Right)
    w = frame.shape[1]
    banner_txt = f"CURRENT IN SCREEN: {count} PEOPLE"
    (btw, bth), _ = cv2.getTextSize(banner_txt, FONT, 0.75 * k, 2 * t)
    bx2 = w - int(20 * k)
    bx1 = bx2 - btw - int(30 * k)
    by1 = int(10 * k)
    by2 = by1 + bth + int(20 * k)

    cv2.rectangle(frame, (bx1, by1), (bx2, by2), (20, 16, 14), -1)
    cv2.rectangle(frame, (bx1, by1), (bx2, by2), (0, 255, 255), max(t, 1))
    cv2.putText(frame, banner_txt, (bx1 + int(15 * k), by2 - int(8 * k)), FONT, 0.75 * k, (0, 255, 255), 2 * t)

    # 3. FPS display right below live banner
    fps_text = f"{fps:.1f} FPS"
    (ftw, _), _ = cv2.getTextSize(fps_text, FONT, 0.55 * k, t)
    cv2.putText(frame, fps_text, (bx2 - ftw, by2 + int(20 * k)), FONT, 0.55 * k, (220, 220, 220), t)


def draw_alerts(frame: np.ndarray, active: List[str], k: float, blink: bool) -> None:
    if not active:
        return
    h, w = frame.shape[:2]
    t = max(int(k), 1)
    if blink:
        cv2.rectangle(frame, (0, 0), (w - 1, h - 1), (0, 0, 255), 6 * t)
    bar = int(44 * k)
    cv2.rectangle(frame, (0, h - bar), (w, h), (0, 0, 160), -1)
    cv2.putText(frame, "ALERT: " + " | ".join(active), (int(20 * k), h - int(14 * k)), FONT, 0.8 * k, (255, 255, 255), 2 * t)


def draw_capacity_breach(frame: np.ndarray, count: int, capacity: int, k: float) -> None:
    if capacity <= 0 or count < capacity:
        return
    h, w = frame.shape[:2]
    t = max(int(k), 1)
    cv2.rectangle(frame, (0, 0), (w - 1, h - 1), (0, 0, 255), 12 * t)

    font_scale = 1.4 * k
    text = f"CAPACITY EXCEEDED  {count}/{capacity}"
    (tw, th), _ = cv2.getTextSize(text, FONT, font_scale, 4 * t)
    if tw > w - 40:
        font_scale = 1.0 * k
        (tw, th), _ = cv2.getTextSize(text, FONT, font_scale, 4 * t)
    if tw > w - 40:
        font_scale = 0.8 * k
        (tw, th), _ = cv2.getTextSize(text, FONT, font_scale, 4 * t)

    x = max((w - tw) // 2, 10)
    y = min(max(h // 2, th + 40), h - 30)
    x2 = min(x + tw + 20, w - 5)
    y2 = min(y + 20, h - 5)

    cv2.rectangle(frame, (max(x - 20, 0), max(y - th - 20, 0)), (x2, y2), (0, 0, 160), -1)
    cv2.putText(frame, text, (x, y), FONT, font_scale, (255, 255, 255), 4 * t)


def track_speed(trail: deque, fps: float, gap: int = 5) -> Optional[float]:
    if len(trail) <= gap:
        return None
    p_now = trail[-1]
    p_old = trail[-1 - gap]
    d = math.dist(p_now, p_old)
    return d * fps / max(gap, 1)


class Alert:
    """Rolling-streak debounce state machine preventing transient false-positive alarms."""

    def __init__(self, name: str, frames: float) -> None:
        self.name = name
        self.frames = max(int(frames), 1)
        self.on = False
        self.streak = 0

    def update(self, cond: bool) -> bool:
        if cond == self.on:
            self.streak = 0
            return False
        self.streak += 1
        if self.streak >= self.frames:
            self.on = cond
            self.streak = 0
            return True
        return False


def ensure_lapx_installed() -> None:
    """Ensure tracking solver dependency is present when YOLO tracking libraries run."""
    try:
        import lapx  # noqa: F401
    except ImportError:
        try:
            import lap  # noqa: F401
        except ImportError:
            try:
                import subprocess
                import sys

                print("[AI INIT] Installing missing ByteTrack solver 'lapx'...")
                subprocess.run([sys.executable, "-m", "pip", "install", "-q", "lapx"], check=False)
            except Exception:
                pass


class SharedYOLODetector:
    """Process-wide shared YOLOv8 model registry with a GPU execution lock and OOM fallback.

    Loading a single YOLO model instance avoids exhausting Google Colab T4 VRAM when
    monitoring 2+ cameras concurrently. Each camera supplies its own frame and receives
    raw person detections; tracking runs independently inside each CrowdAnalyzer.
    """

    _models: Dict[str, Any] = {}
    _registry_lock = threading.Lock()
    _infer_lock = threading.Lock()

    @classmethod
    def get_model(cls, model_name: str = "yolov8m.pt") -> Any:
        with cls._registry_lock:
            if model_name not in cls._models:
                ensure_lapx_installed()
                from ultralytics import YOLO

                cls._models[model_name] = YOLO(model_name)
            return cls._models[model_name]

    @classmethod
    def predict_persons(
        cls,
        frame: np.ndarray,
        model_name: str = "yolov8m.pt",
        conf: float = 0.15,
        imgsz: int = 640,
    ) -> Tuple[np.ndarray, bool]:
        """Run thread-safe person (class 0) detection on a single BGR frame.

        Returns `(detections_nx5, oom_recovered)` where `detections_nx5` is float32
        `[[x1, y1, x2, y2, conf], ...]`. On CUDA OOM, clears cache and retries at half imgsz.
        """
        model = cls.get_model(model_name)
        with cls._infer_lock:
            for attempt_imgsz in (int(imgsz), max(320, int(imgsz) // 2)):
                try:
                    res = model.predict(
                        frame,
                        classes=[0],
                        conf=float(conf),
                        imgsz=attempt_imgsz,
                        verbose=False,
                    )[0]
                    boxes = res.boxes
                    if boxes is None or len(boxes) == 0:
                        return np.zeros((0, 5), dtype=np.float32), attempt_imgsz != int(imgsz)
                    xyxy = boxes.xyxy.cpu().numpy()
                    confs = boxes.conf.cpu().numpy().reshape(-1, 1)
                    dets = np.hstack([xyxy, confs]).astype(np.float32)
                    return dets, attempt_imgsz != int(imgsz)
                except RuntimeError as exc:
                    if "out of memory" in str(exc).lower():
                        try:
                            import torch

                            if torch.cuda.is_available():
                                torch.cuda.empty_cache()
                        except Exception:
                            pass
                        if attempt_imgsz > 320:
                            continue
                        return np.zeros((0, 5), dtype=np.float32), True
                    raise
        return np.zeros((0, 5), dtype=np.float32), True


def mock_detect_people(
    frame_shape: Tuple[int, int],
    frame_no: int,
    role: str = "hall",
    seed: int = 42,
) -> np.ndarray:
    """Generate realistic smooth moving bounding boxes for `--mock` mode (CPU / zero-GPU demo).

    For `gate` role, simulates pedestrians walking back and forth across a central horizontal/vertical
    threshold so IN/OUT counts advance realistically. For `hall` role, simulates dense crowd clusters.
    """
    h, w = frame_shape
    dets: List[List[float]] = []
    rng_shift = (seed % 17) * 0.37

    if role == "gate":
        # 6 synthetic pedestrians weaving across the mid-frame counting line
        n_peds = 6
        for i in range(n_peds):
            phase = frame_no * 0.045 + i * 1.15 + rng_shift
            x_frac = 0.14 + 0.14 * i + 0.03 * math.sin(phase * 0.7)
            # Every other pedestrian walks top->bottom vs oscillating across center
            y_frac = 0.5 + 0.32 * math.sin(phase + i * 0.9)
            bh = max(int(h * 0.28), 60)
            bw = max(int(bh * 0.38), 26)
            cx = max(bw // 2, min(int(x_frac * w), w - bw // 2))
            cy = max(bh // 2, min(int(y_frac * h), h - bh // 2))
            dets.append([cx - bw / 2, cy - bh / 2, cx + bw / 2, cy + bh / 2, 0.88])
    else:
        # 12..18 hall occupants clustering with periodic compression surge
        surge = 0.5 + 0.5 * math.sin(frame_no * 0.05 + rng_shift)
        n_peds = int(10 + 8 * surge)
        for i in range(n_peds):
            angle = frame_no * 0.025 + i * 0.75 + rng_shift
            # Pull toward central bottleneck during peak surge
            spread_x = 0.34 - 0.16 * surge
            spread_y = 0.28 - 0.12 * surge
            cx = int(w * (0.5 + spread_x * math.cos(angle + i * 0.4)))
            cy = int(h * (0.52 + spread_y * math.sin(angle * 1.2 + i)))
            bh = max(int(h * (0.19 + 0.03 * math.sin(i))), 48)
            bw = max(int(bh * 0.38), 22)
            x1 = max(0, min(cx - bw // 2, w - bw))
            y1 = max(0, min(cy - bh // 2, h - bh))
            # Make track 0 simulate a sustained ~2.8s horizontal fall posture in hall mock
            if i == 0 and (frame_no % 220) in range(65, 145):
                dets.append([x1, cy + bh * 0.14, min(x1 + bh, w - 2), min(cy + bh * 0.46, h - 2), 0.84])
            else:
                dets.append([x1, y1, x1 + bw, y1 + bh, 0.86])

    return np.asarray(dets, dtype=np.float32) if dets else np.zeros((0, 5), dtype=np.float32)


class CrowdAnalyzer:
    """Reusable per-camera / per-video crowd analytics processor.

    Encapsulates:
      - Isolated per-stream `MultiObjectTracker` (prevents track ID collisions across cameras)
      - Spatial Gaussian density mapping & smoothed EMA peak tracking
      - Perspective-normalized pedestrian speed (`bh/s`) & stalled/running detection
      - Debounced multi-condition alert state machine + 80%/100% capacity warnings
      - Optional `gate_counter`, `fall_detector`, and `person_indexer` sub-modules
    """

    def __init__(
        self,
        *,
        camera_id: str = "default",
        company_id: str = "demo",
        role: str = "hall",
        model_name: str = "yolov8m.pt",
        conf: float = 0.15,
        imgsz: int = 1280,
        alpha: float = 0.35,
        sat: float = 4.0,
        trail_len: int = 30,
        gap: int = 8,
        anchor: str = "center",
        speed_unit: str = "bh",
        density_alert: float = 0.66,
        hot: float = 0.5,
        min_hot: int = 4,
        stall: float = 0.15,
        run_speed: float = 1.5,
        alert_secs: float = 1.0,
        capacity: int = 500,
        src_fps: float = 25.0,
        trails: bool = False,
        mock_mode: bool = False,
        gate_counter: Optional[Any] = None,
        fall_detector: Optional[Any] = None,
        person_indexer: Optional[Any] = None,
        detector_fn: Optional[Callable[[np.ndarray], np.ndarray]] = None,
    ) -> None:
        self.camera_id = camera_id
        self.company_id = company_id
        self.role = role or "hall"
        self.model_name = model_name
        self.conf = float(conf)
        self.imgsz = int(imgsz)
        self.alpha = float(alpha)
        self.sat = float(sat)
        self.trail_len = int(trail_len)
        self.gap = int(gap)
        self.anchor = anchor
        self.speed_unit = speed_unit
        self.density_alert = float(density_alert)
        self.hot = float(hot)
        self.min_hot = int(min_hot)
        self.stall = float(stall)
        self.run_speed = float(run_speed)
        self.alert_secs = float(alert_secs)
        self.capacity = int(capacity)
        self.src_fps = max(float(src_fps or 25.0), 1.0)
        self.trails = bool(trails)
        self.mock_mode = bool(mock_mode)

        self.gate_counter = gate_counter
        self.fall_detector = fall_detector
        self.person_indexer = person_indexer
        self.detector_fn = detector_fn

        self.tracker = MultiObjectTracker(
            high_thresh=max(self.conf, 0.28),
            low_thresh=0.10,
            iou_thresh=0.22 if self.role == "gate" else 0.25,
            max_lost=max(int(self.src_fps * 1.2), 20),
        )
        self.history: Dict[int, deque] = defaultdict(lambda: deque(maxlen=max(self.trail_len, self.gap + 2)))
        self.last_seen: Dict[int, int] = {}
        self.seen_ids = set()

        self.frame_no = 0
        self.fps = 0.0
        self.peak_s = 0.0
        self.persist = max(self.alert_secs * self.src_fps, 1.0)
        self.alerts: Dict[str, Alert] = {
            name: Alert(name, self.persist)
            for name in ("HIGH DENSITY", "CROWD STALLED", "RUNNING", "OVER CAPACITY", "CAPACITY WARNING")
        }

        self.events: List[Tuple[Any, ...]] = []
        self.cap_breach_events: List[Tuple[Any, ...]] = []
        self.below_capacity_count = 0
        self.max_people_count = 0
        self.max_peak_s = 0.0
        self.all_median_speeds: List[float] = []
        self.highest_risk_rank = 0
        self.highest_risk_name = "LOW"
        self.risk_rank_map = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
        self.timeline: List[Dict[str, Any]] = []

    def process_frame(
        self,
        frame: np.ndarray,
        *,
        timestamp_s: Optional[float] = None,
        detections_override: Optional[np.ndarray] = None,
        pre_tracked: Optional[List[Tuple[int, int, int, int, int, float]]] = None,
        draw: bool = False,
        include_grid: bool = True,
    ) -> Dict[str, Any]:
        """Run full analytics on one BGR frame and return structured telemetry dict."""
        t0 = time.time()
        h, w = frame.shape[:2]
        self.frame_no += 1
        t_sec = round(timestamp_s if timestamp_s is not None else (self.frame_no / self.src_fps), 2)
        oom_recovered = False

        # 1. Obtain tracked person boxes [(x1, y1, x2, y2, tid, conf), ...]
        if pre_tracked is not None:
            tracked_boxes = [
                (int(x1), int(y1), int(x2), int(y2), int(tid), float(sc))
                for x1, y1, x2, y2, tid, sc in pre_tracked
            ]
        else:
            if detections_override is not None:
                dets = np.asarray(detections_override, dtype=np.float32)
            elif self.detector_fn is not None:
                dets = np.asarray(self.detector_fn(frame), dtype=np.float32)
            elif self.mock_mode:
                dets = mock_detect_people((h, w), self.frame_no, role=self.role, seed=sum(ord(c) for c in str(self.camera_id)))
            else:
                dets, oom_recovered = SharedYOLODetector.predict_persons(
                    frame,
                    model_name=self.model_name,
                    conf=self.conf,
                    imgsz=self.imgsz,
                )
            tracked_boxes = self.tracker.update(dets)

        people: List[Tuple[float, float, float]] = []
        boxes_clean: List[Tuple[int, int, int, int, Optional[int], float]] = []
        for x1, y1, x2, y2, tid, score in tracked_boxes:
            x1_c, y1_c = max(0, min(int(x1), w - 1)), max(0, min(int(y1), h - 1))
            x2_c, y2_c = max(x1_c + 1, min(int(x2), w)), max(y1_c + 1, min(int(y2), h))
            cx = (x1_c + x2_c) / 2.0
            cy = float(y2_c) if self.anchor == "foot" else (y1_c + y2_c) / 2.0
            bh = float(max(y2_c - y1_c, 1))
            people.append((cx, cy, bh))
            boxes_clean.append((x1_c, y1_c, x2_c, y2_c, tid, float(score)))
            if tid is not None:
                self.history[tid].append((int(cx), int(cy)))
                self.last_seen[tid] = self.frame_no
                self.seen_ids.add(tid)

        for tid in [i for i, f in self.last_seen.items() if self.frame_no - f > 60]:
            self.history.pop(tid, None)
            self.last_seen.pop(tid, None)

        # 2. Compute spatial density topology & smoothed peak
        density = density_map(people, (h, w), self.alpha)
        peak = float(density.max()) if people else 0.0
        self.peak_s = peak if self.frame_no == 1 else 0.8 * self.peak_s + 0.2 * peak
        density_grid = downsample_grid(density, self.sat, 32, 18) if include_grid else None

        if len(people) > self.max_people_count:
            self.max_people_count = len(people)
        if self.peak_s > self.max_peak_s:
            self.max_peak_s = self.peak_s

        current_risk_name, _ = risk_level(self.peak_s, self.sat)
        if self.risk_rank_map.get(current_risk_name, 0) > self.highest_risk_rank:
            self.highest_risk_rank = self.risk_rank_map[current_risk_name]
            self.highest_risk_name = current_risk_name

        # 3. Compute speeds and assemble JSON-ready box payloads
        out = overlay_heatmap(frame, density, self.sat) if draw else None
        k = max(w / 960.0, 1.0)
        t_thick = max(int(k), 1)

        speeds: List[float] = []
        hot_speeds: List[float] = []
        box_payloads: List[Dict[str, Any]] = []

        for i, (x1, y1, x2, y2, tid, score) in enumerate(boxes_clean):
            cx, cy, bh = people[i]
            spd = None
            speed_px = None
            in_hot = False
            if tid is not None:
                speed_px = track_speed(self.history[tid], self.src_fps, self.gap)
                if speed_px is not None:
                    spd = speed_px / max(bh, 1.0)
                    gx = min(max(int(cx), 0), w - 1)
                    gy = min(max(int(cy), 0), h - 1)
                    speeds.append(spd)
                    if density[gy, gx] >= self.hot * self.sat:
                        in_hot = True
                        hot_speeds.append(spd)

            box_payloads.append({
                "id": tid,
                "bbox": [x1, y1, x2, y2],
                "norm_bbox": [round(x1 / w, 4), round(y1 / h, 4), round(x2 / w, 4), round(y2 / h, 4)],
                "conf": round(score, 2),
                "speed_bh": round(spd, 2) if spd is not None else None,
                "in_hotspot": in_hot,
                "falling": False,
            })

            if draw and out is not None:
                cv2.rectangle(out, (x1, y1), (x2, y2), (255, 255, 255), t_thick)
                if tid is not None and spd is not None:
                    spd_str = f"{spd:.1f}bh" if self.speed_unit == "bh" else f"{speed_px:.0f}px"
                    label = f"#{i+1} ID:{tid} ({spd_str})"
                elif tid is not None:
                    label = f"#{i+1} ID:{tid}"
                else:
                    label = f"#{i+1}"
                cv2.putText(out, label, (x1, max(y1 - 5, int(14 * k))), FONT, 0.45 * k, (0, 255, 255), t_thick)

        med = statistics.median(speeds) if len(speeds) >= 3 else None
        if med is not None:
            self.all_median_speeds.append(med)
        hot_med = statistics.median(hot_speeds) if len(hot_speeds) >= self.min_hot else None

        # 4. Optional Gate Line Counting (evaluated on bottom-center foot point)
        gate_stats = None
        gate_trails: Dict[int, List[Tuple[float, float]]] = {}
        if self.gate_counter is not None:
            norm_tracks = [
                (b["id"], (b["norm_bbox"][0] + b["norm_bbox"][2]) * 0.5, b["norm_bbox"][3])
                for b in box_payloads
                if b["id"] is not None
            ]
            bboxes_by_id = {b["id"]: b["bbox"] for b in box_payloads if b["id"] is not None}
            gate_stats = self.gate_counter.update(
                norm_tracks,
                self.frame_no,
                timestamp_s=t_sec,
                frame_bgr=frame,
                bboxes_by_id=bboxes_by_id,
            )
            gate_trails = self.gate_counter.get_trails()
            if draw and out is not None and hasattr(self.gate_counter, "draw_on_frame"):
                self.gate_counter.draw_on_frame(out)

        # 5. Optional Fall Detection
        pose_keypoints: List[Dict[str, Any]] = []
        fall_events_now: List[Dict[str, Any]] = []
        if self.fall_detector is not None:
            fall_res = self.fall_detector.update(
                frame=frame,
                boxes=box_payloads,
                frame_no=self.frame_no,
                fps=self.src_fps,
                timestamp_s=t_sec,
            )
            pose_keypoints = fall_res.get("keypoints", [])
            falling_ids = set(fall_res.get("falling_ids", []))
            for b in box_payloads:
                if b["id"] in falling_ids:
                    b["falling"] = True
                    if draw and out is not None:
                        x1, y1, x2, y2 = b["bbox"]
                        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 255), t_thick + 2)
                        cv2.putText(out, f"FALL ID:{b['id']}", (x1, max(y1 - 18, int(20 * k))), FONT, 0.6 * k, (0, 0, 255), t_thick + 1)
            fall_events_now = fall_res.get("triggered_events", [])

        # 6. Optional CLIP Person Indexing (~1 crop/sec/track)
        if self.person_indexer is not None:
            self.person_indexer.maybe_index(
                frame=frame,
                boxes=box_payloads,
                frame_no=self.frame_no,
                fps=self.src_fps,
                timestamp_s=t_sec,
                camera_id=self.camera_id,
                company_id=self.company_id,
            )

        # 7. Alert State Machine Evaluation
        current_count = len(people)
        over_capacity = self.capacity > 0 and current_count >= self.capacity
        warn_capacity = self.capacity > 0 and (current_count >= math.ceil(0.8 * self.capacity)) and not over_capacity

        if over_capacity:
            self.below_capacity_count = 0
        else:
            self.below_capacity_count += 1

        triggered_events: List[Dict[str, Any]] = []
        conds = {
            "HIGH DENSITY": self.peak_s >= self.density_alert * self.sat,
            "CROWD STALLED": hot_med is not None and hot_med < self.stall,
            "RUNNING": med is not None and med > self.run_speed,
        }
        for name, cond in conds.items():
            a = self.alerts[name]
            if a.update(cond):
                state = "START" if a.on else "END"
                self.events.append((t_sec, name, state, round(self.peak_s, 2), len(hot_speeds), None if med is None else round(med, 2)))
                triggered_events.append({
                    "time_s": t_sec,
                    "alert": name,
                    "state": state,
                    "severity": "critical" if (name == "HIGH DENSITY" and self.peak_s >= self.sat) else "warning",
                    "peak_density": round(self.peak_s, 2),
                    "hotspot_people": len(hot_speeds),
                    "median_speed_bh": None if med is None else round(med, 2),
                })

        # 80% Hall capacity early warning (debounced)
        warn_alert = self.alerts["CAPACITY WARNING"]
        if self.role == "hall" and warn_alert.update(warn_capacity):
            state = "START" if warn_alert.on else "END"
            triggered_events.append({
                "time_s": t_sec,
                "alert": f"CAPACITY 80% WARNING ({current_count}/{self.capacity})",
                "state": state,
                "severity": "warning",
                "peak_density": round(self.peak_s, 2),
                "hotspot_people": current_count,
                "median_speed_bh": None if med is None else round(med, 2),
            })

        # 100% Over capacity critical breach
        cap_alert = self.alerts["OVER CAPACITY"]
        if over_capacity and not cap_alert.on:
            cap_alert.on = True
            cap_alert.streak = 0
            over_by = current_count - self.capacity
            detail = f"limit exceeded by {over_by}" if over_by > 0 else "100% capacity reached"
            msg = f"OVER CAPACITY: {current_count}/{self.capacity} ({detail})"
            self.events.append((t_sec, "OVER CAPACITY", "START", round(self.peak_s, 2), current_count, None if med is None else round(med, 2)))
            self.cap_breach_events.append((t_sec, msg, "START", current_count, self.capacity))
            triggered_events.append({
                "time_s": t_sec,
                "alert": msg,
                "state": "START",
                "severity": "critical",
                "peak_density": round(self.peak_s, 2),
                "hotspot_people": current_count,
                "median_speed_bh": None if med is None else round(med, 2),
            })
        elif cap_alert.on and self.below_capacity_count >= max(int(1.0 * self.src_fps), 5):
            cap_alert.on = False
            cap_alert.streak = 0
            msg = f"OVER CAPACITY cleared (now {current_count}/{self.capacity})"
            self.events.append((t_sec, "OVER CAPACITY", "END", round(self.peak_s, 2), current_count, None if med is None else round(med, 2)))
            self.cap_breach_events.append((t_sec, msg, "END", current_count, self.capacity))
            triggered_events.append({
                "time_s": t_sec,
                "alert": msg,
                "state": "END",
                "severity": "info",
                "peak_density": round(self.peak_s, 2),
                "hotspot_people": current_count,
                "median_speed_bh": None if med is None else round(med, 2),
            })

        for fev in fall_events_now:
            self.events.append((t_sec, fev["alert"], fev["state"], round(self.peak_s, 2), current_count, None if med is None else round(med, 2)))
            triggered_events.append(fev)

        if over_capacity:
            self.highest_risk_name = "CRITICAL"
            self.highest_risk_rank = 4

        dt = max(time.time() - t0, 1e-4)
        self.fps = 0.9 * self.fps + 0.1 / dt if self.fps else min(1.0 / dt, 120.0)

        active = [n for n, a in self.alerts.items() if a.on]
        if any(b["falling"] for b in box_payloads):
            active.append("FALL DETECTED")

        if draw and out is not None:
            for trail in self.history.values() if self.trails else []:
                if len(trail) > 1:
                    cv2.polylines(out, [np.array(trail, np.int32)], False, (255, 255, 0), t_thick)
            blink_period = max(int(self.src_fps / 2), 1)
            draw_hud(out, current_count, len(self.seen_ids), self.peak_s, self.fps, self.sat, k, med, self.capacity, gate_stats)
            draw_alerts(out, active, k, (self.frame_no // blink_period) % 2 == 0)
            draw_capacity_breach(out, current_count, self.capacity, k)

        self.timeline.append({
            "t": t_sec,
            "c": current_count,
            "peak": round(self.peak_s, 2),
            "spd": round(med, 2) if med is not None else None,
        })

        occ_ratio = round(current_count / max(self.capacity, 1), 3) if self.capacity > 0 else 0.0
        eff_risk = "CRITICAL" if over_capacity or any(b["falling"] for b in box_payloads) else current_risk_name

        return {
            "camera_id": self.camera_id,
            "role": self.role,
            "frame_no": self.frame_no,
            "timestamp_s": t_sec,
            "count": current_count,
            "total_ids": len(self.seen_ids),
            "max_people": self.max_people_count,
            "capacity": self.capacity,
            "occupancy_ratio": occ_ratio,
            "peak_density": round(self.peak_s, 2),
            "risk_level": eff_risk,
            "median_speed": round(med, 2) if med is not None else None,
            "fps": round(self.fps, 1),
            "boxes": box_payloads,
            "pose_keypoints": pose_keypoints,
            "density_grid": density_grid,
            "gate": gate_stats,
            "gate_trails": gate_trails,
            "active_alerts": active,
            "triggered_events": triggered_events,
            "oom_recovered": oom_recovered,
            "annotated_frame": out,
        }

    def get_summary(self) -> Dict[str, Any]:
        """Return end-of-video aggregated metrics compatible with Phase 2/3 summary schema."""
        overall_med_speed = float(round(statistics.median(self.all_median_speeds), 2)) if self.all_median_speeds else None
        final_risk = "CRITICAL" if (self.capacity > 0 and self.max_people_count >= self.capacity) else str(self.highest_risk_name)
        summary: Dict[str, Any] = {
            "max_people": int(self.max_people_count),
            "peak_density": float(round(self.max_peak_s, 2)),
            "median_speed": overall_med_speed,
            "risk_level": final_risk,
            "total_ids": int(len(self.seen_ids)),
            "capacity": int(self.capacity),
            "density_alert": float(self.density_alert),
            "timeline": self.timeline,
        }
        if self.gate_counter is not None:
            summary["gate"] = self.gate_counter.get_counts()
        return summary

    def process_video(
        self,
        source: str,
        out_path: str = "crowd_output.mp4",
        alert_log: str = "alerts.csv",
        capacity_log: str = "capacity_alerts.csv",
        progress_file: Optional[str] = None,
        summary_file: Optional[str] = None,
        no_show: bool = True,
        draw_video: bool = True,
        include_grid: bool = False,
        on_frame: Optional[Callable[[np.ndarray, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Run full video pipeline over a file/camera source and export artifacts."""
        src: Any = int(source) if str(source).isdigit() else str(source)
        cap = cv2.VideoCapture(src)
        if not cap.isOpened():
            raise SystemExit(f"Cannot open source: {source}")

        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        self.src_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        self.persist = max(self.alert_secs * self.src_fps, 1.0)
        self.alerts = {name: Alert(name, self.persist) for name in self.alerts}

        writer = cv2.VideoWriter(out_path, cv2.VideoWriter_fourcc(*"mp4v"), self.src_fps, (w, h)) if draw_video and out_path else None
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0

        try:
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                res = self.process_frame(frame, draw=draw_video, include_grid=include_grid)
                if on_frame is not None:
                    on_frame(frame, res)
                out_frame = res["annotated_frame"]

                if progress_file and (self.frame_no % 10 == 0 or self.frame_no == 1):
                    try:
                        with open(progress_file, "w") as pf:
                            json.dump({"frame": self.frame_no, "total": total_frames, "fps": res["fps"]}, pf)
                    except Exception:
                        pass

                if writer is not None and out_frame is not None:
                    writer.write(out_frame)
                if not no_show and out_frame is not None:
                    cv2.imshow("CrowdWatch Density", out_frame)
                    if cv2.waitKey(1) & 0xFF == ord("q"):
                        break
        finally:
            cap.release()
            if writer is not None:
                writer.release()
            if not no_show:
                cv2.destroyAllWindows()

        with open(alert_log, "w", newline="") as f:
            wr = csv.writer(f)
            wr.writerow(["time_s", "alert", "state", "peak_density", "hotspot_people", "median_speed_bh"])
            wr.writerows(self.events)
        print(f"Saved: {out_path}")
        print(f"Alert events: {len(self.events)} -> {alert_log}")

        with open(capacity_log, "w", newline="") as f:
            wr = csv.writer(f)
            wr.writerow(["time_s", "event", "state", "people_count", "capacity"])
            wr.writerows(self.cap_breach_events)
        print(f"Capacity log: {capacity_log}")

        if progress_file:
            try:
                with open(progress_file, "w") as pf:
                    json.dump({"frame": self.frame_no, "total": total_frames or self.frame_no, "fps": round(self.fps, 1)}, pf)
            except Exception:
                pass

        summary_data = self.get_summary()
        if summary_file:
            with open(summary_file, "w") as sf:
                json.dump(summary_data, sf, indent=2)
            print(f"Summary saved: {summary_file}")
        return summary_data


def main() -> None:
    p = argparse.ArgumentParser(description="CrowdWatch / Neural Topology Mapping CLI")
    p.add_argument("--source", default="0")
    p.add_argument("--model", default="yolov8m.pt")
    p.add_argument("--out", default="crowd_output.mp4")
    p.add_argument("--conf", type=float, default=0.15)
    p.add_argument("--imgsz", type=int, default=1280)
    p.add_argument("--alpha", type=float, default=0.35)
    p.add_argument("--sat", type=float, default=4.0)
    p.add_argument("--trail", type=int, default=30)
    p.add_argument("--gap", type=int, default=8)
    p.add_argument("--anchor", choices=["center", "foot"], default="center")
    p.add_argument("--speed-unit", choices=["bh", "px"], default="bh")
    p.add_argument("--density-alert", type=float, default=0.66)
    p.add_argument("--hot", type=float, default=0.5)
    p.add_argument("--min-hot", type=int, default=4)
    p.add_argument("--stall", type=float, default=0.15)
    p.add_argument("--run", type=float, default=1.5)
    p.add_argument("--alert-secs", type=float, default=1.0)
    p.add_argument("--alert-log", default="alerts.csv")
    p.add_argument("--capacity", type=int, default=500, help="Venue max occupancy; alert fires when count exceeds this")
    p.add_argument("--capacity-log", default="capacity_alerts.csv", help="CSV log for capacity-limit violations")
    p.add_argument("--role", choices=["hall", "gate"], default="hall")
    p.add_argument("--counting-line", default=None, help="JSON counting line config for gate role")
    p.add_argument("--enable-fall", action="store_true", help="Enable throttled fall detector")
    p.add_argument("--fall-sensitivity", type=float, default=0.60)
    p.add_argument("--enable-search", action="store_true", help="Enable CLIP/FAISS person crop indexing")
    p.add_argument("--trails", action="store_true")
    p.add_argument("--no-show", action="store_true")
    p.add_argument("--mock", action="store_true", help="Use synthetic mock detections instead of YOLO")
    p.add_argument("--progress-file", default=None, help="Path to write progress JSON")
    p.add_argument("--summary", default=None, help="Path to write summary JSON")
    args = p.parse_args()

    gate_counter = None
    if args.role == "gate" or args.counting_line:
        from core.gate import GateCounter

        line_cfg = json.loads(args.counting_line) if args.counting_line else None
        gate_counter = GateCounter.from_config(line_cfg)

    fall_detector = None
    if args.enable_fall:
        from core.fall import FallDetector

        fall_detector = FallDetector(sensitivity=args.fall_sensitivity)

    person_indexer = None
    if args.enable_search:
        from core.search import PersonIndexer

        person_indexer = PersonIndexer(source_type="cli", source_name=str(args.source), mock_mode=args.mock)

    analyzer = CrowdAnalyzer(
        role=args.role,
        model_name=args.model,
        conf=args.conf,
        imgsz=args.imgsz,
        alpha=args.alpha,
        sat=args.sat,
        trail_len=args.trail,
        gap=args.gap,
        anchor=args.anchor,
        speed_unit=args.speed_unit,
        density_alert=args.density_alert,
        hot=args.hot,
        min_hot=args.min_hot,
        stall=args.stall,
        run_speed=args.run,
        alert_secs=args.alert_secs,
        capacity=args.capacity,
        trails=args.trails,
        mock_mode=args.mock,
        gate_counter=gate_counter,
        fall_detector=fall_detector,
        person_indexer=person_indexer,
    )
    analyzer.process_video(
        source=args.source,
        out_path=args.out,
        alert_log=args.alert_log,
        capacity_log=args.capacity_log,
        progress_file=args.progress_file,
        summary_file=args.summary,
        no_show=args.no_show,
    )


if __name__ == "__main__":
    main()
