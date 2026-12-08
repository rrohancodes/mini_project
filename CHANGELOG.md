# Changelog

## v1.0.0 — Release Pass (2026-12-08)
### Added & Improved
- **Pre-flight & Evaluation:** Added `preflight.py` (GPU/model/FFmpeg/Drive/port/video audit) and `evaluate.py` (`results/evaluation.md` + `results/evaluation.json`).
- **Gate Counting & Calibration:** Bottom-center `(cx, y2)` crossing with hysteresis band (`0.025`), `confirm_frames=2`, ~1 s ID-switch bridging, `mirrored` webcam flag, track trails, and interactive **Calibrate Gate** tool in `#cameras`.
- **Live Venue Capacity Control:** Unified `inside = max(0, hall_baseline + gate_in - gate_out)` across Dashboard, Demo, Analytics, CSV exports, and read-only `/gate-display?token=...`, with automatic Hall baseline seeding (`Sync Hall`), `+1`/`-1`/`Reset` audit log, `NORMAL`/`WARNING`/`FULL` states, and auto-resolved capacity alerts.
- **Person Search & Video Sync:** Added `source_role` (`gate`/`hall`) filtering, `loadedmetadata` timeline seeking 1.5 s early, `requestVideoFrameCallback` + `interpolateOverlayFrame` + DPR canvas scaling.
- **Offline Presenter Hardening:** Added `.env.example`, `DEMO_MODE` & `LOW_POWER_MODE` support, **Replay Mode (Cache)**, **Play Both (Gate + Hall)** walking-delay comparison, **Re-analyze** button, and keyboard shortcuts on `#demo`.
- **Documentation:** Updated `README.md`, `docs/ARCHITECTURE.md`, `docs/API.md`, `docs/TROUBLESHOOTING.md`, `docs/LIMITATIONS.md`, `docs/DEMO_SCRIPT.md`, and `colab_run.ipynb`.
