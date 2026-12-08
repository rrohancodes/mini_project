# CrowdWatch v1.0 — Evaluation Report

> **Run Mode:** `MOCK (CPU)` · Generated `2026-12-08T12:49:57Z`

## 1. Gate Counting vs Ground Truth
- **Source:** `gate.mp4` (fallback=False)
- **Detected:** IN=`16`, OUT=`16`, Net=`0`, Inside (with Hall baseline `12`)=`12`
- **Ground Truth (`ground_truth.json`):** IN=`Not provided`, OUT=`Not provided`

## 2. Hall Monitoring & Fall Detection
- **Source:** `hall.mp4` (fallback=False)
- **Initial Hall Baseline:** `12` | **Max Headcount:** `17` | **Risk:** `CRITICAL` | **Events:** `17`
- **Fall Alerts Recorded:** `1` (`[{'message': 'FALL DETECTED (Track ID:34) (13.83s)', 'snapshot': 'snap_569addee427b_90be066618.jpg'}]`)

## 3. Person Search (`"man in a red hoodie"`, Hall filter)
```json
[
  {
    "source_role": "hall",
    "video_url": "/api/demo/video/hall",
    "match_score": 14,
    "timestamp_s": 9.08
  },
  {
    "source_role": "hall",
    "video_url": "/api/demo/video/hall",
    "match_score": 13,
    "timestamp_s": 1.04
  },
  {
    "source_role": "hall",
    "video_url": "/api/demo/video/hall",
    "match_score": 12,
    "timestamp_s": 10.08
  }
]
```

## 4. Per-Stage Latency & Dual-Camera WebSocket Performance
- **Decode:** `7.84 ms` | **Detect:** `0.1 ms` | **Track + Density:** `2.68 ms` | **Pose:** `0.2 ms` | **CLIP:** `0.68 ms`
- **Single-stream throughput:** `92.5 FPS`
- **Dual-camera WS (Gate + Hall simultaneously):** `{'gate': {'avg_latency_ms': 36.8, 'avg_fps': 184.1}, 'hall': {'avg_latency_ms': 55.6, 'avg_fps': 127.8}}`

## 5. Honest Failure Cases & Notes
- In `--mock` mode, detections use deterministic synthetic pedestrians; run `python evaluate.py` on Colab T4 GPU to populate real YOLOv8 + MediaPipe + OpenCLIP metrics.
- Heavy overhead occlusion near the virtual gate line or tight crowds beneath 64 px crop height can cause missed crossings or pose fallback false positives.
