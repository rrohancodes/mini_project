"""Fall Detection module using throttled MediaPipe Pose on person crops + bbox heuristic fallback.

Maintains a lazy-loaded MediaPipe Pose landmarker so zero startup penalty is incurred until enabled.
When MediaPipe fails or isn't installed locally (`--mock` or CPU dev), deterministically falls back to
bounding-box aspect-ratio flip + height drop + posture sustain heuristics.

Fall confirmation requires multiple agreeing cues sustained over `~2.0s` (adjustable via `sensitivity`),
debounced so each fall triggers a single alert event until the person recovers upright.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np


def compute_torso_angle_deg(
    shoulder_mid: Tuple[float, float],
    hip_mid: Tuple[float, float],
) -> float:
    """Return angle of torso vector from vertical axis in degrees (0=upright, 90=horizontal)."""
    dx = abs(shoulder_mid[0] - hip_mid[0])
    dy = abs(hip_mid[1] - shoulder_mid[1])
    return math.degrees(math.atan2(dx, max(dy, 1e-6)))


def evaluate_pose_fall_signals(
    keypoints: Optional[Dict[str, Tuple[float, float]]],
    bbox: Tuple[int, int, int, int],
    upright_bh_baseline: float,
    prev_mid_y: Optional[float],
    fps: float,
    sensitivity: float = 0.6,
) -> Dict[str, Any]:
    """Pure, deterministic fall-posture scorer usable with real MediaPipe keypoints OR synthetic tests.

    Signals checked:
      1. Horizontal torso angle (`torso_angle >= angle_thresh`, default ~52 deg; scaled by sensitivity)
      2. Aspect ratio flip (`width / height >= aspect_thresh`, default ~1.05)
      3. Head/hip height drop & box height compression relative to upright baseline
    """
    x1, y1, x2, y2 = bbox
    bw = max(float(x2 - x1), 1.0)
    bh = max(float(y2 - y1), 1.0)
    aspect = bw / bh

    # Sensitivity 0.0 -> strict (high threshold), 1.0 -> sensitive (lower threshold)
    sens = max(0.0, min(float(sensitivity), 1.0))
    angle_thresh = 62.0 - 20.0 * sens        # 42..62 deg from vertical
    aspect_thresh = 1.25 - 0.30 * sens       # 0.95..1.25 w/h
    height_drop_ratio = 0.72 + 0.10 * sens   # current bh < 72..82% of upright bh

    torso_angle = None
    rapid_drop = False
    height_compressed = upright_bh_baseline > 10 and (bh / upright_bh_baseline) < height_drop_ratio

    if keypoints and all(k in keypoints for k in ("ls", "rs", "lh", "rh")):
        sh_x = 0.5 * (keypoints["ls"][0] + keypoints["rs"][0])
        sh_y = 0.5 * (keypoints["ls"][1] + keypoints["rs"][1])
        hp_x = 0.5 * (keypoints["lh"][0] + keypoints["rh"][0])
        hp_y = 0.5 * (keypoints["lh"][1] + keypoints["rh"][1])
        torso_angle = compute_torso_angle_deg((sh_x, sh_y), (hp_x, hp_y))
        mid_y = hp_y
        if prev_mid_y is not None:
            drop_rate = (mid_y - prev_mid_y) * max(fps, 1.0) / max(upright_bh_baseline, bh, 1.0)
            rapid_drop = drop_rate > (0.45 - 0.15 * sens)
    else:
        mid_y = 0.5 * (y1 + y2)
        if prev_mid_y is not None:
            drop_rate = (mid_y - prev_mid_y) * max(fps, 1.0) / max(upright_bh_baseline, bh, 1.0)
            rapid_drop = drop_rate > (0.40 - 0.15 * sens)

    pose_horizontal = torso_angle is not None and torso_angle >= angle_thresh
    aspect_flipped = aspect >= aspect_thresh

    # Combined lying posture decision:
    # Either Pose confirms horizontal torso + (aspect flip OR height compression OR rapid drop),
    # OR fallback when no keypoints: strong aspect flip + height compression.
    if keypoints is not None and torso_angle is not None:
        is_lying = pose_horizontal and (aspect_flipped or height_compressed or rapid_drop)
    else:
        is_lying = aspect_flipped and (height_compressed or aspect >= aspect_thresh + 0.18)

    return {
        "is_lying": bool(is_lying),
        "torso_angle_deg": round(torso_angle, 1) if torso_angle is not None else None,
        "aspect_ratio": round(aspect, 2),
        "rapid_drop": bool(rapid_drop),
        "mid_y": float(mid_y),
    }


@dataclass
class _PersonFallState:
    upright_bh: float = 0.0
    mid_y_history: deque = field(default_factory=lambda: deque(maxlen=12))
    lying_since_s: Optional[float] = None
    last_keypoints: Optional[Dict[str, Tuple[float, float]]] = None
    last_skeleton_norm: Optional[List[Tuple[float, float]]] = None
    alert_active: bool = False
    upright_streak: int = 0
    last_seen_frame: int = 0


class FallDetector:
    """Throttled per-track fall detector combining MediaPipe Pose with bbox fallback."""

    _mp_pose_instance = None
    _mp_attempted = False

    def __init__(
        self,
        sensitivity: float = 0.60,
        frame_interval: int = 4,
        max_crops_per_frame: int = 4,
        sustain_secs: float = 2.0,
    ) -> None:
        self.sensitivity = float(sensitivity)
        self.frame_interval = max(int(frame_interval), 1)
        self.max_crops_per_frame = max(int(max_crops_per_frame), 1)
        self.sustain_secs = max(float(sustain_secs), 0.5)
        self._tracks: Dict[int, _PersonFallState] = {}

    @classmethod
    def _get_mediapipe_pose(cls):
        if cls._mp_attempted:
            return cls._mp_pose_instance
        cls._mp_attempted = True
        try:
            import mediapipe as mp

            cls._mp_pose_instance = mp.solutions.pose.Pose(
                static_image_mode=True,
                model_complexity=0,
                min_detection_confidence=0.4,
            )
        except Exception:
            cls._mp_pose_instance = None
        return cls._mp_pose_instance

    def _run_pose_on_crop(
        self,
        frame: np.ndarray,
        bbox: Tuple[int, int, int, int],
    ) -> Tuple[Optional[Dict[str, Tuple[float, float]]], Optional[List[Tuple[float, float]]]]:
        """Run MediaPipe Pose on a padded person crop; returns (dict_px, normalized_skeleton_points)."""
        pose = self._get_mediapipe_pose()
        if pose is None:
            return None, None
        h, w = frame.shape[:2]
        x1, y1, x2, y2 = bbox
        pad_x = int((x2 - x1) * 0.15)
        pad_y = int((y2 - y1) * 0.10)
        cx1, cy1 = max(0, x1 - pad_x), max(0, y1 - pad_y)
        cx2, cy2 = min(w, x2 + pad_x), min(h, y2 + pad_y)
        if cx2 - cx1 < 24 or cy2 - cy1 < 24:
            return None, None

        crop = frame[cy1:cy2, cx1:cx2]
        try:
            import cv2

            rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
            res = pose.process(rgb)
            if not res.pose_landmarks:
                return None, None
            lm = res.pose_landmarks.landmark
            cw, ch = float(cx2 - cx1), float(cy2 - cy1)
            # MediaPipe indices: 0 nose, 11 LS, 12 RS, 23 LH, 24 RH, 25 LK, 26 RK, 27 LA, 28 RA
            key_indices = {
                "nose": 0,
                "ls": 11,
                "rs": 12,
                "lh": 23,
                "rh": 24,
            }
            kp_px: Dict[str, Tuple[float, float]] = {}
            for name, idx in key_indices.items():
                if lm[idx].visibility > 0.3:
                    kp_px[name] = (cx1 + lm[idx].x * cw, cy1 + lm[idx].y * ch)

            skel_indices = [0, 11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28]
            skel_norm = []
            for idx in skel_indices:
                nx = (cx1 + lm[idx].x * cw) / max(w, 1)
                ny = (cy1 + lm[idx].y * ch) / max(h, 1)
                skel_norm.append((round(nx, 4), round(ny, 4)))
            return (kp_px if kp_px else None), skel_norm
        except Exception:
            return None, None

    def update(
        self,
        frame: np.ndarray,
        boxes: List[Dict[str, Any]],
        frame_no: int,
        fps: float,
        timestamp_s: float,
        synthetic_keypoints_map: Optional[Dict[int, Dict[str, Tuple[float, float]]]] = None,
    ) -> Dict[str, Any]:
        """Inspect tracked boxes, run throttled pose estimation, and emit sustained fall events."""
        run_pose_now = (frame_no % self.frame_interval == 0)
        crops_done = 0
        falling_ids: List[int] = []
        keypoints_out: List[Dict[str, Any]] = []
        triggered_events: List[Dict[str, Any]] = []

        # Prioritize widest/largest boxes for limited MediaPipe crop budget
        ordered = sorted(
            boxes,
            key=lambda b: ((b["bbox"][2] - b["bbox"][0]) / max(b["bbox"][3] - b["bbox"][1], 1)) * (b["bbox"][2] - b["bbox"][0]),
            reverse=True,
        )

        # Effective sustain window scales cleanly with user sensitivity (1.2s at sens=1.0 .. 2.4s at sens=0.0)
        effective_sustain = max(0.8, self.sustain_secs * (1.2 - 0.4 * self.sensitivity))

        for b in ordered:
            tid = b.get("id")
            if tid is None:
                continue
            x1, y1, x2, y2 = b["bbox"]
            bw = max(float(x2 - x1), 1.0)
            bh = max(float(y2 - y1), 1.0)

            st = self._tracks.setdefault(tid, _PersonFallState(upright_bh=bh))
            st.last_seen_frame = frame_no

            # Update upright height baseline only when clearly vertical
            if bw / bh < 0.72:
                st.upright_bh = max(st.upright_bh * 0.9 + bh * 0.1, bh) if st.upright_bh else bh

            kps = None
            if synthetic_keypoints_map and tid in synthetic_keypoints_map:
                kps = synthetic_keypoints_map[tid]
                st.last_keypoints = kps
            elif run_pose_now and crops_done < self.max_crops_per_frame and (bh >= 36 or bw >= 36):
                kps, skel_norm = self._run_pose_on_crop(frame, (x1, y1, x2, y2))
                crops_done += 1
                if kps:
                    st.last_keypoints = kps
                if skel_norm:
                    st.last_skeleton_norm = skel_norm

            prev_y = st.mid_y_history[0] if len(st.mid_y_history) >= 3 else None
            sig = evaluate_pose_fall_signals(
                keypoints=kps or st.last_keypoints,
                bbox=(x1, y1, x2, y2),
                upright_bh_baseline=st.upright_bh,
                prev_mid_y=prev_y,
                fps=fps,
                sensitivity=self.sensitivity,
            )
            st.mid_y_history.append(sig["mid_y"])

            if st.last_skeleton_norm:
                keypoints_out.append({"track_id": tid, "points": st.last_skeleton_norm, "angle": sig["torso_angle_deg"]})

            if sig["is_lying"]:
                st.upright_streak = 0
                if st.lying_since_s is None:
                    st.lying_since_s = timestamp_s
                if (timestamp_s - st.lying_since_s) >= effective_sustain:
                    falling_ids.append(tid)
                    if not st.alert_active:
                        st.alert_active = True
                        triggered_events.append({
                            "time_s": round(timestamp_s, 2),
                            "alert": f"FALL DETECTED (Track ID:{tid})",
                            "alert_type": "fall",
                            "state": "START",
                            "severity": "critical",
                            "track_id": tid,
                            "bbox": [x1, y1, x2, y2],
                            "torso_angle": sig["torso_angle_deg"],
                            "aspect_ratio": sig["aspect_ratio"],
                        })
            else:
                st.upright_streak += 1
                clear_upright = (bw / bh < 0.75) and (sig["torso_angle_deg"] is None or sig["torso_angle_deg"] < 30.0)
                if clear_upright or st.upright_streak >= 3:
                    if st.alert_active:
                        triggered_events.append({
                            "time_s": round(timestamp_s, 2),
                            "alert": f"Person upright again (Track ID:{tid})",
                            "alert_type": "fall",
                            "state": "END",
                            "severity": "info",
                            "track_id": tid,
                        })
                    st.lying_since_s = None
                    st.alert_active = False

        # Prune vanished tracks
        stale = [tid for tid, st in self._tracks.items() if frame_no - st.last_seen_frame > 120]
        for tid in stale:
            self._tracks.pop(tid, None)

        return {
            "falling_ids": falling_ids,
            "keypoints": keypoints_out,
            "triggered_events": triggered_events,
        }
