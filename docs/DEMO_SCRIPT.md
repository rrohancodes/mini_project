# CrowdWatch v1.0 — Presentation Demo Script

*(Use keyboard shortcuts on `#demo`: `→` / `N` Next step, `←` / `P` Previous step, `Space` Play/Pause, `1`/`2`/`4` Speed. Toggle **Replay Mode (Cache)** as instant backup if GPU/network slows down.)*

---

### 0:00 – 0:45 | Opening & Live Camera Proof (Step 1)
- **Action:** Open `/app#demo` (signed in as `demo@crowdwatch.ai` / `demo123`), click **Start Webcam**.
- **Say:** *"CrowdWatch monitors live camera feeds over WebSockets with YOLOv8 + ByteTrack, computes perspective-normalized crowd speed in body-heights per second, and renders a live density heatmap."*
- **Fallback:** Switch to Dashboard simulated camera if webcam is unavailable.

### 0:45 – 2:00 | Gate Counting & Calibration (Step 2 + `#cameras` + `/gate-display`)
- **Action:** Press `→` to Step 2 (`gate.mp4`). Point out `Initial Hall`, `Gate IN (+)`, `Gate OUT (-)`, and `Total Inside`. Click **Play Both (Gate + Hall)** briefly to show walking-delay comparison, then open `/gate-display` in a second tab and click **Cap 10** -> **Simulate +5 people**.
- **Say:** *"Every entry adds onto the initial Hall baseline and every exit subtracts from it. Notice the `/gate-display` entrance screen immediately switches from green ENTRY OPEN to red ENTRY CLOSED — VENUE FULL."*
- **Fallback:** Toggle **Replay Mode (Cache)** if live stream lags.

### 2:00 – 3:00 | Hall Density & Fall Detection (Step 3)
- **Action:** Press `→` to Step 3 (`hall.mp4`). Show spatial density grid, speed (`bh/s`), and the detected fall event timestamp + snapshot.
- **Say:** *"Inside the hall, MediaPipe Pose + our sustained-lying heuristic debounces falls into a single critical alert with timestamped snapshot evidence."*

### 3:00 – 4:00 | Appearance-Based Person Search (Step 4)
- **Action:** Press `→` to Step 4. Search `"man in a red hoodie"`, filter by **Hall**, and click **Jump to timestamp** on the top hit.
- **Say:** *"Operators can search by clothing description — strictly appearance-based with no facial recognition — and jump straight to 1.5 seconds before the match in the exact source video."*

### 4:00 – 5:00 | Alerts, Analytics & Batch Upload (`#alerts`, `#analytics`, `#upload`)
- **Action:** Press `→` to Step 5 (or open `#alerts`, `#analytics`, `#upload`). Acknowledge an alert, show the Occupancy + Capacity limit chart, export CSV, and show cached `test.mp4` replay in `#upload`.
- **Say:** *"All alerts are event-deduplicated, tenant-isolated per venue, and exportable to CSV for post-incident review."*
