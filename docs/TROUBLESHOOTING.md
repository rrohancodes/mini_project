# CrowdWatch — Troubleshooting Guide (Colab & Tunnel)

1. **Cloudflare tunnel URL changed after restart:** Quick Tunnels generate a new `https://*.trycloudflare.com` URL each session. Re-run Step 7 in `colab_run.ipynb` and open the newly printed URL.
2. **GPU not assigned (`CUDA unavailable`):** In Colab, click **Runtime -> Change runtime type -> T4 GPU**, then re-run Step 1 (`!nvidia-smi`) and `python3 preflight.py`.
3. **Browser camera blocked (`Permission denied` / no `getUserMedia`):** Always open the **`https://*.trycloudflare.com`** URL (never `http://` on a non-localhost host) and allow camera permission in Chrome/Safari.
4. **Models failing to download (YOLO / OpenCLIP):** Re-run Step 3 (`pip install -r requirements.txt`) and Step 4 (`preflight.py`). If offline or rate-limited, enable **Replay Mode (Cache)** on `#demo` to present from `DATA_DIR/demo_cache/`.
5. **Port `8000` already in use:** Run `!fuser -k 8000/tcp 2>/dev/null || pkill -f 'server.py' || true` (or Step 9 in `colab_run.ipynb`) before starting `server.py`.
6. **Google Drive not mounted (`DATA_DIR` fell back to `./data`):** Run Step 2 (`drive.mount('/content/drive')`) BEFORE Step 3 so `DATA_DIR` points to `/content/drive/MyDrive/crowd_data`.
7. **Colab session timed out / disconnected:** Keep the Colab notebook tab open and active during presentations. If it restarts, re-run Steps 2, 3, 6, and 7 — `crowd.db` and `demo_cache/` on Drive survive restarts.
8. **Uploaded or sample video won't play in browser:** Ensure FFmpeg is installed (`preflight.py` Check 4) so `server.py` transcodes outputs to H.264 `+faststart`.
9. **Dashboard shows `Reconnecting...` chip:** The backend restarted or tunnel dropped. Wait a few seconds for exponential backoff reconnect, or check `!tail -n 40 server.log` in Colab.
10. **Gate count inverted (`IN` and `OUT` swapped):** Open `#cameras` -> **Calibrate Gate**, toggle **Mirrored** or click **Flip IN Direction**, and click **Save**.
11. **Person Search "Jump to timestamp" opens wrong clip or no hits:** Run **Re-analyze** on `#demo` (or `python3 prepare_demo.py --reanalyze`) so `people_index` stores `source_role` (`gate`/`hall`) cleanly.
12. **Too many false fall alerts:** Lower `fall_sensitivity` in `#cameras` or `#settings` (e.g., from `0.65` to `0.45`).
13. **Hall vs Gate `COUNT MISMATCH` banner stays visible:** Click **Sync Hall** on the Dashboard Live Venue Capacity card to latch the current Hall headcount as the baseline.
14. **Bounding boxes lag or look offset after fullscreen:** Reload the page once so `bindVideoOverlaySync` attaches `ResizeObserver` and DPR scaling cleanly.
15. **Resetting everything for a clean demo:** On Dashboard click **Reset** (logged to audit trail), or run Step 9 in `colab_run.ipynb` to clear `demo_cache` and re-run `prepare_demo.py --reanalyze`.
