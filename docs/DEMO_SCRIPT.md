# CrowdWatch v1.0 — 4-Person Team Presentation Script

**Total Duration:** ~5 minutes (Website Live Demo + GitHub README Architecture Walkthrough)  
**Keyboard Shortcuts on `#demo`:** `→` / `N` Next Step · `←` / `P` Previous Step · `Space` Play/Pause · `1` / `2` / `4` Speed · Toggle **Replay Mode (Cache)** anytime as instant backup.

---

## Speaker Split (Priority & Load Order)
1. **Rohan Kumar** *(Shortest — ~30s)*: Problem Statement, Opening & Colab T4 / Deployment Overview
2. **Saurav Prasad Verma** *(Large — ~1m 30s)*: Gate Counting (`gate.mp4`), **Calibrate Gate**, Live Venue Capacity (`Hall Baseline + IN − OUT`) & `/gate-display`
3. **Mayank Chopra** *(Light — ~45s)*: Alerts Feed, Analytics Charts (`#analytics`), CSV Export & Batch Video Upload (`#upload`)
4. **Aditya Jha** *(Most — ~2m 15s)*: Live Camera Proof + Fall Detection (Step 1), Hall Density & Speed (Step 3), Appearance Person Search (Step 4), and **GitHub README Architecture & Database Schema Deep-Dive**

---

## 0:00 – 0:30 | 1. Rohan Kumar (Opening & Setup)

### What to do:
1. Start on the Landing Page (`/`) or **Sign In** (`demo@crowdwatch.ai` / `demo123`) and click into `/app#demo`.
2. Briefly gesture to the **ONLINE** status badge in the top bar (running on Colab T4 GPU / local server).

### What to say:
> *"Good morning everyone. Our project is **CrowdWatch — Neural Topology Mapping for Crowd Surge and Compression Mitigation**, guided by **Mr. J Kumara Swamy**.  
> Traditional CCTV only records video passively; by the time security notices overcrowding or a medical fall, it's already too late. CrowdWatch turns standard camera feeds into real-time spatial safety intelligence — running on a single T4 GPU over HTTPS with zero Node build steps.  
> Aditya will now show our live AI pipeline in action."*

### Fallback:
- If login session expired, click `Demo Account` on `/login` (`demo@crowdwatch.ai` / `demo123`).

---

## 0:30 – 1:15 | 2. Aditya Jha — Part A (Live Camera Proof & Fall Detection)

### What to do:
1. Stay on **Step 1: Live Camera Proof** (`/app#demo`).
2. Click **Start Webcam**, stand/move in front of the laptop camera, and demonstrate a crouch/lie-down (or point out live bounding box, tracking ID, `FPS`, and `WS Latency ms`).
3. Point to the **FALL DETECTED** red alert badge & critical toast notification on screen.

### What to say:
> *"Here in Stage 1, our browser captures webcam frames at ~8 FPS and streams them over WebSockets to our unified `CrowdAnalyzer` engine.  
> You can see live YOLOv8 + ByteTrack person bounding boxes, persistent track IDs, and real-time latency (~30–50 ms).  
> For fall detection, MediaPipe Pose checks torso angle, rapid vertical drop, and ~2 seconds of sustained lying — with a bounding-box fallback for small or occluded crops. It debounces each fall into a single critical alert with a timestamped JPEG snapshot."*

### Fallback:
- If classroom lighting/camera permission blocks webcam, click **Stop Webcam** and move directly to Step 2 (`→`).

---

## 1:15 – 2:45 | 3. Saurav Prasad Verma (Gate Counting, Capacity Control & `/gate-display`)

### What to do:
1. Press `→` to open **Step 2: Gate Counting** (`gate.mp4`).
2. Point to the orange virtual line, hysteresis band, yellow track trails, and the right-hand card showing **`Initial Hall`**, **`Gate IN (+)`**, **`Gate OUT (−)`**, and **`Total Inside`**.
3. Click **Cap 20** (or **Cap 10**) -> click **Simulate +5 people** until the status turns red **FULL**.
4. Click **Open Gate Display ↗** (`/gate-display?token=...`) in the new tab to show the giant red **`ENTRY CLOSED — VENUE FULL`** sign.
5. Switch back, open **`#cameras` -> Calibrate Gate** for 5 seconds, drag a line endpoint, and show the `mirrored` toggle & event log.

### What to say:
> *"Next is our Gate Counting and Live Venue Capacity system. Unlike basic counters that start at zero, CrowdWatch first reads the initial Hall occupancy baseline and then calculates **`Total Inside = max(0, Hall Baseline + Gate IN − Gate OUT)`** consistently across the entire website.  
> Every person's bottom-center point must cross our calibrated virtual line, pass the hysteresis band, and stay on the new side for `confirm_frames` — eliminating double-counting from jitter. We also bridge ~1-second ID switches.  
> Here in `#cameras`, operators can drag the counting line, flip the `IN` direction for mirrored webcams, and compare against manual counts.  
> When I lower capacity to 20 and simulate entries, you immediately see **`FULL`** state, an `over_capacity` alert, and our second-screen **`/gate-display`** tablet sign switches from green **ENTRY OPEN** to red **ENTRY CLOSED — VENUE FULL** (advisory signal only)."*

### Fallback:
- Toggle **Replay Mode (Cache)** in the `#demo` header if video streaming stutters.

---

## 2:45 – 3:30 | 4. Aditya Jha — Part B (Hall Density, Speed & Person Search)

### What to do:
1. Return to `#demo` and press `→` to **Step 3: Hall Density & Fall** (`hall.mp4`). Point out `Hall Headcount`, `Peak Density`, and speed in **`bh/s` (body-heights per second)**. *(Optionally click **Play Both** briefly to show Gate vs Hall walking-delay comparison.)*
2. Press `→` to **Step 4: Person Search**.
3. Type **`man in a red hoodie`** (or click quick chip **`woman in green jacket`**), select the **Hall** filter, and click **Jump to timestamp** on the top hit.

### What to say:
> *"Inside the main hall in Step 3, we compute Gaussian density heatmaps on an 18×32 grid and measure speed in body-heights per second (`bh/s`) — which makes crowd stalling and surge detection independent of camera distance.  
> In Step 4, operators can locate a person using natural-language clothing descriptions — like `man in a red hoodie`. Our OpenCLIP `ViT-B-32` + FAISS index embeds crops once per second, filters by source (`Hall` / `Gate` / `Uploaded`), deduplicates same-track hits, and jumps 1.5 seconds early in the exact source video. Importantly, this is **strictly appearance-based — zero facial recognition**."*

### Fallback:
- If Step 4 returns few results, click **All** filter or open `#search` directly.

---

## 3:30 – 4:15 | 5. Mayank Chopra (Alerts, Analytics & Batch Upload)

### What to do:
1. Press `→` to **Step 5: Alerts & Analytics**, click **Ack** on an alert, then click **Open Full Analytics** (`#analytics`).
2. Point to the **Occupancy over time** chart (showing the dashed red Capacity limit line), **Entries vs exits per hour**, and click **Export CSV**.
3. Briefly click **Uploaded Videos (`#upload`)** on the left rail and click **Load Sample (`test.mp4`)** to show SHA-256 caching (`Cached sample result`).

### What to say:
> *"All critical events — falls, high density, capacity breaches, and offline cameras — flow into our deduplicated Alerts Feed so operators never get alert storms.  
> On `#analytics`, venue managers see occupancy against the capacity threshold, hourly IN/OUT flow, and can export full CSV audit reports.  
> Finally, `#upload` lets security teams upload recorded CCTV clips for batch H.264 transcoding, with SHA-256 caching so repeated clips load instantaneously."*

### Fallback:
- If sample job is still processing, click **Load** on any completed row in the SQLite archive table.

---

## 4:15 – 5:00 | 6. Aditya Jha — Wrap-Up (GitHub README Architecture & Database Schema)

### What to do:
1. Switch browser tab to your **GitHub Repository `README.md`**.
2. Scroll smoothly through:
   - **Section 2:** Live Product Screenshots
   - **Section 3 & 4:** System Architecture & Real-Time Sequence Diagram
   - **Section 5:** 9-Table Multi-Tenant SQLite Database Schema (`erDiagram`)
   - **Section 9:** Verified Evaluation & Test Results (`preflight.py`, `selftest.py`, `evaluate.py`)

### What to say:
> *"To summarize our engineering architecture in our GitHub README:  
> Every tenant is strictly isolated by `company_id` across 9 SQLite tables — `companies`, `users`, `cameras`, `jobs`, `alerts`, `alert_events`, `occupancy_samples`, `people_index`, and `venue_audit_log` — with all media and FAISS indices persisted under `DATA_DIR`.  
> Our automated `preflight.py`, `selftest.py` (12 system checks + headless Chrome CDP), and unit test suite verify zero console errors, frame-accurate overlay sync, and unified capacity math end-to-end.  
> Thank you — we are happy to take any questions."*
