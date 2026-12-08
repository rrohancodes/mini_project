# CrowdWatch — API & WebSocket Reference

All tenant endpoints require `Authorization: Bearer <jwt>` (or `?token=<jwt>` for media streams and WebSockets).

## 1. Authentication & Settings
| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/info` | Runtime metadata (`model`, `device`, `mock`, `demo_mode`, `low_power_mode`, `data_dir`). |
| `POST` | `/api/auth/register` | Register company + admin user; returns JWT. |
| `POST` | `/api/auth/login` | Login with throttling; returns JWT. |
| `GET` | `/api/auth/me` | Current user & company profile. |
| `PATCH` | `/api/auth/settings` | Update company defaults (`default_capacity`, `default_conf`, `default_fall_sensitivity`). |

## 2. Cameras & Gate Calibration
| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/cameras` | List tenant cameras. |
| `POST` | `/api/cameras` | Create Gate or Hall camera (`webcam` or `simulated`). |
| `PATCH` | `/api/cameras/{camera_id}` | Update line coordinates, `mirrored`, `capacity`, `conf`, `fall_sensitivity`. |
| `DELETE` | `/api/cameras/{camera_id}` | Delete camera. |
| `GET` | `/api/cameras/{camera_id}/gate-events` | Return recent IN/OUT crossing log with thumbnails & counts. |

## 3. Live Venue Capacity & Gate Display
| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/venue/status` | Live `inside`, `starting_count`, `gate_in`, `gate_out`, `capacity`, `state`, `mismatch_flag`, `display_token`. |
| `PUT` | `/api/venue/capacity` | Update venue capacity & re-evaluate alert state. |
| `POST` | `/api/venue/adjust` | Adjust count (`delta` `+1`/`-1` or `starting_count`) with audit log. |
| `POST` | `/api/venue/sync-hall-baseline` | Seed `starting_count` from current Hall camera headcount. |
| `POST` | `/api/venue/reset` | Reset `starting_count` and gate counters to `0`. |
| `POST` | `/api/venue/simulate-gate-in` | Simulate `+N` gate IN crossings for live capacity demos. |
| `GET` | `/api/venue/audit` | Audit log of capacity and manual count changes. |
| `GET` | `/gate-display?token=...` | Read-only entrance signage HTML page. |
| `GET` | `/api/venue/display?token=...` | Read-only JSON feed for `/gate-display`. |

## 4. Video Uploads, Person Search, Alerts & Analytics
| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `POST` | `/api/upload` | Upload `.mp4`/`.mov`/`.avi`/`.webm` (SHA-256 cached). |
| `POST` | `/api/sample` | Process bundled sample (`test.mp4`) with SHA-256 caching. |
| `GET` | `/api/jobs/{job_id}` | Poll batch job progress. |
| `GET` | `/api/jobs/{job_id}/video` | HTTP `206` Range-enabled H.264 output video. |
| `GET` | `/api/jobs/{job_id}/results` | Timeline, events, gate counts, summary. |
| `GET` | `/api/jobs/{job_id}/alerts.csv` | Download job alerts CSV. |
| `POST` | `/api/search` | OpenCLIP/mock appearance search (`query`, `source_filter`: `all`/`hall`/`gate`/`uploaded`). |
| `GET` | `/api/alerts` | Filter alerts (`alert_type`, `status`). |
| `PATCH` | `/api/alerts/{alert_id}` | Mark alert `new` / `ack` / `resolved`. |
| `GET` | `/api/analytics/occupancy` | Time-series occupancy samples. |
| `GET` | `/api/analytics/traffic` | Hourly IN/OUT entries & exits. |
| `GET` | `/api/analytics/summary` | Unified venue KPI summary. |
| `GET` | `/api/analytics/summary.csv` | Download company analytics CSV. |

## 5. Guided Demo & WebSockets
- `GET /api/demo/status`, `POST /api/demo/load`, `POST /api/demo/preanalyze`, `GET /api/demo/video/{gate|hall}`, `GET /api/demo/overlays/{gate|hall}`, `GET /api/demo/ground-truth`
- `WS /ws/camera/{camera_id}?token=<jwt>` (`&stream=1` for server-side simulated video streaming)
- `WS /ws/alerts?token=<jwt>` (pushes `init`, `alert`, `alert_updated`, `alerts_resolved`, `venue_status`, `kpi`)
