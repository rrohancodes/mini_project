# CrowdWatch — Neural Topology Mapping for Crowd Surge & Compression Mitigation

> **Real-time multi-camera crowd safety, gate counting, live venue capacity control, fall detection, and appearance-based person search** — built with **FastAPI + Vanilla JS + YOLOv8/ByteTrack + MediaPipe Pose + OpenCLIP/FAISS**, running on **Google Colab (T4 GPU + Google Drive)** over **Cloudflare HTTPS Tunnels** with zero Node/npm build steps.

---

## Table of Contents (Presentation Walkthrough)
1. [Problem & Solution Overview](#1-problem--solution-overview)
2. [Live Product Showcase (Screenshots)](#2-live-product-showcase-screenshots)
3. [System Architecture](#3-system-architecture)
4. [Real-Time Pipeline Flow (Sequence Diagram)](#4-real-time-pipeline-flow-sequence-diagram)
5. [Database Schema (Multi-Tenant SQLite)](#5-database-schema-multi-tenant-sqlite)
6. [How Each AI & Safety Module Works](#6-how-each-ai--safety-module-works)
7. [Tech Stack & Project Structure](#7-tech-stack--project-structure)
8. [API & WebSocket Overview](#8-api--websocket-overview)
9. [Verified Evaluation Results](#9-verified-evaluation-results)
10. [Quick Start (Colab T4 & Local)](#10-quick-start-colab-t4--local)
11. [Configuration, Limitations & Privacy](#11-configuration-limitations--privacy)
12. [Team & Acknowledgements](#12-team--acknowledgements)

---

## 1. Problem & Solution Overview

| Challenge in Venue & Event Safety | How CrowdWatch Solves It |
| :--- | :--- |
| **Static CCTV shows raw video without early surge warnings** | Computes live Gaussian crowd density heatmaps + perspective-normalized speed (`bh/s`) to detect compression, stalling, and surges early. |
| **Manual clickers & raw gate counters ignore people already inside** | Tracks `Total Inside = max(0, Hall Baseline + Gate IN - Gate OUT)` consistently across Dashboard, Analytics, Demo, and `/gate-display`. |
| **Delayed response to falls & medical incidents** | Runs MediaPipe Pose + sustained-lying heuristics on tracked crops to emit one debounced critical alert with JPEG snapshot evidence. |
| **Slow manual scrubbing when searching for a lost person** | Indexes OpenCLIP `ViT-B-32` appearance embeddings in FAISS (no facial recognition) and seeks directly to `1.5 s` before the match timestamp. |
| **Expensive cloud GPU servers for student/pilot demos** | Runs on a single shared T4 GPU on Google Colab with Google Drive persistence and instant cached **Replay Mode** fallback. |

---

## 2. Live Product Showcase (Screenshots)

| Landing Page | Live Dashboard & Venue Capacity | Gate Entrance Display (`/gate-display`) |
| :---: | :---: | :---: |
| ![Landing](docs/images/landing.png) | ![Dashboard](docs/images/dashboard.png) | ![Gate Display](docs/images/gate_display.png) |

| Stage 1: Live Webcam & Fall Alert | Stage 2A: Gate Counting (`Hall Base + IN − OUT`) | Stage 2B: Hall Density & Speed (`bh/s`) |
| :---: | :---: | :---: |
| ![Stage 1 Live Fall](docs/images/stage1_live_fall.jpg) | ![Stage 2 Gate Counting](docs/images/stage2_gate_counting.jpg) | ![Stage 3 Hall Density](docs/images/stage3_hall_density.jpg) |

| Stage 4: Appearance Person Search | Stage 5: Alerts & Venue Summary | Analytics (`#analytics` + Capacity Line) |
| :---: | :---: | :---: |
| ![Stage 4 Person Search](docs/images/stage4_person_search.jpg) | ![Stage 5 Alerts Summary](docs/images/stage5_alerts_summary.jpg) | ![Analytics Reports](docs/images/analytics_reports.jpg) |

| Live Dashboard & Venue Control | Read-Only Entrance Display (`/gate-display`) |
| :---: | :---: |
| ![Dashboard](docs/images/dashboard.png) | ![Gate Display](docs/images/gate_display.png) |

---

## 3. System Architecture

```mermaid
flowchart LR
    subgraph Browser["Browser SPA (HTTPS over Cloudflare Tunnel, Zero Build Step)"]
        WC["getUserMedia Webcam (~640px JPEG @ 8 fps)"]
        CV["Video + Canvas Overlay Sync (rVFC / rAF + DPR)"]
        UI["Dashboard · #demo · Cameras · Upload · Search · Alerts · Analytics"]
        GD["Read-Only /gate-display Sign"]
    end

    subgraph Server["FastAPI Backend (server.py)"]
        API["REST API (/api/*) + JWT Auth & Tenant Isolation"]
        DEMO["Stage 2 Demo Replay (HTTP 206 Range + Synced JSON)"]
        WSC["WS /ws/camera/{id} (Latest-Frame-Only Drop Slot)"]
        WSA["WS /ws/alerts (Alerts, Venue Status & KPI Push)"]
        JOB["FIFO Worker (Upload / Sample H.264 + CSV)"]
    end

    subgraph Engine["Unified CrowdAnalyzer (crowd_density.py + core/)"]
        YOLO["SharedYOLODetector (Thread Lock + OOM Fallback)"]
        TRK["Per-Camera MultiObjectTracker"]
        GATE["GateCounter (Bottom-Center + Hysteresis)"]
        FALL["FallDetector (MediaPipe Pose + BBox Fallback)"]
        CLIP["PersonIndexer (OpenCLIP ViT-B-32 + FAISS)"]
        CAP["Venue Capacity State Machine"]
    end

    subgraph Store["DATA_DIR (/content/drive/MyDrive/crowd_data or ./data)"]
        DB["SQLite crowd.db (9 Multi-Tenant Tables)"]
        FS["uploads/ · outputs/ · snapshots/ · thumbnails/ · faiss/ · demo_cache/"]
    end

    WC -->|"Binary JPEG"| WSC
    WSC -->|"Compact JSON"| CV
    DEMO -->|"MP4 + Keyframes"| CV
    WSC --> Engine
    JOB --> Engine
    GATE --> CAP
    CAP -->|"venue_status / alerts"| WSA
    WSA --> UI
    API --> GD
    UI --> API
    Engine --> DB
    Engine --> FS
```

---

## 4. Real-Time Pipeline Flow (Sequence Diagram)

```mermaid
sequenceDiagram
    participant Cam as Browser Webcam / Video
    participant WS as WS /ws/camera/{id}
    participant CA as CrowdAnalyzer
    participant Gate as GateCounter & Capacity
    participant Hub as WS /ws/alerts
    participant UI as Dashboard & /gate-display

    Cam->>WS: Send JPEG frame (~8 fps)
    Note over WS: Latest-frame-only slot drops stale frames
    WS->>CA: process_bgr_frame(frame)
    CA->>CA: YOLOv8 + ByteTrack + Density Grid + bh/s Speed
    CA->>CA: FallDetector (every 4 frames) & PersonIndexer (1/sec)
    CA->>Gate: Update bottom-center crossings (IN / OUT)
    Gate->>Gate: inside = max(0, hall_baseline + IN - OUT)
    alt Occupancy >= 100% or Fall Detected
        Gate->>Hub: Create/dedupe alert + broadcast venue_status
        Hub->>UI: Push alert toast + update /gate-display to VENUE FULL
    end
    CA-->>WS: Compact telemetry JSON (boxes, grid, gate, venue_inside)
    WS-->>UI: Render DPR-scaled Canvas overlay
```

---

## 5. Database Schema (Multi-Tenant SQLite)

Every table is strictly scoped by `company_id` (`core/db.py`), with non-destructive migrations run automatically on startup via `init_db()`.

```mermaid
erDiagram
    companies ||--o{ users : "employs"
    companies ||--o{ cameras : "owns"
    companies ||--o{ jobs : "processes"
    companies ||--o{ alerts : "receives"
    companies ||--o{ occupancy_samples : "records"
    companies ||--o{ people_index : "indexes"
    companies ||--o{ venue_audit_log : "audits"
    jobs ||--o{ alert_events : "emits"

    companies {
        TEXT id PK
        TEXT name
        TEXT slug
        INTEGER default_capacity
        INTEGER starting_count
        INTEGER hall_baseline_latched
        INTEGER mismatch_tolerance
        TEXT display_token
        TEXT created_at
    }

    users {
        TEXT id PK
        TEXT company_id FK
        TEXT email
        TEXT full_name
        TEXT password_hash
        TEXT role
    }

    cameras {
        TEXT id PK
        TEXT company_id FK
        TEXT name
        TEXT role
        TEXT source_type
        TEXT source_ref
        TEXT counting_line_json
        INTEGER capacity
        REAL conf
        REAL fall_sensitivity
        TEXT status
        TEXT latest_metrics_json
    }

    jobs {
        TEXT id PK
        TEXT company_id FK
        TEXT filename
        TEXT sha256
        TEXT status
        INTEGER max_people
        REAL peak_density
        TEXT risk_level
        TEXT role
        INTEGER gate_in
        INTEGER gate_out
    }

    alert_events {
        INTEGER id PK
        TEXT job_id FK
        TEXT company_id FK
        REAL time_s
        TEXT alert
        TEXT state
        REAL peak_density
    }

    alerts {
        TEXT id PK
        TEXT company_id FK
        TEXT camera_id
        TEXT job_id
        TEXT alert_type
        TEXT severity
        TEXT message
        TEXT status
        TEXT snapshot_path
        INTEGER occurrence_count
        TEXT last_seen_at
    }

    occupancy_samples {
        INTEGER id PK
        TEXT company_id FK
        TEXT camera_id
        TEXT job_id
        TEXT timestamp
        INTEGER headcount
        REAL peak_density
        INTEGER gate_in
        INTEGER gate_out
        INTEGER gate_inside
    }

    people_index {
        INTEGER id PK
        INTEGER vector_id
        TEXT company_id FK
        TEXT source_type
        TEXT source_role
        TEXT source_name
        INTEGER track_id
        REAL timestamp_s
        TEXT bbox_json
        TEXT thumbnail_path
    }

    venue_audit_log {
        TEXT id PK
        TEXT company_id FK
        TEXT actor_email
        TEXT action
        TEXT old_value
        TEXT new_value
        TEXT reason
        TEXT created_at
    }
```

---

## 6. How Each AI & Safety Module Works

1. **Detection & Tracking (`crowd_density.py`, `core/tracker.py`)**:
   - Shares one thread-locked `SharedYOLODetector` (`yolov8s.pt` live / `yolov8m.pt` batch, or `yolov8n.pt` when `LOW_POWER_MODE=1`) with automatic OOM `imgsz` step-down, paired with per-camera `MultiObjectTracker` state.
2. **Perspective-Normalized Speed (`bh/s`) & Gaussian Density (`crowd_density.py`)**:
   - Measures track displacement normalized by each person's bounding-box height (`body-heights/sec`) and accumulates Gaussian splats into an `18x32` normalized density grid.
3. **Virtual Gate Line Counter (`core/gate.py`)**:
   - Projects each tracked person's **bottom-center** `(cx, y2)` onto the calibrated segment (`x1, y1, x2, y2, in_dx, in_dy, mirrored`), applies a `0.025` normalized hysteresis band, requires `confirm_frames=2` on the new side, and bridges ~1 s ID switches.
4. **Live Venue Capacity Control (`core/db.py`, `core/live.py`)**:
   - Computes `inside = max(0, hall_baseline + gate_in - gate_out)` across Dashboard, Demo, Analytics, CSV exports, and `/gate-display?token=...`. Default capacity is `43`, with `NORMAL` (`<80%`), `WARNING` (`80–99%`), and `FULL` (`>=100%`) states plus automatic resolution when occupancy drops.
5. **Fall Detection (`core/fall.py`)**:
   - Runs MediaPipe Pose on up to 4 crops every 4 frames, combining torso angle, rapid vertical drop, bbox aspect-ratio flip, and ~2 s sustained lying duration (with bbox-only fallback for small/occluded crops), debounced to one critical alert + snapshot per fall.
6. **Appearance Person Search (`core/search.py`)**:
   - Encodes tracked-person crops once per second via OpenCLIP `ViT-B-32` into tenant-isolated FAISS `IndexFlatIP` files under `DATA_DIR/faiss/`, deduplicates same-track hits within ~5 s, and seeks playback `1.5 s` early after `loadedmetadata`. **No facial recognition is used.**
7. **Overlay Sync (`static/js/overlay.js`)**:
   - Uses `requestVideoFrameCallback` (`rAF` fallback), binary-search `interpolateOverlayFrame()`, and `ResizeObserver` + `devicePixelRatio` canvas sizing.

---

## 7. Tech Stack & Project Structure

| Layer | Technology |
| :--- | :--- |
| **Backend & Real-Time** | Python, FastAPI, Uvicorn, WebSockets, SQLite |
| **Computer Vision** | Ultralytics YOLOv8, ByteTrack/IoU Tracker, MediaPipe Pose, OpenCLIP (`ViT-B-32`), FAISS, OpenCV, FFmpeg (`H.264 +faststart`) |
| **Frontend** | Vanilla ES Modules (zero Node/npm build), HTML5 Video + Canvas, Chart.js |
| **Deployment** | Google Colab (T4 GPU), Google Drive (`DATA_DIR`), Cloudflare Quick Tunnel |

```text
MINI/
├── server.py                # FastAPI REST + WebSocket server & background job worker
├── crowd_density.py         # Unified CrowdAnalyzer, SharedYOLODetector, density & speed
├── prepare_demo.py          # Pre-analyzes Hall (baseline) + Gate into DATA_DIR/demo_cache
├── preflight.py             # Environment, GPU, weights, FFmpeg, Drive & port audit
├── selftest.py              # 12-check automated test suite + headless Chrome CDP QA
├── evaluate.py              # Generates results/evaluation.md & results/evaluation.json
├── benchmark.py             # Stage-by-stage ms/FPS latency benchmark
├── core/
│   ├── config.py            # .env loader, DATA_DIR/Drive resolution, JWT secret persistence
│   ├── auth.py              # JWT & bcrypt authentication + login throttling
│   ├── db.py                # Multi-tenant SQLite schema, migrations & venue audit log
│   ├── gate.py              # Bottom-center line crossing + hysteresis + ID-switch bridge
│   ├── fall.py              # MediaPipe Pose + bbox fallback fall detector
│   ├── search.py            # OpenCLIP + FAISS appearance indexer & search
│   ├── live.py              # CameraSession, AlertPushHub, capacity state machine
│   └── analytics.py         # Unified occupancy series, hourly traffic & CSV export
├── static/                  # Zero-build SPA (index.html, login.html, app.html, gate_display.html, js/)
├── docs/                    # ARCHITECTURE.md, API.md, DEMO_SCRIPT.md, TROUBLESHOOTING.md, LIMITATIONS.md, images/
├── results/                 # evaluation.md & evaluation.json
├── tests/test_crowdwatch.py # Unit & E2E integration tests
├── colab_run.ipynb          # Top-to-bottom Colab T4 + Cloudflare launcher
└── .env.example             # Configuration template
```

---

## 8. API & WebSocket Overview

Full specification in [docs/API.md](docs/API.md).

| Area | Key Endpoints |
| :--- | :--- |
| **Auth & Settings** | `GET /api/info`, `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`, `PATCH /api/auth/settings` |
| **Cameras & Calibration** | `GET/POST /api/cameras`, `PATCH/DELETE /api/cameras/{id}`, `GET /api/cameras/{id}/gate-events` |
| **Live Venue Capacity** | `GET /api/venue/status`, `GET/PUT /api/venue/capacity`, `POST /api/venue/adjust`, `POST /api/venue/sync-hall-baseline`, `POST /api/venue/reset`, `POST /api/venue/simulate-gate-in`, `GET /api/venue/audit`, `GET /gate-display?token=...`, `GET /api/venue/display?token=...` |
| **Uploads, Search & Alerts** | `POST /api/upload`, `POST /api/sample`, `GET /api/jobs/{id}/video`, `GET /api/jobs/{id}/alerts.csv`, `POST /api/search`, `GET/PATCH /api/alerts`, `GET /api/analytics/summary.csv` |
| **Demo & WebSockets** | `GET /api/demo/status`, `POST /api/demo/load`, `POST /api/demo/preanalyze`, `GET /api/demo/video/{gate\|hall}`, `GET /api/demo/overlays/{gate\|hall}`, `WS /ws/camera/{id}`, `WS /ws/alerts` |

---

## 9. Verified Evaluation Results

Measured outputs stored in [results/evaluation.md](results/evaluation.md) and [results/evaluation.json](results/evaluation.json):

- **Latest Local Verification (`MOCK / CPU` + Headless Chrome CDP):**
  - `python preflight.py --mock`: **8/8 PASS** *(Real GPU check `python preflight.py`: **6/8 PASS** locally; GPU/ML libraries run on Colab T4)*
  - `python -m unittest -v tests/test_crowdwatch.py`: **7/7 OK** (`10.353s`)
  - `python selftest.py --mock`: **12/12 PASS** (`chrome-cdp: exc=0, console_err=0, net_fail=0, toasts=0, max_stack=0, bbox_err=0.0`)
  - `python evaluate.py --mock`:
    - `gate.mp4`: `IN=16, OUT=16, inside=12` (seeded from Hall baseline `12`)
    - `hall.mp4`: `max_headcount=17`, `risk=CRITICAL`, `fall_alerts=1`
    - Dual-camera concurrent WebSocket (`Gate + Hall`): `36.8 ms / 55.6 ms` average latency
- **Real Colab T4 GPU Run:** Execute `!python3 preflight.py && python3 selftest.py` and `!python3 evaluate.py` inside [colab_run.ipynb](colab_run.ipynb) to populate real YOLOv8 + MediaPipe + OpenCLIP metrics.

---

## 10. Quick Start (Colab T4 & Local)

### Option A: Google Colab (T4 GPU, 5 Minutes)
1. Open [colab_run.ipynb](colab_run.ipynb) and select **Runtime -> Change runtime type -> T4 GPU**.
2. Run **Steps 1–7** in order (`nvidia-smi` -> Mount Drive -> Pull repo & `pip install` -> `preflight.py && selftest.py` -> `prepare_demo.py` -> Start `server.py` -> Start Cloudflare Quick Tunnel).
3. Open the printed `https://*.trycloudflare.com/app#demo` URL, sign in (`demo@crowdwatch.ai` / `demo123`), and follow [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md).

> [!IMPORTANT]
> Keep the Colab browser tab active during presentations so Colab does not idle-disconnect.

### Option B: Local Real Inference (Full YOLOv8 + MediaPipe + OpenCLIP Pipeline)
1. **Create a virtual environment & install dependencies** *(Python 3.10–3.12 recommended; if you have an NVIDIA GPU, install CUDA-enabled PyTorch first from pytorch.org)*:
   ```bash
   python -m venv .venv
   # Windows PowerShell: .venv\Scripts\Activate.ps1   |   Linux/macOS: source .venv/bin/activate
   pip install --upgrade pip
   pip install -r requirements.txt
   ```
2. **Configure environment (optional):**
   ```bash
   cp .env.example .env   # On Windows: copy .env.example .env
   ```
   *(On CPU-only machines without an NVIDIA GPU, set `LOW_POWER_MODE=1` in `.env` to use `yolov8n.pt` @ `480px`.)*
3. **Verify models, weights, FFmpeg & demo videos:**
   ```bash
   python preflight.py
   python selftest.py
   ```
4. **Pre-analyze demo footage & start the server:**
   ```bash
   python prepare_demo.py --reanalyze
   python server.py --port 8000
   ```
5. Open `http://localhost:8000/app#demo` in Chrome/Edge (`demo@crowdwatch.ai` / `demo123`, or register a new organization).

### Option C: Local Lightweight `--mock` Mode (No GPU / ML Weights Required)
```bash
python preflight.py --mock
python prepare_demo.py --mock --reanalyze
python server.py --mock --port 8000
```
Open `http://localhost:8000/app#demo`.

---

## 11. Configuration, Limitations & Privacy

- **Configuration:** Copy [`.env.example`](.env.example) to `.env` to set `DATA_DIR`, `DEMO_VIDEOS_DIR`, `DEMO_MODE`, `LOW_POWER_MODE`, `MAX_UPLOAD_MB`, model weights, and thresholds.
- **Privacy & Safety:**
  - Person Search is **strictly appearance-based** (clothing/color/posture via OpenCLIP) — **no facial recognition**.
  - Capacity alerts and `/gate-display` signage are **advisory only** and do not physically block entry.
- **Troubleshooting & Limitations:** See [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) (15 Colab/tunnel fixes) and [docs/LIMITATIONS.md](docs/LIMITATIONS.md).

---

## 12. Team & Acknowledgements

- **Team Members:** Aditya Jha, Mayank Chopra, Rohan Kumar, Saurav Prasad Verma
- **Project Guide:** Mr. J Kumara Swamy
- **Institution:** Siddaganga Institute of Technology, Tumkur
- **Changelog:** [CHANGELOG.md](CHANGELOG.md)
