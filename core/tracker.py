"""Lightweight, per-camera multi-object tracker with two-stage ByteTrack association.

Designed so multiple live CrowdAnalyzer instances can share one global YOLOv8
detector under a GPU lock without sharing tracker state. Pure NumPy so it
runs identically on GPU Colab and zero-ML mock/test environments.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import numpy as np


def _iou_matrix(boxes_a: np.ndarray, boxes_b: np.ndarray) -> np.ndarray:
    """Compute pairwise IoU between two (N, 4) and (M, 4) xyxy arrays."""
    if len(boxes_a) == 0 or len(boxes_b) == 0:
        return np.zeros((len(boxes_a), len(boxes_b)), dtype=np.float32)

    ax1, ay1, ax2, ay2 = boxes_a[:, 0:1], boxes_a[:, 1:2], boxes_a[:, 2:3], boxes_a[:, 3:4]
    bx1, by1, bx2, by2 = boxes_b[:, 0:1].T, boxes_b[:, 1:2].T, boxes_b[:, 2:3].T, boxes_b[:, 3:4].T

    ix1 = np.maximum(ax1, bx1)
    iy1 = np.maximum(ay1, by1)
    ix2 = np.minimum(ax2, bx2)
    iy2 = np.minimum(ay2, by2)

    inter = np.maximum(0.0, ix2 - ix1) * np.maximum(0.0, iy2 - iy1)
    area_a = np.maximum(0.0, ax2 - ax1) * np.maximum(0.0, ay2 - ay1)
    area_b = np.maximum(0.0, bx2 - bx1) * np.maximum(0.0, by2 - by1)
    union = area_a + area_b - inter + 1e-6
    return (inter / union).astype(np.float32)


def _match_greedy(cost_sim: np.ndarray, threshold: float) -> Tuple[List[Tuple[int, int]], List[int], List[int]]:
    """Match rows to cols greedily by highest similarity >= threshold."""
    n_a, n_b = cost_sim.shape
    if n_a == 0 or n_b == 0:
        return [], list(range(n_a)), list(range(n_b))

    matches: List[Tuple[int, int]] = []
    used_a = set()
    used_b = set()

    flat_indices = np.argsort(-cost_sim.ravel())
    for idx in flat_indices:
        sim = float(cost_sim.ravel()[idx])
        if sim < threshold:
            break
        r = int(idx // n_b)
        c = int(idx % n_b)
        if r not in used_a and c not in used_b:
            used_a.add(r)
            used_b.add(c)
            matches.append((r, c))

    unmatched_a = [r for r in range(n_a) if r not in used_a]
    unmatched_b = [c for c in range(n_b) if c not in used_b]
    return matches, unmatched_a, unmatched_b


@dataclass
class _Track:
    track_id: int
    bbox: np.ndarray  # [x1, y1, x2, y2] float32
    score: float
    vel: np.ndarray = field(default_factory=lambda: np.zeros(2, dtype=np.float32))
    age_lost: int = 0
    hits: int = 1

    def predict(self) -> np.ndarray:
        """Return velocity-projected bounding box for current frame."""
        if self.age_lost > 0:
            # Damp velocity across lost frames to prevent runaway drift
            damped = self.vel * (0.7 ** self.age_lost)
        else:
            damped = self.vel
        dx, dy = float(damped[0]), float(damped[1])
        return np.array(
            [self.bbox[0] + dx, self.bbox[1] + dy, self.bbox[2] + dx, self.bbox[3] + dy],
            dtype=np.float32,
        )

    def update(self, new_bbox: np.ndarray, score: float) -> None:
        """EMA-smooth velocity vector and snap bbox to matched detection."""
        old_cx = 0.5 * (self.bbox[0] + self.bbox[2])
        old_cy = 0.5 * (self.bbox[1] + self.bbox[3])
        new_cx = 0.5 * (new_bbox[0] + new_bbox[2])
        new_cy = 0.5 * (new_bbox[1] + new_bbox[3])
        inst_vel = np.array([new_cx - old_cx, new_cy - old_cy], dtype=np.float32)
        self.vel = 0.6 * self.vel + 0.4 * inst_vel
        self.bbox = new_bbox.astype(np.float32)
        self.score = float(score)
        self.age_lost = 0
        self.hits += 1


class MultiObjectTracker:
    """Isolated per-camera ByteTrack-style tracker (two-stage high/low IoU match).

    Retains lost tracks for `max_lost` frames so momentary occlusions preserve IDs.
    """

    def __init__(
        self,
        high_thresh: float = 0.35,
        low_thresh: float = 0.10,
        iou_thresh: float = 0.25,
        max_lost: int = 30,
    ) -> None:
        self.high_thresh = float(high_thresh)
        self.low_thresh = float(low_thresh)
        self.iou_thresh = float(iou_thresh)
        self.max_lost = int(max_lost)
        self._next_id = 1
        self._tracks: List[_Track] = []

    def reset(self) -> None:
        self._next_id = 1
        self._tracks.clear()

    def update(self, detections: np.ndarray) -> List[Tuple[int, int, int, int, int, float]]:
        """Update tracker with (N, 5) float array [x1, y1, x2, y2, conf].

        Returns list of active tracked boxes: [(x1, y1, x2, y2, track_id, conf), ...].
        """
        if detections is None or len(detections) == 0:
            for tr in self._tracks:
                tr.age_lost += 1
            self._tracks = [tr for tr in self._tracks if tr.age_lost <= self.max_lost]
            return []

        dets = np.asarray(detections, dtype=np.float32)
        if dets.ndim == 1:
            dets = dets[None, :]
        if dets.shape[1] == 4:
            scores = np.ones((len(dets), 1), dtype=np.float32)
            dets = np.hstack([dets, scores])

        high_mask = dets[:, 4] >= self.high_thresh
        low_mask = (dets[:, 4] >= self.low_thresh) & (~high_mask)
        high_dets = dets[high_mask]
        low_dets = dets[low_mask]

        # Predict positions for existing tracks
        pred_boxes = (
            np.stack([tr.predict() for tr in self._tracks], axis=0)
            if self._tracks
            else np.zeros((0, 4), dtype=np.float32)
        )

        # Stage 1: match active/recently-lost tracks with high-confidence detections
        iou_hi = _iou_matrix(pred_boxes, high_dets[:, :4]) if len(high_dets) else np.zeros((len(self._tracks), 0), dtype=np.float32)
        matches_hi, unmatched_tr_idx, unmatched_hi_idx = _match_greedy(iou_hi, self.iou_thresh)

        matched_now = set()
        for tr_i, det_i in matches_hi:
            d = high_dets[det_i]
            self._tracks[tr_i].update(d[:4], float(d[4]))
            matched_now.add(tr_i)

        # Stage 2 (ByteTrack key step): rescue occluded tracks using low-confidence boxes
        if len(unmatched_tr_idx) > 0 and len(low_dets) > 0:
            rem_preds = pred_boxes[unmatched_tr_idx]
            iou_lo = _iou_matrix(rem_preds, low_dets[:, :4])
            matches_lo, still_unmatched_rel, _ = _match_greedy(iou_lo, max(self.iou_thresh, 0.30))
            for rel_i, det_i in matches_lo:
                tr_i = unmatched_tr_idx[rel_i]
                d = low_dets[det_i]
                self._tracks[tr_i].update(d[:4], float(d[4]))
                matched_now.add(tr_i)
            unmatched_tr_idx = [unmatched_tr_idx[i] for i in still_unmatched_rel]

        # Increment lost counter on unmatched tracks
        for tr_i in unmatched_tr_idx:
            self._tracks[tr_i].age_lost += 1

        # Spawn new tracks from remaining high-confidence detections
        for det_i in unmatched_hi_idx:
            d = high_dets[det_i]
            tr = _Track(track_id=self._next_id, bbox=d[:4].copy(), score=float(d[4]))
            self._next_id += 1
            matched_now.add(len(self._tracks))
            self._tracks.append(tr)

        # Drop expired tracks, preserve matched active outputs
        outputs: List[Tuple[int, int, int, int, int, float]] = []
        kept: List[_Track] = []
        for idx, tr in enumerate(self._tracks):
            if tr.age_lost <= self.max_lost:
                kept.append(tr)
                if idx in matched_now:
                    x1, y1, x2, y2 = [int(round(v)) for v in tr.bbox]
                    outputs.append((x1, y1, x2, y2, tr.track_id, round(tr.score, 3)))
        self._tracks = kept
        return outputs
