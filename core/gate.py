"""Virtual Gate Counting Line with signed-distance hysteresis and occlusion bridging.

Each `GateCounter` monitors one camera's normalized counting line `(x1, y1) -> (x2, y2)`
and an `in_direction` vector `(in_dx, in_dy)`. Using normalized coordinates `[0..1]` lets
the UI draw/drag the line cleanly at any canvas or stream resolution while keeping
calculations resolution-independent.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np


@dataclass
class _TrackGateState:
    committed_side: Optional[int]  # -1 = OUT side, +1 = IN side, None = neutral band
    last_side: Optional[int]
    last_pos: Tuple[float, float]
    last_frame: int
    last_count_frame: int = -100


class GateCounter:
    """Track-ID directional line-crossing counter with dead-zone hysteresis."""

    def __init__(
        self,
        p1: Tuple[float, float] = (0.15, 0.55),
        p2: Tuple[float, float] = (0.85, 0.55),
        in_dir: Tuple[float, float] = (0.0, 1.0),
        hysteresis: float = 0.025,
        min_cooldown_frames: int = 8,
        line_margin: float = 0.08,
    ) -> None:
        self.p1 = (float(p1[0]), float(p1[1]))
        self.p2 = (float(p2[0]), float(p2[1]))
        self.in_dir = (float(in_dir[0]), float(in_dir[1]))
        self.hysteresis = max(float(hysteresis), 0.005)
        self.min_cooldown_frames = int(min_cooldown_frames)
        self.line_margin = float(line_margin)

        self.in_count = 0
        self.out_count = 0
        self._states: Dict[int, _TrackGateState] = {}
        self._recent_lost: List[Tuple[int, _TrackGateState]] = []

        self._unit_normal = self._compute_unit_normal()

    @classmethod
    def from_config(cls, cfg: Optional[Dict]) -> "GateCounter":
        cfg = cfg or {}
        p1 = (float(cfg.get("x1", 0.15)), float(cfg.get("y1", 0.55)))
        p2 = (float(cfg.get("x2", 0.85)), float(cfg.get("y2", 0.55)))
        in_dir = (float(cfg.get("in_dx", 0.0)), float(cfg.get("in_dy", 1.0)))
        return cls(p1=p1, p2=p2, in_dir=in_dir)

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

    def update_line(self, cfg: Dict) -> None:
        self.p1 = (float(cfg.get("x1", self.p1[0])), float(cfg.get("y1", self.p1[1])))
        self.p2 = (float(cfg.get("x2", self.p2[0])), float(cfg.get("y2", self.p2[1])))
        self.in_dir = (float(cfg.get("in_dx", self.in_dir[0])), float(cfg.get("in_dy", self.in_dir[1])))
        self._unit_normal = self._compute_unit_normal()

    def update(
        self,
        tracks: List[Tuple[int, float, float]],
        frame_no: int,
    ) -> Dict[str, int]:
        """Process list of `(track_id, norm_cx, norm_cy)` points for `frame_no`.

        Uses a hysteresis band of `+/- hysteresis` so lingering tracks oscillating near
        the line cannot trigger spurious double counts. Also bridges short track-ID switches
        near the line using proximity matching against recently vanished tracks.
        """
        active_ids = {tid for tid, _, _ in tracks}

        # Retire absent tracks into ID-switch rescue buffer BEFORE processing newly spawned IDs
        stale = [tid for tid, s in self._states.items() if tid not in active_ids and frame_no - s.last_frame >= 1]
        for tid in stale:
            lost = self._states.pop(tid)
            if lost.committed_side is not None:
                self._recent_lost.append((tid, lost))
        self._recent_lost = [(i, s) for i, s in self._recent_lost if frame_no - s.last_frame <= 15][-20:]

        for tid, nx, ny in tracks:
            dist, proj_t = self._signed_distance_and_proj(nx, ny)
            side_now = self._classify_side(dist)
            on_segment = (-self.line_margin) <= proj_t <= (1.0 + self.line_margin)

            st = self._states.get(tid)
            if st is None:
                # Attempt ID-switch rescue from recently dropped nearby track
                bridged_side: Optional[int] = None
                best_idx = -1
                best_d = 0.22
                for idx, (_, lost_st) in enumerate(self._recent_lost):
                    if frame_no - lost_st.last_frame <= 12:
                        d_lost = math.hypot(nx - lost_st.last_pos[0], ny - lost_st.last_pos[1])
                        if d_lost < best_d:
                            best_d = d_lost
                            bridged_side = lost_st.committed_side
                            best_idx = idx
                if best_idx >= 0:
                    self._recent_lost.pop(best_idx)
                st = _TrackGateState(
                    committed_side=bridged_side if bridged_side is not None else side_now,
                    last_side=side_now,
                    last_pos=(nx, ny),
                    last_frame=frame_no,
                )
                self._states[tid] = st

                # If a track bridged straight onto the opposite side across the line, record crossing!
                if bridged_side is not None and side_now is not None and bridged_side != side_now and on_segment:
                    if bridged_side == -1 and side_now == 1:
                        self.in_count += 1
                    elif bridged_side == 1 and side_now == -1:
                        self.out_count += 1
                    st.committed_side = side_now
                    st.last_count_frame = frame_no
                continue

            st.last_pos = (nx, ny)
            st.last_frame = frame_no

            if side_now is None:
                # Inside dead-zone band: hold committed_side steady to ignore jitter
                continue

            if st.committed_side is None:
                st.committed_side = side_now
            elif side_now != st.committed_side and on_segment:
                if (frame_no - st.last_count_frame) >= self.min_cooldown_frames:
                    if st.committed_side == -1 and side_now == 1:
                        self.in_count += 1
                    elif st.committed_side == 1 and side_now == -1:
                        self.out_count += 1
                    st.last_count_frame = frame_no
                    st.committed_side = side_now
            elif side_now != st.committed_side and not on_segment:
                # Reset committed side cleanly if track walked entirely outside segment bounds
                st.committed_side = side_now

            st.last_side = side_now

        return self.get_counts()

    def get_counts(self) -> Dict[str, int]:
        net = self.in_count - self.out_count
        return {
            "in": self.in_count,
            "out": self.out_count,
            "inside": max(0, net),
            "net": net,
        }

    def draw_on_frame(self, frame: np.ndarray) -> None:
        """Render counting line and directional IN arrow onto BGR frame (for CLI/video export)."""
        h, w = frame.shape[:2]
        x1, y1 = int(self.p1[0] * w), int(self.p1[1] * h)
        x2, y2 = int(self.p2[0] * w), int(self.p2[1] * h)
        cv2.line(frame, (x1, y1), (x2, y2), (29, 107, 242), 3)
        mx, my = (x1 + x2) // 2, (y1 + y2) // 2
        ax = int(mx + self._unit_normal[0] * 42)
        ay = int(my + self._unit_normal[1] * 42)
        cv2.arrowedLine(frame, (mx, my), (ax, ay), (29, 107, 242), 3, tipLength=0.35)
        cv2.putText(frame, "IN", (ax + 6, ay), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (29, 107, 242), 2)
