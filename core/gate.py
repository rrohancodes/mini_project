"""Virtual Gate Counting Line with bottom-center tracking, hysteresis, N-frame persistence & ID-switch rescue.

Each `GateCounter` monitors one camera's normalized counting line `(x1, y1) -> (x2, y2)`
and an `in_direction` vector `(in_dx, in_dy)`. Crossing is evaluated on each track's
bottom-center point `(cx, y2)` using a two-zone hysteresis scheme:
  - Zone A (-1, OUT side) <-> neutral dead-zone band <-> Zone B (+1, IN side)
  - A crossing only commits after staying on the opposite side for `confirm_frames`
    consecutive frames (prevents jitter/noise false counts).
  - Tracks that vanish and reappear within `id_bridge_secs` (~1.0s) near the same
    normalized spot inherit their prior committed side cleanly.
"""

from __future__ import annotations

import base64
import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np


@dataclass
class _TrackGateState:
    committed_side: Optional[int]  # -1 = OUT side, +1 = IN side, None = neutral band
    last_side: Optional[int]
    last_pos: Tuple[float, float]
    last_frame: int
    pending_side: Optional[int] = None
    pending_streak: int = 0
    last_count_frame: int = -100
    trail: deque = field(default_factory=lambda: deque(maxlen=24))


class GateCounter:
    """Track-ID directional line-crossing counter with dead-zone hysteresis & N-frame confirmation."""

    def __init__(
        self,
        p1: Tuple[float, float] = (0.15, 0.55),
        p2: Tuple[float, float] = (0.85, 0.55),
        in_dir: Tuple[float, float] = (0.0, 1.0),
        hysteresis: float = 0.025,
        confirm_frames: int = 2,
        min_cooldown_frames: int = 8,
        line_margin: float = 0.08,
        mirrored: bool = False,
        fps: float = 25.0,
        id_bridge_secs: float = 1.0,
    ) -> None:
        self.p1 = (float(p1[0]), float(p1[1]))
        self.p2 = (float(p2[0]), float(p2[1]))
        self.in_dir = (float(in_dir[0]), float(in_dir[1]))
        self.hysteresis = max(float(hysteresis), 0.005)
        self.confirm_frames = max(int(confirm_frames), 1)
        self.min_cooldown_frames = int(min_cooldown_frames)
        self.line_margin = float(line_margin)
        self.mirrored = bool(mirrored)
        self.fps = max(float(fps or 25.0), 1.0)
        self.id_bridge_frames = max(int(round(self.fps * float(id_bridge_secs))), 12)

        self.in_count = 0
        self.out_count = 0
        self._states: Dict[int, _TrackGateState] = {}
        self._recent_lost: List[Tuple[int, _TrackGateState]] = []
        self.event_log: List[Dict[str, Any]] = []

        self._unit_normal = self._compute_unit_normal()

    @classmethod
    def from_config(cls, cfg: Optional[Dict[str, Any]], fps: float = 25.0) -> "GateCounter":
        cfg = cfg or {}
        p1 = (float(cfg.get("x1", 0.15)), float(cfg.get("y1", 0.55)))
        p2 = (float(cfg.get("x2", 0.85)), float(cfg.get("y2", 0.55)))
        in_dir = (float(cfg.get("in_dx", 0.0)), float(cfg.get("in_dy", 1.0)))
        return cls(
            p1=p1,
            p2=p2,
            in_dir=in_dir,
            hysteresis=float(cfg.get("hysteresis", 0.025)),
            confirm_frames=int(cfg.get("confirm_frames", 2)),
            mirrored=bool(cfg.get("mirrored", False)),
            fps=fps,
        )

    def _compute_unit_normal(self) -> Tuple[float, float]:
        """Compute unit normal perpendicular to line pointing toward `in_dir`."""
        lx = self.p2[0] - self.p1[0]
        ly = self.p2[1] - self.p1[1]
        length = math.hypot(lx, ly)
        if length < 1e-6:
            return (0.0, 1.0)
        nx, ny = -ly / length, lx / length
        dot = nx * self.in_dir[0] + ny * self.in_dir[1]
        if dot < 0:
            nx, ny = -nx, -ny
        return (nx, ny)

    def _signed_distance_and_proj(self, px: float, py: float) -> Tuple[float, float]:
        """Return signed perpendicular distance (+ means IN side) and normalized segment t in [0..1]."""
        vx = px - self.p1[0]
        vy = py - self.p1[1]
        dist = vx * self._unit_normal[0] + vy * self._unit_normal[1]

        lx = self.p2[0] - self.p1[0]
        ly = self.p2[1] - self.p1[1]
        l2 = lx * lx + ly * ly
        t = ((vx * lx + vy * ly) / l2) if l2 > 1e-8 else 0.5
        return dist, t

    def _classify_side(self, signed_dist: float) -> Optional[int]:
        if signed_dist > self.hysteresis:
            return 1
        if signed_dist < -self.hysteresis:
            return -1
        return None

    def update_line(self, cfg: Dict[str, Any]) -> None:
        self.p1 = (float(cfg.get("x1", self.p1[0])), float(cfg.get("y1", self.p1[1])))
        self.p2 = (float(cfg.get("x2", self.p2[0])), float(cfg.get("y2", self.p2[1])))
        self.in_dir = (float(cfg.get("in_dx", self.in_dir[0])), float(cfg.get("in_dy", self.in_dir[1])))
        if "hysteresis" in cfg and cfg["hysteresis"] is not None:
            self.hysteresis = max(float(cfg["hysteresis"]), 0.005)
        if "confirm_frames" in cfg and cfg["confirm_frames"] is not None:
            self.confirm_frames = max(int(cfg["confirm_frames"]), 1)
        if "mirrored" in cfg and cfg["mirrored"] is not None:
            self.mirrored = bool(cfg["mirrored"])
        self._unit_normal = self._compute_unit_normal()

    def _encode_thumb(self, frame_bgr: Optional[np.ndarray], bbox: Optional[List[int]]) -> Optional[str]:
        if frame_bgr is None or bbox is None or len(bbox) != 4:
            return None
        h, w = frame_bgr.shape[:2]
        x1, y1, x2, y2 = [int(v) for v in bbox]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        if x2 - x1 < 8 or y2 - y1 < 8:
            return None
        crop = cv2.resize(frame_bgr[y1:y2, x1:x2], (56, 84), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 70])
        return base64.b64encode(buf.tobytes()).decode("ascii") if ok else None

    def _record_crossing(
        self,
        tid: int,
        direction: str,
        pos: Tuple[float, float],
        frame_no: int,
        timestamp_s: Optional[float],
        frame_bgr: Optional[np.ndarray],
        bbox: Optional[List[int]],
    ) -> Dict[str, Any]:
        if direction == "IN":
            self.in_count += 1
        else:
            self.out_count += 1
        ev = {
            "track_id": int(tid),
            "direction": direction,
            "time_s": round(float(timestamp_s if timestamp_s is not None else frame_no / self.fps), 2),
            "frame_no": int(frame_no),
            "pos": [round(pos[0], 3), round(pos[1], 3)],
            "thumbnail_b64": self._encode_thumb(frame_bgr, bbox),
        }
        self.event_log.append(ev)
        if len(self.event_log) > 120:
            self.event_log = self.event_log[-120:]
        return ev

    def update(
        self,
        tracks: List[Tuple[int, float, float]],
        frame_no: int,
        *,
        timestamp_s: Optional[float] = None,
        frame_bgr: Optional[np.ndarray] = None,
        bboxes_by_id: Optional[Dict[int, List[int]]] = None,
    ) -> Dict[str, Any]:
        """Process list of `(track_id, norm_x, norm_y)` points (bottom-center recommended).

        Uses hysteresis (`+/- hysteresis`) + `confirm_frames` opposite-side persistence
        + 1-second ID-switch proximity bridging.
        """
        active_ids = {tid for tid, _, _ in tracks}
        new_events: List[Dict[str, Any]] = []

        # Retire absent tracks into ID-switch rescue buffer BEFORE processing newly spawned IDs
        stale = [tid for tid, s in self._states.items() if tid not in active_ids and frame_no - s.last_frame >= 1]
        for tid in stale:
            lost = self._states.pop(tid)
            if lost.committed_side is not None:
                self._recent_lost.append((tid, lost))
        self._recent_lost = [
            (i, s) for i, s in self._recent_lost if frame_no - s.last_frame <= self.id_bridge_frames
        ][-30:]

        for tid, raw_nx, raw_ny in tracks:
            nx = (1.0 - float(raw_nx)) if self.mirrored else float(raw_nx)
            ny = float(raw_ny)
            dist, proj_t = self._signed_distance_and_proj(nx, ny)
            side_now = self._classify_side(dist)
            on_segment = (-self.line_margin) <= proj_t <= (1.0 + self.line_margin)
            bbox = (bboxes_by_id or {}).get(tid)

            st = self._states.get(tid)
            if st is None:
                bridged_side: Optional[int] = None
                bridged_trail: Optional[deque] = None
                best_idx = -1
                best_d = 0.22
                for idx, (_, lost_st) in enumerate(self._recent_lost):
                    if frame_no - lost_st.last_frame <= self.id_bridge_frames:
                        d_lost = math.hypot(nx - lost_st.last_pos[0], ny - lost_st.last_pos[1])
                        if d_lost < best_d:
                            best_d = d_lost
                            bridged_side = lost_st.committed_side
                            bridged_trail = lost_st.trail
                            best_idx = idx
                if best_idx >= 0:
                    self._recent_lost.pop(best_idx)

                trail = deque(bridged_trail, maxlen=24) if bridged_trail else deque(maxlen=24)
                trail.append((round(nx, 3), round(ny, 3)))
                st = _TrackGateState(
                    committed_side=bridged_side if bridged_side is not None else side_now,
                    last_side=side_now,
                    last_pos=(nx, ny),
                    last_frame=frame_no,
                    trail=trail,
                )
                self._states[tid] = st

                if bridged_side is not None and side_now is not None and bridged_side != side_now and on_segment:
                    if self.confirm_frames <= 1:
                        direction = "IN" if (bridged_side == -1 and side_now == 1) else "OUT"
                        new_events.append(self._record_crossing(tid, direction, (nx, ny), frame_no, timestamp_s, frame_bgr, bbox))
                        st.committed_side = side_now
                        st.last_count_frame = frame_no
                    else:
                        st.pending_side = side_now
                        st.pending_streak = 1
                continue

            st.last_pos = (nx, ny)
            st.last_frame = frame_no
            st.trail.append((round(nx, 3), round(ny, 3)))

            if side_now is None:
                # Inside neutral hysteresis band: hold committed_side steady, reset transient pending streak
                st.pending_streak = 0
                st.pending_side = None
                continue

            if st.committed_side is None:
                st.committed_side = side_now
                st.pending_side = None
                st.pending_streak = 0
            elif side_now != st.committed_side and on_segment:
                if st.pending_side == side_now:
                    st.pending_streak += 1
                else:
                    st.pending_side = side_now
                    st.pending_streak = 1

                if st.pending_streak >= self.confirm_frames and (frame_no - st.last_count_frame) >= self.min_cooldown_frames:
                    direction = "IN" if (st.committed_side == -1 and side_now == 1) else "OUT"
                    new_events.append(self._record_crossing(tid, direction, (nx, ny), frame_no, timestamp_s, frame_bgr, bbox))
                    st.last_count_frame = frame_no
                    st.committed_side = side_now
                    st.pending_side = None
                    st.pending_streak = 0
            elif side_now != st.committed_side and not on_segment:
                st.committed_side = side_now
                st.pending_side = None
                st.pending_streak = 0
            else:
                st.pending_side = None
                st.pending_streak = 0

            st.last_side = side_now

        res = self.get_counts()
        res["new_events"] = new_events
        return res

    def get_counts(self) -> Dict[str, int]:
        net = self.in_count - self.out_count
        return {
            "in": self.in_count,
            "out": self.out_count,
            "inside": max(0, net),
            "net": net,
        }

    def get_trails(self) -> Dict[int, List[Tuple[float, float]]]:
        return {int(tid): list(st.trail) for tid, st in self._states.items() if len(st.trail) >= 2}

    def draw_on_frame(self, frame: np.ndarray) -> None:
        """Render counting line, hysteresis band & directional IN arrow onto BGR frame."""
        h, w = frame.shape[:2]
        x1, y1 = int(self.p1[0] * w), int(self.p1[1] * h)
        x2, y2 = int(self.p2[0] * w), int(self.p2[1] * h)
        # Draw hysteresis band boundaries
        dx_h = int(self._unit_normal[0] * self.hysteresis * h)
        dy_h = int(self._unit_normal[1] * self.hysteresis * h)
        cv2.line(frame, (x1 + dx_h, y1 + dy_h), (x2 + dx_h, y2 + dy_h), (80, 160, 240), 1)
        cv2.line(frame, (x1 - dx_h, y1 - dy_h), (x2 - dx_h, y2 - dy_h), (80, 160, 240), 1)
        cv2.line(frame, (x1, y1), (x2, y2), (29, 107, 242), 3)
        mx, my = (x1 + x2) // 2, (y1 + y2) // 2
        ax = int(mx + self._unit_normal[0] * 42)
        ay = int(my + self._unit_normal[1] * 42)
        cv2.arrowedLine(frame, (mx, my), (ax, ay), (29, 107, 242), 3, tipLength=0.35)
        cv2.putText(frame, "IN", (ax + 6, ay), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (29, 107, 242), 2)
