# CrowdWatch — Known Limitations & Honest Caveats

1. **Appearance-Based Search Only (No Face Recognition):** OpenCLIP `ViT-B-32` embeds clothing, posture, and color cues. `0–100%` match scores are normalized similarity rankings, not calibrated probabilities; similar outfits or lighting shifts can produce false matches.
2. **Capacity Control is Advisory Only:** Capacity warnings, `FULL` alerts, and `/gate-display` signage do not physically lock doors or block turnstiles.
3. **Gate Counting Occlusions & Line Geometry:** Overhead occlusion, two people walking tightly side-by-side, or rapid ID switches across >1 s can cause missed or extra crossings. Use `#cameras` -> **Calibrate Gate** to position the line away from doorways and tune `confirm_frames` / `hysteresis`.
4. **MediaPipe Pose on Small or Occluded Crops:** When person crops are shorter than ~64 px or heavily occluded, `FallDetector` falls back to bounding-box aspect ratio + vertical drop + ~2 s lying heuristics, where crouching/sitting near the floor may trigger false positives if `fall_sensitivity` is high.
5. **Colab Free-Tier Runtime & Tunnel Volatility:** Free Colab T4 sessions hibernate if the browser tab is closed or left idle, and Cloudflare Quick Tunnel URLs (`*.trycloudflare.com`) change on every restart. Always run with `DATA_DIR` on Google Drive for persistence.
6. **CPU `--mock` Mode:** Replaces YOLOv8, MediaPipe, and OpenCLIP with deterministic synthetic detections and HSV histograms so tests and UI verification run without GPU hardware.
