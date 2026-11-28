# CrowdWatch — Neural Topology Mapping for Crowd Surge & Compression Mitigation

**CrowdWatch** is a real-time multi-tenant crowd safety, gate-counting, fall-detection, and appearance-based person search platform built for **Google Colab (free-tier T4 GPU + Google Drive persistence)** and exposed securely over HTTPS via **Cloudflare Quick Tunnels**, with **zero Node/npm build steps** (vanilla ES modules + Chart.js).

All existing batch video analysis capabilities (YOLOv8 + ByteTrack density heatmaps, body-height-normalized speed `bh/s`, SHA-256 caching, HTTP 206 Range streaming, CSV export, and `--mock` CPU demo mode) remain preserved alongside multi-camera live WebSocket telemetry.

---

## System Architecture

```mermaid
flowchart LR
    subgraph Browser["Browser UI (HTTPS over Cloudflare Tunnel, Zero Build Step)"]
        WC["getUserMedia Webcam<br/>(~640px JPEG @ 6-10 fps)"]
        CV["Full-FPS &lt;video&gt; +<br/>Transparent &lt;canvas&gt; Overlay"]
        UI["CrowdWatch SPA<br/>Dashboard · Cameras · Upload<br/>Search · Alerts · Analytics · Settings"]
    end

    subgraph Server["FastAPI Backend (server.py)"]
        API["REST API (/api/*)<br/>JWT Auth + company_id Isolation"]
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

    subgraph Store["DATA_DIR (Google Drive /content/drive/MyDrive/crowd_data or ./data)"]
        DB["crowd.db (SQLite)<br/>Multi-Tenant Tables"]
        FAISS["faiss/ (IndexFlatIP + .npy fallback)"]
        FILES["uploads/ · outputs/ · snapshots/ · thumbnails/"]
    end

    WC -->|JPEG Binary / Base64| WSC
    WSC -->|Compact JSON Telemetry| CV
    WSA -->|Real-Time Alerts & KPIs| UI
    UI --> API
    WSC --> Engine
    JOB --> Engine
    YOLO --> TRK --> GATE & FALL & CLIP
    Engine --> Store
    API --> Store
```

### Core Design Principles
1. **Single In-Process Engine (`CrowdAnalyzer`)**: Live WebSocket cameras, server-simulated cameras, batch uploads (`server.py`), and CLI runs (`crowd_density.py`) all execute the exact same `CrowdAnalyzer` pipeline with isolated per-camera state.
2. **Bounded Latency on Colab T4**: Browsers stream downscaled JPEG frames (~640px wide, 6–10 fps) over WebSockets. Each `CameraSession` keeps only a single **latest-frame slot**, dropping superseded frames when GPU inference falls behind, while the browser plays its local `<video>` at full frame rate and paints overlays onto a transparent `<canvas>`.
3. **One Shared GPU Model**: `SharedYOLODetector` loads YOLO weights once behind a thread lock (`_infer_lock`), while each camera owns an isolated `MultiObjectTracker` so track IDs never collide across cameras. CUDA OOM automatically halves `imgsz` on retry instead of crashing.
4. **Session-Restart Recovery on Colab**: `DATA_DIR` auto-resolves in order: `DATA_DIR` / `CROWD_DATA_DIR` env -> `/content/drive/MyDrive/crowd_data` (when Google Drive is mounted) -> `./data`. The SQLite database, `.jwt_secret`, FAISS vector index, snapshots, thumbnails, uploads, and transcoded H.264 outputs all persist in `DATA_DIR`.

---

## Repository Structure

```text
.
├── crowd_density.py          # Reusable CrowdAnalyzer, SharedYOLODetector & CLI entrypoint
├── server.py                 # FastAPI backend, REST routes, WebSockets, FIFO batch worker
├── seed_demo.py              # Migrates DB & seeds demo company + Main Gate / Main Hall cameras
├── benchmark.py              # Stage-by-stage latency & FPS profiler (YOLO/Track/Gate/Fall/CLIP)
├── test_api.py               # Authenticated end-to-end REST smoke test script
├── colab_run.ipynb           # Clean top-to-bottom Google Colab + Cloudflare tunnel notebook
├── requirements.txt          # Single-pip dependency specification for Colab & CPU hosts
├── core/
│   ├── __init__.py
│   ├── config.py             # DATA_DIR resolution, persistent JWT secret, directory setup
│   ├── auth.py               # HS256 JWT helpers, bcrypt password hashing, LoginThrottle
│   ├── db.py                 # Multi-tenant SQLite schema, idempotent migrations, scoped queries
│   ├── tracker.py            # Per-camera two-stage ByteTrack-style MultiObjectTracker
│   ├── gate.py               # Virtual counting line + hysteresis + ID-switch proximity bridging
│   ├── fall.py               # Throttled MediaPipe Pose fall detector + bounding-box heuristic fallback
│   ├── search.py             # Lazy OpenCLIP ViT-B-32 embedder + FAISS IndexFlatIP / .npy store
│   ├── analytics.py          # Occupancy series, hourly traffic, gate-vs-hall mismatch, CSV export
│   └── live.py               # CameraSession latest-frame slot, AlertPushHub, offline watchdog
├── static/
│   ├── index.html            # CrowdWatch landing & interactive search preview page
│   ├── login.html            # Sign in / Register page (includes 1-click Demo Workspace button)
│   ├── app.html              # Authenticated CrowdWatch SPA shell
│   ├── css/theme.css         # Dark #1A1B1B / #232525 / #F26B1D CrowdWatch design system
│   └── js/
│       ├── auth.js           # Token storage, session validation, sign-out
│       ├── api.js            # Authenticated fetch helpers & JSON/multipart wrappers
│       ├── ws.js             # Reconnecting WS /ws/alerts hub + camera WS helpers
│       ├── camera.js         # Browser getUserMedia capture & JPEG frame pacer
│       ├── overlay.js        # Transparent <canvas> renderer (boxes, IDs, heatmap grid, line, pose)
│       ├── router.js         # Hash router + global search bar + notification bell drawer
│       └── pages/
│           ├── dashboard.js  # Dual camera feeds, KPIs, Assistant & Alerts panel, occupancy chart
│           ├── cameras.js    # Camera CRUD, interactive counting line editor, Role & source config
│           ├── upload.js     # Video upload, sample demo, live job progress, synced H.264 playback
│           ├── search.js     # Appearance search + jump-to-timestamp video highlight / snapshot modal
│           ├── alerts.js     # Filterable alerts queue (Acknowledge / Resolve) + snapshot preview
│           ├── analytics.js  # Gate vs Hall mismatch, occupancy/traffic Chart.js visualizations, CSV
│           └── settings.js   # Default venue thresholds, user profile & password/workspace config
├── tests/
│   └── test_crowdwatch.py    # Unit & E2E tests (Tracker, Gate, Fall, Search, Tenancy, WS E2E)
├── run.bat / run.sh          # Convenience local launch wrappers
└── test.mp4                  # Bundled sample crowd footage
```

---

## Multi-Tenant Database Schema (`crowd.db`)

Every operational table carries `company_id`, and every HTTP route, WebSocket handler, search query, snapshot fetch, and SHA-256 cache lookup filters strictly by the authenticated user's `company_id`.

| Table | Purpose | Key Columns & Scoping |
| :--- | :--- | :--- |
| `companies` | Tenant workspaces & default thresholds | `id`, `name`, `slug`, `default_capacity`, `default_density_alert`, `default_conf`, `default_fall_sensitivity` |
| `users` | Authenticated operator accounts | `id`, `company_id`, `email`, `full_name`, `password_hash`, `role` |
| `cameras` | Gate & Hall camera definitions + live runtime | `id`, `company_id`, `name`, `role` (`gate`/`hall`), `source_type` (`webcam`/`simulated`), `source_ref`, `counting_line_json`, `capacity`, `density_alert`, `conf`, `fall_sensitivity`, `status`, `last_frame_at`, `latest_metrics_json` |
| `jobs` | Uploaded / sample video processing jobs & SHA-256 cache | `id`, `company_id`, `filename`, `sha256`, `status`, `max_people`, `peak_density`, `median_speed`, `risk_level`, `role`, `gate_in`, `gate_out`, `total_ids`, thresholds |
| `alert_events` | Detailed per-job timeline alert transitions (CSV audit trail) | `id`, `job_id`, `company_id`, `time_s`, `alert`, `state`, `peak_density`, `hotspot_people`, `median_speed_bh` |
| `alerts` | Unified live & batch alerts with workflow & snapshots | `id`, `company_id`, `camera_id`, `job_id`, `source_name`, `alert_type` (`fall`, `capacity_warning`, `over_capacity`, `high_density`, `crowd_stalled`, `running`, `camera_offline`), `severity`, `status` (`new`/`ack`/`resolved`), `snapshot_path` |
| `occupancy_samples` | Periodic telemetry & gate counter samples for analytics | `id`, `company_id`, `camera_id`, `job_id`, `timestamp`, `headcount`, `peak_density`, `median_speed`, `gate_in`, `gate_out`, `gate_inside` |
| `people_index` | Metadata rows aligned with FAISS `vector_id`s | `id`, `vector_id`, `company_id`, `source_type`, `camera_id`, `job_id`, `source_name`, `track_id`, `timestamp_s`, `wall_time`, `bbox_json`, `thumbnail_path`, `mock_tags` |

### Non-Destructive Schema Migration
On startup, `init_db()` safely upgrades pre-existing single-tenant `crowd.db` files (`ALTER TABLE ... ADD COLUMN`) without dropping rows:
- All legacy `jobs` and `alert_events` rows are preserved and backfilled under `company_id = 'demo'` (`CrowdWatch Demo Venue`).
- A default demo operator account is seeded (`demo@crowdwatch.ai` / `demo123`) alongside two simulated cameras (**Main Gate** and **Main Hall**) when `seed_demo.py` is run.

---

## REST & WebSocket API

### REST Endpoints

| Method & Path | Auth | Description |
| :--- | :---: | :--- |
| `GET /`, `/login`, `/app` | Public | Landing page, Login/Signup page, and authenticated CrowdWatch SPA |
| `GET /api/info` | Public | Server capabilities (`mock`, `gpu`, `device`, `models`, privacy notice) |
| `POST /api/auth/register` | Public | Create a new company workspace + admin user, returns JWT |
| `POST /api/auth/login` | Public | Verify credentials (throttled at 8 failures / 60s -> HTTP 429), returns JWT |
| `GET /api/auth/me` | JWT | Current user profile & company workspace thresholds |
| `PATCH /api/auth/settings` | JWT | Update company-wide default capacity, density, conf & fall sensitivity |
| `GET / POST /api/cameras` | JWT | List or create Gate/Hall cameras scoped to `company_id` |
| `PATCH / DELETE /api/cameras/{id}` | JWT | Update role, counting line, thresholds, or delete camera |
| `POST /api/upload` | JWT | Upload MP4/MOV/AVI/MKV/WEBM (validated extension & size limit); queues job or returns company-scoped SHA-256 cache hit |
| `POST /api/sample` | JWT | Queue analysis on the bundled `test.mp4` sample |
| `GET /api/jobs/{id}` | JWT | Job status, progress, summary KPIs, and gate counts |
| `GET /api/jobs/{id}/video` | JWT / `?token=` | H.264 processed video with HTTP `206 Partial Content` byte-range seeking |
| `GET /api/jobs/{id}/results` | JWT | Full frame-by-frame timeline, alert transitions, and searchable crop count |
| `GET /api/jobs/{id}/alerts.csv` | JWT / `?token=` | Downloadable per-job alert timeline CSV |
| `GET /api/history` | JWT | Recent jobs for the authenticated company |
| `POST /api/search` | JWT | Text-to-person appearance search (`{query, source_filter, time_window, top_k}`) returning top-K thumbnails + `match_score` (0–100%) |
| `GET /api/snapshots/{alert_id}` | JWT / `?token=` | Authenticated JPEG snapshot for an alert |
| `GET /api/snapshots/thumb/{name}` | JWT / `?token=` | Authenticated person crop thumbnail returned by search |
| `GET /api/alerts` | JWT | List unified alerts filtered by `type`, `status`, `camera_id` |
| `PATCH /api/alerts/{id}` | JWT | Transition alert status (`new` -> `ack` -> `resolved`) |
| `GET /api/analytics/occupancy` | JWT | Time-series occupancy samples across cameras/jobs |
| `GET /api/analytics/traffic` | JWT | Hourly Gate IN/OUT totals |
| `GET /api/analytics/summary` | JWT | Live inside count, peak count, total entries, active alerts, gate-vs-hall mismatch flag |
| `GET /api/analytics/summary.csv` & `/api/export` | JWT / `?token=` | Export company-scoped analytics report as CSV |

### WebSocket Contracts

#### 1. `WS /ws/camera/{camera_id}?token=<jwt>&stream=1&mode=auto`
- **Client -> Server** (for `webcam` / push sources): sends either raw JPEG binary frames or JSON `{"type": "frame", "jpeg_b64": "..."}`.
- **Simulated Mode** (`source_type == "simulated"` with `stream=1`): server reads frames from `source_ref` (`test.mp4` or uploaded file) at real-time speed through the exact same `CrowdAnalyzer` pipeline and includes `"frame_b64"` in responses.
- **Server -> Client JSON (`type: "telemetry"`)**:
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

#### 2. `WS /ws/alerts?token=<jwt>`
- Broadcasts company-scoped live alerts (`{"type": "alert", "alert": {...}, "summary": {...}}`), offline camera alerts when no frames arrive for `CAMERA_OFFLINE_SECS` (default `15s`), and periodic KPI updates (`{"type": "kpi", "summary": {...}}`).

---

## Running on Google Colab + Cloudflare Tunnel

1. Open [`colab_run.ipynb`](file:///c:/Users/USER/OneDrive/Desktop/MINI/colab_run.ipynb) in Google Colab and select **Runtime -> Change runtime type -> T4 GPU**.
2. Run Cells 1–5 top to bottom:
   - **Cell 1**: Verifies CUDA / T4 GPU (`nvidia-smi` & `torch.cuda.is_available()`).
   - **Cell 2**: Mounts Google Drive (`drive.mount('/content/drive')`) and binds `DATA_DIR=/content/drive/MyDrive/crowd_data` so database rows, FAISS embeddings, snapshots, and uploads survive runtime restarts.
   - **Cell 3**: Clones or pulls the repository and runs `pip install -r requirements.txt` (single `pip install`, no Node/npm needed).
   - **Cell 4**: Seeds the demo workspace & simulated cameras (`python seed_demo.py`) if not already initialized.
   - **Cell 5**: Starts `uvicorn server:app --host 0.0.0.0 --port 8000` in background logging to `server.log`, waits for `/api/info` health check, installs `cloudflared`, and prints the live `https://*.trycloudflare.com` URL.
3. Open the printed HTTPS URL in your browser and sign in with **Sign in as Demo Workspace** (`demo@crowdwatch.ai` / `demo123`), or register your own company workspace.

> [!IMPORTANT]
> Keep the Colab browser tab open while demoing so Google Colab does not suspend the runtime, and note that Cloudflare Quick Tunnel assigns a fresh random `trycloudflare.com` URL on each session restart.

### Two-Camera Demo Options
- **Option A — Zero Hardware (Instant Demo)**: Open **Dashboard** or **Cameras** after running `seed_demo.py`; **Main Gate** and **Main Hall** both stream from `test.mp4` (or any uploaded video) using simulated server pipelines, complete with Gate vs. Hall headcount comparison, density heatmap, alerts, and person search.
- **Option B — Two Physical Cameras (Laptop + Phone over HTTPS)**:
  1. Switch **Main Gate** and **Main Hall** to `Browser webcam` in the **Cameras** page.
  2. Open **Camera 1 (Gate)** on your laptop browser tab and click **Start Camera**, selecting your laptop webcam.
  3. Open the same `https://*.trycloudflare.com` URL on your **phone's mobile browser** (HTTPS satisfies `getUserMedia` permission requirements on iOS/Android), log into the same workspace, open **Main Hall**, and start the phone camera. Both feeds update live on the dashboard.

---

## CLI, Seeding, Benchmarks & Tests

### Standalone CLI (`crowd_density.py`)
```bash
# Mock CPU run on bundled test.mp4
python crowd_density.py --source test.mp4 --role hall --capacity 25 --mock --no-show

# Real YOLO + Gate line counter + Fall detector + OpenCLIP indexing
python crowd_density.py --source gate.mp4 --role gate --counting-line 0.15,0.55,0.85,0.55 --enable-fall --enable-search --no-show
```

### Server, Seeding & Benchmarking
```bash
# Run server in CPU mock mode
python server.py --mock --port 8000

# Seed demo company + simulated Main Gate & Main Hall cameras
python seed_demo.py --mock

# Profile per-stage latency and FPS across frames
python benchmark.py --frames 50 --mock
```

### Automated Test Suite
```bash
# Run unit & live WebSocket E2E tests
python -m unittest -v tests/test_crowdwatch.py

# Run authenticated REST API smoke test against a running server
python test_api.py
```

---

## Tuning Guide

| Parameter | Default | Recommendation |
| :--- | :--- | :--- |
| `--conf` / Camera Conf | `0.25` (live) / `0.15` (upload) | Raise to `0.35–0.45` in clean lighting to eliminate ghost detections; lower to `0.15–0.20` for dense overhead footage. |
| `--density-alert` | `0.66` | Normalized adaptive Gaussian density threshold (`0.0–1.0`) for **HIGH DENSITY** alerts. |
| `capacity` | `50` (Hall) / `500` (Upload) | Triggers an amber **80% capacity warning** and a red **Over Capacity** alert at >= 100%. |
| `--imgsz` (live vs upload) | `640` (live) / `1280` (upload) | Keep `640` (with `yolov8s.pt`) on T4 live feeds for >=10 FPS across 2 simultaneous cameras. |
| Webcam capture FPS / width | `8 fps` / `640px` | Adjust in browser camera controls; lower to `5–6 fps` if cellular/tunnel uplink bandwidth is constrained. |
| `fall_sensitivity` | `0.60` | Scales required sustained horizontal duration (~1.0s–2.5s) and vertical hip/head drop ratio. Raise carefully to minimize false alarms on crouching visitors. |
| `CAMERA_OFFLINE_SECS` | `15.0` | Env variable controlling seconds without frames before raising a `camera_offline` alert. |

---

## Honest Known Limitations & Privacy Boundary

- **Open-Set Appearance Search (OpenCLIP)**: Person search indexes visual clothing/body appearance crops (~1 crop/second/track) using OpenCLIP `ViT-B-32` embeddings; it does **not** perform facial recognition or biometric identification. Visual similarity scores (`match_score`, normalized `0–100%`) are comparative rankings rather than calibrated probabilities—lighting shifts, partial occlusions, and similar attire colors across bystanders can produce false positives.
- **Monocular Fall Detection (MediaPipe Pose + BBox Heuristic)**: MediaPipe operates on cropped bounding boxes. At wide overhead camera angles, very small person crops (`< 64px`), or heavy crowd occlusion, skeleton landmarks may fail to resolve and fall back to aspect-ratio + vertical drop heuristics, which cannot always distinguish deliberate floor sitting/bending from accidental falls without tuning `fall_sensitivity` and camera mounting height.
- **Track-ID Gate Counting Across Severe Occlusion**: Hysteresis (`0.025` normalized deadband) and 12-frame ID-switch proximity bridging prevent oscillation jitter near the virtual line, but tightly packed groups crossing side-by-side in low-framerate streams can still cause occasional under-counting or missed crossings.
- **Cloudflare Quick Tunnel & Free Colab Runtime**: Free `trycloudflare.com` URLs expire whenever the tunnel restarts, and Colab T4 sessions disconnect if left completely idle; persistent storage relies on Google Drive staying mounted at `/content/drive/MyDrive/crowd_data`.
- **Mock Mode Fabrication**: Launching with `--mock` replaces GPU inference (YOLO, MediaPipe, OpenCLIP) with deterministic synthetic detections and appearance tag matching so every endpoint and dashboard panel can be verified without a GPU.
