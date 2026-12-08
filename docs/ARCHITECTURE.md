# CrowdWatch — System Architecture

## 1. End-to-End Data Flow

```mermaid
flowchart LR
  subgraph Client["Browser SPA (Vanilla JS + Canvas)"]
    CAM["Webcam getUserMedia / Video"]
    OV["Canvas Overlay Sync (rVFC / rAF + DPR)"]
    UI["Dashboard / Demo / Search / Gate Display"]
  end

  subgraph Server["FastAPI Backend (Colab T4 GPU)"]
    WS["WS /ws/camera/{id} & /ws/alerts"]
    CA["Shared CrowdAnalyzer"]
    YOLO["YOLOv8 + ByteTrack"]
    GATE["GateCounter (Bottom-Center + Hysteresis)"]
    FALL["FallDetector (MediaPipe Pose + Bbox Fallback)"]
    CLIP["OpenCLIP ViT-B-32 + FAISS Index"]
    CAP["Venue Capacity State Machine"]
  end

  subgraph Storage["DATA_DIR (Google Drive / ./data)"]
    DB["SQLite crowd.db"]
    FS["uploads/ outputs/ snapshots/ thumbnails/ faiss/ demo_cache/"]
  end

  CAM -- "Binary JPEG (~8 FPS)" --> WS
  WS --> CA --> YOLO
  YOLO --> GATE
  YOLO --> FALL
  YOLO --> CLIP
  GATE --> CAP
  CAP -- "venue_status / alerts" --> WS
  WS -- "Compact Telemetry JSON" --> OV
  CA --> DB
  CA --> FS
```

## 2. Core Modules

- **Detection & Tracking (`crowd_density.py`, `core/tracker.py`)**: Uses shared `SharedYOLODetector` (`yolov8s.pt` live / `yolov8m.pt` batch, or `yolov8n.pt` in `LOW_POWER_MODE=1`) paired with `MultiObjectTracker` (ByteTrack/IoU association with track buffering).
- **Perspective-Normalized Speed (`crowd_density.py`)**: Computes displacement per track in **body-heights per second (`bh/s`)** so walking/running/stalled thresholds generalize without camera-specific homography calibration.
- **Spatial Density Heatmap (`crowd_density.py`)**: Builds Gaussian splat density fields downsampled to an `18x32` normalized grid (`density_grid`) rendered onto the browser canvas.
- **Virtual Gate Line Counter (`core/gate.py`)**: Tracks each person's normalized **bottom-center** `(cx, y2)` across a user-calibrated segment (`x1, y1, x2, y2, in_dx, in_dy, mirrored`) with a hysteresis band (`0.025`), multi-frame side confirmation (`confirm_frames=2`), and ~1 s ID-switch rescue.
- **Fall Detection (`core/fall.py`)**: Evaluates person crops periodically via MediaPipe Pose (torso angle, rapid hip/head vertical drop) plus bounding-box aspect-ratio flip and sustained lying duration (~2 s), debounced into one event per fall with JPEG snapshot evidence.
- **Appearance Person Search (`core/search.py`)**: Indexes OpenCLIP `ViT-B-32` embeddings once per second per track into tenant-isolated FAISS indices under `DATA_DIR/faiss/`, returning `0–100%` cosine match scores with ~5 s same-track deduplication and **no facial recognition**.
- **Venue Capacity Control (`core/db.py`, `core/live.py`)**: Calculates `inside = max(0, hall_baseline + gate_in - gate_out)` (default capacity `43`), manages `NORMAL` (`<80%`) / `WARNING` (`80–99%`) / `FULL` (`>=100%`) states, auto-resolves capacity alerts when occupancy drops, and feeds `/gate-display?token=...`.
