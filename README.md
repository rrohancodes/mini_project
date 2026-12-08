# CrowdWatch — Neural Topology Mapping for Crowd Surge & Compression Mitigation

**CrowdWatch** is a multi-tenant real-time crowd safety, gate-counting, fall-detection, and appearance-based person search platform built for **Google Colab (free-tier T4 GPU + Google Drive persistence)** and exposed securely over HTTPS via **Cloudflare Quick Tunnels**, with **zero Node/npm build steps** (vanilla ES modules + Chart.js).

All existing batch video analysis capabilities (YOLOv8 + ByteTrack density heatmaps, body-height-normalized speed `bh/s`, SHA-256 caching, HTTP `206` Range streaming, CSV export, and `--mock` CPU demo mode) run through one unified in-process `CrowdAnalyzer` engine alongside live multi-camera WebSocket telemetry and a Two-Stage Presenter Demo.

### Documentation & Release Assets
- [Architecture (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md) · [API Reference (`docs/API.md`)](docs/API.md) · [Troubleshooting (`docs/TROUBLESHOOTING.md`)](docs/TROUBLESHOOTING.md)
- [Demo Script (`docs/DEMO_SCRIPT.md`)](docs/DEMO_SCRIPT.md) · [Known Limitations (`docs/LIMITATIONS.md`)](docs/LIMITATIONS.md) · [Evaluation Report (`results/evaluation.md`)](results/evaluation.md) · [Changelog (`CHANGELOG.md`)](CHANGELOG.md)

### Screenshots
| Landing | Live Dashboard & Capacity | Gate Display (`/gate-display`) |
| :---: | :---: | :---: |
| ![Landing](docs/images/landing.png) | ![Dashboard](docs/images/dashboard.png) | ![Gate Display](docs/images/gate_display.png) |

| Guided Demo (`Play Both`) | Person Search (`Jump to timestamp`) |
| :---: | :---: |
| ![Demo](docs/images/demo.png) | ![Search](docs/images/search.png) |

---

## System Architecture

```mermaid
flowchart LR
    subgraph Browser["Browser UI (HTTPS over Cloudflare Tunnel, Zero Build Step)"]
        WC["getUserMedia Webcam<br/>(~640px JPEG @ 8 fps)"]
        CV["Full-FPS &lt;video&gt; +<br/>Transparent &lt;canvas&gt; Overlay"]
        UI["CrowdWatch SPA<br/>Dashboard · #demo · Cameras · Upload<br/>Search · Alerts · Analytics · Settings"]
    end

    subgraph Server["FastAPI Backend (server.py)"]
        API["REST API (/api/*)<br/>JWT Auth + company_id Isolation"]
        DEMO["Stage 2 Demo Replay<br/>Range 206 Video + Synced JSON"]
        WSC["WS /ws/camera/{id}<br/>Latest-Frame-Only Drop Slot"]
        WSA["WS /ws/alerts<br/>Per-Company Alert + KPI Push"]
        JOB["Single FIFO Worker<br/>Upload / Sample Batch Analysis"]
    end

    subgraph Engine["Unified CrowdAnalyzer (crowd_density.py + core/)"]
        YOLO["SharedYOLODetector<br/>Global Thread Lock + OOM imgsz Fallback"]
        TRK["Per-Camera MultiObjectTracker<br/>Isolated ByteTrack-style State"]
        GATE["GateCounter<br/>2-Pt Normalized Line + Hysteresis"]
        FALL["FallDetector<br/>Throttled MediaPipe Pose + BBox Fallback"]
        CLIP["PersonIndexer<br/>Lazy OpenCLIP ViT-B-32 Embeddings"]
    end

    subgraph Store["DATA_DIR (/content/drive/MyDrive/crowd_data or ./data)"]
        DB["crowd.db (SQLite)<br/>Multi-Tenant Tables"]
        FAISS["faiss/ (IndexFlatIP + .npy fallback)"]
        FILES["uploads/ · outputs/ · snapshots/ · thumbnails/ · demo_cache/"]
    end

    WC -->|JPEG Binary / Base64| WSC
    WSC -->|Compact JSON Telemetry| CV
    DEMO -->|Range 206 MP4 + Overlay Keyframes| CV
    WSA -->|Real-Time Alerts & KPIs| UI
    UI --> API
    WSC --> Engine
    JOB --> Engine
    YOLO --> TRK --> GATE & FALL & CLIP
    Engine --> Store
    API --> Store
```

### Core Engineering Guarantees
1. **Single In-Process Engine (`CrowdAnalyzer`)**: Live WebSocket cameras, simulated cameras, batch video uploads (`_execute_video_job` in both real & `--mock` modes), `prepare_demo.py`, and CLI runs (`crowd_density.py`) all execute `CrowdAnalyzer` with zero duplicated analytics logic.
2. **Bounded Latency on Colab T4**: Webcams push downscaled JPEG frames (~640px wide, ~8 fps) over WebSockets. `CameraSession` stores only one **latest-frame slot** per camera, dropping older queued frames whenever GPU inference lags, while the browser plays its local `<video>` smoothly and renders overlays onto `<canvas>`.
3. **One Shared GPU Model**: `SharedYOLODetector` guards a single YOLO model instance behind `_infer_lock` across 2+ concurrent cameras, automatically retrying at half `imgsz` if CUDA OOM occurs, while each camera keeps an isolated `MultiObjectTracker`.
4. **Stage 2 Pre-Analyzed Range Replay**: `prepare_demo.py` caches overlay keyframes (`DATA_DIR/demo_cache/*_replay.json`), timestamped snapshots, alerts, and OpenCLIP embeddings so `#demo` replays recorded gate/hall demos over HTTP `206` Range requests aligned cleanly with `video.currentTime`.
5. **Strict Multi-Tenant Isolation**: Every table includes `company_id`, JWT tokens bind users to `company_id`, SHA-256 upload caches include tenant + thresholds in cache keys, and simulated camera video paths (`resolve_simulated_video`) cannot access another tenant's uploads.

---

## Repository Structure & Front-End Architecture

```text
.
├── crowd_density.py          # Reusable CrowdAnalyzer, SharedYOLODetector & CLI entrypoint
├── server.py                 # FastAPI backend, REST routes, WebSockets, FIFO worker, Demo & Favicon routes
├── prepare_demo.py           # Pre-analyzes demo_videos/{gate,hall}.mp4 into cached JSON + alerts + CLIP index
├── seed_demo.py              # Seeds Demo Venue (`demo@crowdwatch.ai` / `demo123`) & Stage 2 cameras
├── selftest.py               # 12-check automated headless verification harness (`--mock` or GPU)
├── benchmark.py              # Stage-by-stage latency & FPS profiler
├── test_api.py               # Authenticated REST/Range/Cache integration smoke test
├── colab_run.ipynb           # Top-to-bottom Colab T4 GPU + Drive + selftest + Cloudflared notebook
├── requirements.txt          # Single-pip dependency specification for Colab & CPU hosts
├── demo_videos/              # Stage 2 gate.mp4 & hall.mp4 (+ README.md & optional ground_truth.json)
├── core/
│   ├── config.py             # DATA_DIR & DEMO_VIDEOS_DIR resolution, persistent JWT secret
│   ├── auth.py               # HS256 JWT helpers, bcrypt password hashing, LoginThrottle
│   ├── db.py                 # Multi-tenant SQLite schema, idempotent migrations, scoped queries
│   ├── tracker.py            # Per-camera two-stage ByteTrack-style MultiObjectTracker
│   ├── gate.py               # Virtual counting line + hysteresis + 12-frame ID-switch rescue
│   ├── fall.py               # Throttled MediaPipe Pose fall detector + bounding-box heuristic fallback
│   ├── search.py             # Lazy OpenCLIP ViT-B-32 embedder + FAISS IndexFlatIP / .npy store
│   ├── analytics.py          # Occupancy series, hourly traffic, gate-vs-hall mismatch, CSV export
│   └── live.py               # CameraSession latest-frame slot, AlertPushHub, offline watchdog
├── static/
│   ├── favicon.svg / .ico / -32.png / apple-touch-icon.png
│   ├── index.html            # Hero "What will you monitor?", Live Camera Proof CTA, feature & preview strip
│   ├── login.html            # Workspace sign-in / registration + Demo Venue button
│   ├── app.html              # Authenticated CrowdWatch shell with slim dark icon rail
│   ├── css/theme.css         # #1A1B1B / #232525 / #F26B1D CrowdWatch design system
│   └── js/
│       ├── auth.js           # Token & company metadata persistence
│       ├── api.js            # Authenticated fetch wrappers, `?token=` media signer, critical audio toast
│       ├── ws.js             # CameraWSClient (with RTT latency ms measurement) & AlertsWSClient
│       ├── camera.js         # Browser device enumeration & ~640px JPEG getUserMedia streamer
│       ├── overlay.js        # Object-contain aligned `<canvas>` renderer (boxes, grid, line, skeleton)
│       ├── router.js         # Hash SPA router, dynamic per-page titles, notification dot, global search
│       └── pages/            # dashboard.js, demo.js, cameras.js, upload.js, search.js, alerts.js, analytics.js, settings.js
└── tests/
    └── test_crowdwatch.py    # Unit & E2E tests (Gate, Fall, Search, Tenancy, Schema Migration, WS E2E)
```

---

## Multi-Tenant Database Schema (`crowd.db`)

| Table | Purpose | Key Columns & Scoping |
| :--- | :--- | :--- |
| `companies` | Tenant workspaces & default thresholds | `id`, `name`, `slug`, `default_capacity`, `default_density_alert`, `default_conf`, `default_fall_sensitivity` |
| `users` | Authenticated operator accounts | `id`, `company_id`, `email`, `full_name`, `password_hash`, `role` |
| `cameras` | Gate & Hall camera definitions + runtime metrics | `id`, `company_id`, `name`, `role`, `source_type`, `source_ref`, `counting_line_json`, `capacity`, `conf`, `fall_sensitivity`, `status`, `last_frame_at`, `latest_metrics_json` |
| `jobs` | Uploaded / sample video processing jobs & cache | `id`, `company_id`, `filename`, `sha256`, `status`, `max_people`, `peak_density`, `median_speed`, `risk_level`, `role`, `gate_in`, `gate_out`, `total_ids` |
| `alert_events` | Detailed per-job timeline transitions | `id`, `job_id`, `company_id`, `time_s`, `alert`, `state`, `peak_density`, `hotspot_people`, `median_speed_bh` |
| `alerts` | Unified alerts across live & batch sources | `id`, `company_id`, `camera_id`, `job_id`, `source_name`, `alert_type`, `severity`, `status` (`new`/`ack`/`resolved`), `snapshot_path` |
| `occupancy_samples` | Periodic telemetry & gate counter history | `id`, `company_id`, `camera_id`, `job_id`, `timestamp`, `headcount`, `peak_density`, `median_speed`, `gate_in`, `gate_out`, `gate_inside` |
| `people_index` | Metadata rows aligned with FAISS `vector_id`s | `id`, `vector_id`, `company_id`, `source_type`, `camera_id`, `job_id`, `source_name`, `track_id`, `timestamp_s`, `wall_time`, `bbox_json`, `thumbnail_path`, `mock_tags` |

---

## REST & WebSocket API

### REST Endpoints

| Method & Path | Auth | Description |
| :--- | :---: | :--- |
| `GET /`, `/login`, `/app`, `/favicon.ico` | Public | Landing, Login/Register, SPA workspace shell, SVG/PNG/ICO favicons |
| `GET /api/info` | Public | Runtime capabilities (`mock`, `device`, `model`, `data_dir`, privacy notice) |
| `POST /api/auth/register`, `login`, `GET /me`, `PATCH /settings` | Mixed | Tenant onboarding, throttled login (HTTP 429 on brute force), workspace settings |
| `GET/POST /api/cameras`, `PATCH/DELETE /api/cameras/{id}` | JWT | Company-scoped Gate/Hall camera configuration |
| `GET /api/cameras/{id}/video` | JWT / `?token=` | HTTP `206` Range playback for company-owned simulated cameras |
| `POST /api/upload`, `POST /api/sample` | JWT | Queue batch analysis via `CrowdAnalyzer` with tenant-scoped SHA-256 cache |
| `GET /api/jobs/{id}`, `/video`, `/results`, `/alerts.csv`, `GET /api/history` | JWT | Job status, HTTP `206` Range stream, full timeline JSON, CSV export, archive |
| `POST /api/search` | JWT | Appearance search (`{query, source_filter, top_k}`) returning `match_score` (0–100%), timestamps & privacy notice |
| `GET /api/snapshots/{alert_id}`, `GET /api/snapshots/thumb/{name}` | JWT / `?token=` | Strictly tenant-verified alert snapshots and search thumbnails |
| `GET /api/alerts`, `PATCH /api/alerts/{id}` | JWT | List alerts and transition `new` -> `ack` -> `resolved` |
| `GET /api/analytics/{occupancy|traffic|summary|summary.csv}`, `/api/export` | JWT | Time-series occupancy, hourly Gate flow, Gate vs Hall mismatch flag & CSV export |
| `GET /api/demo/status`, `POST /load`, `POST /preanalyze` | JWT | Inspect, load, and background pre-analyze Stage 2 demo footage |
| `GET /api/demo/video/{gate|hall}`, `GET /api/demo/overlays/{gate|hall}` | JWT | HTTP `206` Range Stage 2 video + cached timestamp-synchronized overlay JSON |

### WebSocket Contracts

#### `WS /ws/camera/{camera_id}?token=<jwt>&stream=1&mode=auto`
- **Client -> Server**: binary JPEG frames (or JSON `{"type": "frame", "jpeg_b64": "..."}`) when `source_type == "webcam"` or `mode == "push"`.
- **Server -> Client (`type: "telemetry"`)**:
```json
{
  "type": "telemetry",
  "camera_id": "cam_xxx",
  "role": "gate",
  "frame_no": 42,
  "timestamp_s": 4.2,
  "count": 14,
  "total_ids": 19,
  "capacity": 50,
  "occupancy_ratio": 0.28,
  "peak_density": 0.34,
  "risk_level": "MEDIUM",
  "median_speed": 0.62,
  "fps": 11.4,
  "boxes": [{"id": 3, "norm_bbox": [0.12, 0.24, 0.22, 0.78], "speed_bh": 0.55, "falling": false}],
  "pose_keypoints": [{"track_id": 3, "points": [[0.17, 0.30], "..."], "angle": 12.4}],
  "density_grid": [[0.0, 0.12, "..."]],
  "gate": {"in": 18, "out": 4, "inside": 14, "net": 14},
  "active_alerts": [],
  "dropped_frames": 0,
  "oom_recovered": false
}
```
#### `WS /ws/alerts?token=<jwt>`
- Sends `{"type": "init", "alerts": [...], "summary": {...}}` on connect and real-time `alert`, `alert_updated`, and `kpi` broadcasts (including `camera_offline` watchdog events).

---

## Google Colab & Two-Stage Presentation Guide

### 1. Running on Google Colab
1. Open [colab_run.ipynb](file:///c:/Users/USER/OneDrive/Desktop/MINI/colab_run.ipynb) in Google Colab and choose **Runtime -> Change runtime type -> T4 GPU**.
2. Execute cells top-to-bottom:
   - **Step 1**: Verify T4 GPU (`nvidia-smi`).
   - **Step 2** *(optional)*: Mount Google Drive so `DATA_DIR` persists under `/content/drive/MyDrive/crowd_data` and large demo clips can live in `/content/drive/MyDrive/crowd_demo_videos`.
   - **Step 3**: Clone/pull repo and `pip install -r requirements.txt`.
   - **Step 4**: Run `python3 selftest.py` to inspect the 12-check GPU audit table.
   - **Step 5**: Run `python3 prepare_demo.py` to pre-analyze `demo_videos/gate.mp4` and `demo_videos/hall.mp4` (`test.mp4` fallback if omitted).
   - **Step 6 & 7**: Launch `server.py` + Cloudflare Quick Tunnel and open the printed `https://*.trycloudflare.com/app#demo` URL.

> [!IMPORTANT]
> Keep the Colab browser tab active so Colab does not idle-disconnect, and expect a fresh `*.trycloudflare.com` HTTPS URL each session (HTTPS is required by Chrome/iOS/Android for `getUserMedia` camera access).

### 2. Recording Demo Videos (`demo_videos/`)
See [`demo_videos/README.md`](file:///c:/Users/USER/OneDrive/Desktop/MINI/demo_videos/README.md) for recording specs (`720p`, `25–30 fps`, `60–120 s`, under `~50 MB`, H.264 `.mp4`, optional `ground_truth.json` and `DEMO_VIDEOS_DIR` env override).

### 3. Presenting the Two-Stage Guided Demo (`#demo`)
Sign in (`demo@crowdwatch.ai` / `demo123`) and click **Live Camera Proof & Guided Demo** (or open `/app#demo`):
- **Step 1 — Live Camera Proof**: Start laptop webcam (`getUserMedia`), inspect live boxes, IDs, heatmap, optional fall skeleton, FPS & latency ms. (Optionally open a second tab/phone on Dashboard for simultaneous 2-camera streaming.)
- **Step 2 — Gate Counting**: Play pre-analyzed `Main Gate` over HTTP Range with synced counting-line overlays and `IN` / `OUT` / `inside` counts.
- **Step 3 — Hall Density & Fall Alert**: Play `Main Hall` with spatial density grid, speed (`bh/s`), occupancy vs capacity warnings, and fall snapshots.
- **Step 4 — Person Search**: Query `"man in red hoodie"` (no face recognition), review `0–100%` match scores, and click **Jump to timestamp**.
- **Step 5 — Alerts & Analytics**: Acknowledge/resolve alerts, inspect Gate vs Hall mismatch & charts, and **Export CSV**.

### 4. Live Venue Capacity Control & `/gate-display`
- **Dashboard & Settings**: Default venue capacity is `43` (editable inline via `PUT /api/venue/capacity`). Total venue occupancy is calculated consistently across Dashboard, Demo, Analytics, CSV exports, and `/gate-display` as `inside = max(0, hall_baseline + gate_in - gate_out)` — automatically seeded from initial Hall headcount (or editable via `Hall Baseline` / `Sync Hall`), adding people entering IN at the gate and subtracting people exiting OUT. Manual `+1` / `-1` / `Reset` actions are logged to `venue_audit_log`, with a progress bar (`<80%` green `NORMAL`, `80–99%` amber `WARNING`, `>=100%` red `FULL`).
- **Auto-Resolved Alerts**: Crossing `>=100%` creates/deduplicates an `over_capacity` alert; dropping below capacity auto-resolves it.
- **Read-Only Second Screen**: Open `/gate-display?token=<display_token>` (linked from the Dashboard) on a gate tablet for a giant green **ENTRY OPEN — X spots left** / red **ENTRY CLOSED — VENUE FULL** sign.
- **Advisory Notice**: All capacity alerts and signage are **advisory only** and do not physically block entry.
- **Calibrate Gate & Synced Overlays**: `#cameras` -> **Calibrate Gate** lets you drag P1/P2 & flip `mirrored` direction over `gate.mp4` with hysteresis band, track trails, event thumbnails, and manual ground-truth comparison; `#demo` and `#search` use `requestVideoFrameCallback` + `interpolateOverlayFrame` + DPR canvas scaling for frame-accurate box alignment.

---

## Automated Verification, Benchmarking & Tuning

```bash
python selftest.py --mock                    # Full 12-check CPU simulation self-test table
python selftest.py                           # Full GPU inference verification (on Colab T4)
python prepare_demo.py [--mock] [--reanalyze]
python -m unittest -v tests/test_crowdwatch.py
python test_api.py                           # Against running server on port 8000
python benchmark.py --frames 50 [--mock]     # Stage-by-stage ms/FPS telemetry
```

### Tuning Guide
- **`conf` (`0.25` live / `0.15` upload)**: Increase to `0.35` to cut background false positives; lower to `0.15–0.20` for dense small overhead targets.
- **Counting Line**: Drag P1/P2 in `#cameras` so the line crosses clean walkway mid-sections with ~`0.025` normalized hysteresis.
- **Hall `capacity` & `density_alert`**: Triggers amber warning at `80%` capacity and red breach at `>= 100%` capacity, plus adaptive Gaussian hotspot saturation (`density_alert`, default `0.66`).
- **`fall_sensitivity` (`0.60`)**: Tunes required sustained lying duration (~`1.2s–2.4s`), torso horizontal angle, and aspect-ratio flip.
- **Live capture FPS / `imgsz`**: Browser sends `~8 fps` @ `640px` (`yolov8s.pt` in live mode) for `>= 10` processed fps across 2 concurrent T4 cameras.

---

## Honest Known Limitations
- **CLIP Appearance Search**: OpenCLIP `ViT-B-32` matches visual clothing/posture descriptors only (**no facial recognition**). Normalized `0–100%` `match_score` values are comparative similarity rankings rather than calibrated probabilities; lighting shifts and similar outfits can yield false positives.
- **MediaPipe Pose on Small / Occluded Crops**: Below ~64px height or in heavy crowd overlap, MediaPipe landmarks may not resolve and `FallDetector` falls back to bounding-box aspect + drop heuristics, where sitting/crouching near the floor can resemble a fall without careful `fall_sensitivity` calibration.
- **Tunnel Latency & Colab Quotas**: Free Cloudflare Quick Tunnel bandwidth varies by network, and Colab free-tier T4 runtimes hibernate if the tab closes or stays idle.
- **CPU `--mock` Mode**: Replaces GPU detection/pose/CLIP models with deterministic synthetic pedestrians and HSV histograms for hardware-free verification.

---

## Configuration (`.env.example`)
Copy `.env.example` to `.env` to override defaults (`JWT_SECRET`, `DATA_DIR`, `DEMO_VIDEOS_DIR`, `DEMO_MODE`, `LOW_POWER_MODE`, `MAX_UPLOAD_MB`, `CROWDWATCH_MODEL`, `CROWDWATCH_LIVE_MODEL`, `CROWDWATCH_PORT`). When `JWT_SECRET` is omitted, a random secret is generated and persisted under `DATA_DIR/.jwt_secret`.

---

## Measured Results (`results/evaluation.md`)
- **Latest Verified Local Run (`MOCK / CPU`):**
  - `preflight.py --mock`: **8/8 PASS** (`preflight.py` real GPU: **6/8 PASS**, GPU/ML packages pending Colab T4)
  - `selftest.py --mock`: **12/12 PASS** (headless Chrome CDP: `exc=0, console_err=0, net_fail=0, toasts=0, bbox_err=0.0`)
  - `evaluate.py --mock` on `gate.mp4` + `hall.mp4`: Hall baseline `12`, Gate `IN=16, OUT=16, inside=12`, Fall alerts `1`, Dual-camera WS `36.8 ms / 55.6 ms` latency.
  - Real T4 GPU accuracy & latency numbers are populated by running `python3 evaluate.py` in [colab_run.ipynb](colab_run.ipynb).

---

## Team & Acknowledgements
- **Team:** Aditya Jha, Mayank Chopra, Rohan Kumar, Saurav Prasad Verma
- **Project Guide:** Mr. J Kumara Swamy
- **Institution:** Siddaganga Institute of Technology, Tumkur
