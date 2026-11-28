# CrowdWatch Stage 2 Demo Footage (`demo_videos/`)

Place two pre-recorded clips here to power the **Stage 2 Recorded Footage Demo** (`Main Gate` + `Main Hall`) and headless `selftest.py` validation:

- `gate.mp4` — Turnstile / doorway / gate view where people enter and exit across a virtual counting line.
- `hall.mp4` — Interior crowd hall / corridor view showing crowd buildup and a simulated or staged fall event (~2+ seconds horizontal posture) plus distinct clothing colors for **Person Search** (e.g. a person wearing a red hoodie or green jacket).

> **Fallback behavior:** If `gate.mp4` or `hall.mp4` is missing, CrowdWatch automatically falls back to the repository's bundled `../test.mp4` and displays a fallback notice in the UI and `selftest.py` table.

---

## Recording & Encoding Recommendations

| Setting | Recommendation |
| :--- | :--- |
| Resolution | **720p (`1280x720`)** — crisp detections while keeping browser playback light |
| Frame rate | **25–30 fps** |
| Duration | **60–120 seconds** per clip |
| File size | **Under ~50 MB each** (H.264 `.mp4`, `+faststart`) |

> **Using Google Drive for Larger Files:** Set `DEMO_VIDEOS_DIR=/content/drive/MyDrive/crowd_demo_videos` before starting the server or running `prepare_demo.py` / `selftest.py` so clips do not need to be committed to Git.

---

## Counting Line Placement & Optional `ground_truth.json`

By default, **Main Gate** places the normalized virtual line horizontally near the middle of the frame:
```json
{"x1": 0.12, "y1": 0.52, "x2": 0.88, "y2": 0.52, "in_dx": 0.0, "in_dy": 1.0}
```
You can drag the endpoints and flip the `IN` arrow in the **Cameras** page, or customize defaults along with expected benchmark numbers by creating `demo_videos/ground_truth.json`:

```json
{
  "counting_line": {"x1": 0.12, "y1": 0.52, "x2": 0.88, "y2": 0.52, "in_dx": 0.0, "in_dy": 1.0},
  "gate_in": 12,
  "gate_out": 5,
  "hall_capacity": 15,
  "falls": [
    {"time_s": 28.5, "track_hint": "person near exit"}
  ]
}
```

When `ground_truth.json` exists, `python selftest.py` compares the measured `IN`/`OUT` counts and detected fall timestamps against your annotated ground truth and reports any mismatch or false positives.

---

## Pre-Analyzing Before Your Presentation

Run once on Colab (or locally with `--mock`) to pre-compute and cache overlay telemetry JSON, alerts, snapshots, and the CLIP Person Search index under `DATA_DIR`:

```bash
python prepare_demo.py
```

The `#demo` presenter page and dashboard will replay cached Stage 2 footage cleanly at full browser frame rate via HTTP Range streaming (`206 Partial Content`) synchronized with the cached overlay JSON. Use the **Re-analyze** button in the UI (or `--reanalyze` on CLI) whenever you swap video files.
