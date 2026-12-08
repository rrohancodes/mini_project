/**
 * Guided Two-Stage Presentation Demo (`#demo`):
 *   Provides a step-by-step live demo walkthrough designed for smooth presentations:
 *     Step 1: Live Camera Proof (browser webcam `getUserMedia` + WebSocket + canvas overlays + FPS/latency)
 *     Step 2: Gate Footage Counting (`demo_videos/gate.mp4` via HTTP Range + synced overlay JSON / fallback WS)
 *     Step 3: Hall Footage Density & Fall Alert (`demo_videos/hall.mp4` heatmap, pose skeletons, capacity alerts)
 *     Step 4: Person Search (`"man in red hoodie"` -> CLIP/mock search + Jump to timestamp highlight)
 *     Step 5: Alerts & Analytics (live alert feed + Ack/Resolve + Occupancy/Flow charts + CSV export)
 */
import { apiFetch, escapeHtml, formatUtcTime, showToast, withToken } from '../api.js';
import { listVideoInputDevices, WebcamStreamer } from '../camera.js';
import { bindVideoOverlaySync, computeContainRect, drawTelemetryOverlay, interpolateOverlayFrame } from '../overlay.js';
import { CameraWSClient } from '../ws.js';

const STEPS = [
  { id: 1, label: '1. Live Camera Proof' },
  { id: 2, label: '2. Gate Counting' },
  { id: 3, label: '3. Hall Density & Fall' },
  { id: 4, label: '4. Person Search' },
  { id: 5, label: '5. Alerts & Analytics' },
];

export async function mountDemo(container, sharedState) {
  let activeStep = 1;
  let demoStatus = null;
  let devices = [];
  let cleanupStep = null;
  let pollTimer = null;
  let replayMode = localStorage.getItem('cw_demo_replay_mode') === '1';
  let playBothActive = false;

  async function loadStatus() {
    const [st, devs] = await Promise.all([
      apiFetch('/api/demo/status'),
      listVideoInputDevices(),
    ]);
    demoStatus = st;
    devices = devs || [];
  }

  try {
    await loadStatus();
  } catch (err) {
    container.innerHTML = `<div class="cw-card" style="padding:24px;color:#FCA5A5;">Demo mode failed to load: ${escapeHtml(err.message)}</div>`;
    return;
  }

  function renderFrame() {
    if (cleanupStep) {
      try { cleanupStep(); } catch { }
      cleanupStep = null;
    }

    const fbBanner = demoStatus?.fallback_notice
      ? `<div class="cw-badge badge-warn" style="padding:6px 12px;">Notice: ${escapeHtml(demoStatus.fallback_notice)}</div>`
      : `<div class="cw-badge badge-ok" style="padding:6px 12px;">Demo clips active: ${escapeHtml(demoStatus?.gate_video || 'gate.mp4')} &amp; ${escapeHtml(demoStatus?.hall_video || 'hall.mp4')}</div>`;

    const cachePill = demoStatus?.gate_cached && demoStatus?.hall_cached
      ? '<span class="cw-badge badge-ok">Cached Replay Ready</span>'
      : '<span class="cw-badge badge-neutral">Not Pre-Analyzed Yet</span>';

    container.innerHTML = `
      <div class="cw-fade-in" style="display:flex;flex-direction:column;gap:18px;">
        <!-- Demo Controls & Stepper Header -->
        <div class="cw-card" style="padding:18px 22px;display:flex;flex-direction:column;gap:14px;">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">
            <div>
              <h2 style="margin:0;font-size:1.3rem;font-weight:800;">CrowdWatch Two-Stage Presenter Demo</h2>
              <div style="display:flex;align-items:center;gap:8px;margin-top:6px;flex-wrap:wrap;">
                ${fbBanner}
                ${cachePill}
              </div>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
              <label style="display:flex;align-items:center;gap:5px;font-size:0.78rem;color:var(--text-secondary);background:var(--bg-inset);padding:6px 10px;border-radius:10px;border:1px solid var(--border-subtle);cursor:pointer;">
                <input type="checkbox" id="demoReplayToggle" ${replayMode ? 'checked' : ''}/> Replay Mode (Cache)
              </label>
              <button id="demoPlayBothBtn" class="cw-btn ${playBothActive ? 'cw-btn-primary' : 'cw-btn-ghost'}" style="padding:8px 14px;font-size:0.82rem;">Play Both (Gate + Hall)</button>
              <button id="demoLoadBtn" class="cw-btn cw-btn-ghost" style="padding:8px 14px;font-size:0.82rem;">Load demo footage</button>
              <button id="demoPreBtn" class="cw-btn cw-btn-primary" style="padding:8px 16px;font-size:0.82rem;">Pre-analyze footage</button>
              <button id="demoReanalyzeBtn" class="cw-btn cw-btn-ghost" style="padding:8px 14px;font-size:0.82rem;">Re-analyze</button>
            </div>
          </div>

          <div id="demoPrepBarWrap" style="display:none;">
            <div style="display:flex;justify-content:space-between;font-size:0.78rem;margin-bottom:4px;">
              <span id="demoPrepMsg">Pre-analyzing Stage 2 videos...</span>
              <strong id="demoPrepPct">0%</strong>
            </div>
            <div style="height:6px;background:#323535;border-radius:999px;overflow:hidden;">
              <div id="demoPrepBar" style="height:100%;width:0%;background:var(--orange-primary);transition:width 0.2s;"></div>
            </div>
          </div>

          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            ${STEPS.map((s) => `
              <button class="cw-pill demo-step-pill ${s.id === activeStep ? 'active' : ''}" data-step="${s.id}" style="padding:7px 14px;">
                ${escapeHtml(s.label)}
              </button>
            `).join('')}
          </div>
        </div>

        <!-- Step Stage Body -->
        <div id="demoStepBody"></div>

        <!-- Bottom Back / Next Step Navigation -->
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <button id="demoBackBtn" class="cw-btn cw-btn-ghost" ${activeStep <= 1 ? 'disabled' : ''}>&larr; Back</button>
          <span style="font-size:0.78rem;color:var(--text-muted);">Step ${activeStep} of ${STEPS.length} &middot; Shortcuts: &larr;/&rarr; Step &middot; Space Play/Pause &middot; 1/2/4 Speed</span>
          <button id="demoNextBtn" class="cw-btn cw-btn-primary" ${activeStep >= STEPS.length ? 'disabled' : ''}>Next Step &rarr;</button>
        </div>
      </div>
    `;

    bindTopControls();
    mountActiveStep();
  }

  function bindTopControls() {
    document.querySelectorAll('.demo-step-pill').forEach((btn) => {
      btn.addEventListener('click', () => {
        playBothActive = false;
        activeStep = parseInt(btn.dataset.step, 10);
        renderFrame();
      });
    });
    document.getElementById('demoBackBtn')?.addEventListener('click', () => {
      playBothActive = false;
      if (activeStep > 1) { activeStep -= 1; renderFrame(); }
    });
    document.getElementById('demoNextBtn')?.addEventListener('click', () => {
      playBothActive = false;
      if (activeStep < STEPS.length) { activeStep += 1; renderFrame(); }
    });
    document.getElementById('demoReplayToggle')?.addEventListener('change', (e) => {
      replayMode = e.target.checked;
      localStorage.setItem('cw_demo_replay_mode', replayMode ? '1' : '0');
      renderFrame();
    });
    document.getElementById('demoPlayBothBtn')?.addEventListener('click', () => {
      playBothActive = !playBothActive;
      renderFrame();
    });

    document.getElementById('demoLoadBtn')?.addEventListener('click', async () => {
      try {
        const res = await apiFetch('/api/demo/load', { method: 'POST' });
        demoStatus = res.status;
        showToast('Demo footage cameras registered.', '', 'info', { bypassMute: true });
        renderFrame();
      } catch (err) {
        showToast('Failed to load demo footage', err.message, 'error');
      }
    });

    async function triggerPreanalyze(reanalyze) {
      const wrap = document.getElementById('demoPrepBarWrap');
      if (wrap) wrap.style.display = 'block';
      try {
        await apiFetch('/api/demo/preanalyze', {
          method: 'POST',
          body: JSON.stringify({ reanalyze, hall_capacity: demoStatus?.hall_camera?.capacity || 12 }),
        });
        if (pollTimer) clearInterval(pollTimer);
        let failStreak = 0;
        pollTimer = setInterval(async () => {
          if (document.hidden) return;
          try {
            const st = await apiFetch('/api/demo/status');
            failStreak = 0;
            demoStatus = st;
            const p = st.preanalyze || {};
            const avg = Math.round(((p.gate_pct || 0) + (p.hall_pct || 0)) / 2);
            const bar = document.getElementById('demoPrepBar');
            const pctEl = document.getElementById('demoPrepPct');
            const msgEl = document.getElementById('demoPrepMsg');
            if (bar) bar.style.width = `${avg}%`;
            if (pctEl) pctEl.textContent = `${avg}%`;
            if (msgEl) msgEl.textContent = `Gate ${p.gate_pct || 0}% · Hall ${p.hall_pct || 0}%`;
            if (p.status === 'done') {
              clearInterval(pollTimer);
              pollTimer = null;
              showToast('Demo footage cached for instant replay!', '', 'info', { bypassMute: true });
              renderFrame();
            } else if (p.status === 'error') {
              clearInterval(pollTimer);
              pollTimer = null;
              if (msgEl) msgEl.textContent = `Pre-analysis error: ${p.error || 'Unknown failure'}`;
            }
          } catch (pollErr) {
            failStreak += 1;
            const msgEl = document.getElementById('demoPrepMsg');
            if (msgEl) msgEl.textContent = `Status check retrying (${failStreak}/3)...`;
            if (failStreak >= 3) {
              clearInterval(pollTimer);
              pollTimer = null;
              if (msgEl) msgEl.textContent = `Polling paused: ${pollErr.message}`;
            }
          }
        }, 900);
      } catch (err) {
        const msgEl = document.getElementById('demoPrepMsg');
        if (msgEl) msgEl.textContent = `Pre-analysis request failed: ${err.message}`;
      }
    }

    document.getElementById('demoPreBtn')?.addEventListener('click', () => triggerPreanalyze(false));
    document.getElementById('demoReanalyzeBtn')?.addEventListener('click', () => triggerPreanalyze(true));
  }

  async function mountActiveStep() {
    const body = document.getElementById('demoStepBody');
    if (!body) return;
    if (playBothActive) {
      cleanupStep = await renderPlayBoth(body);
      return;
    }
    if (activeStep === 1) cleanupStep = await renderStage1LiveCamera(body);
    else if (activeStep === 2) cleanupStep = await renderStage2VideoRole(body, 'gate');
    else if (activeStep === 3) cleanupStep = await renderStage2VideoRole(body, 'hall');
    else if (activeStep === 4) cleanupStep = await renderStage4Search(body);
    else if (activeStep === 5) cleanupStep = await renderStage5AlertsAnalytics(body);
  }

  async function renderPlayBoth(body) {
    let gateReplay = null;
    let hallReplay = null;
    try {
      [gateReplay, hallReplay] = await Promise.all([
        apiFetch('/api/demo/overlays/gate').catch(() => null),
        apiFetch('/api/demo/overlays/hall').catch(() => null),
      ]);
    } catch {}
    if (!gateReplay || !hallReplay) {
      body.innerHTML = `<div class="cw-card" style="padding:24px;text-align:center;color:var(--text-secondary);">Run <strong>Pre-analyze footage</strong> above first to enable synchronized Gate + Hall playback.</div>`;
      return () => {};
    }
    const baseHall = Number(gateReplay?.venue_status?.starting_count ?? gateReplay?.hall_baseline ?? 0);
    const vCap = Number(gateReplay?.venue_status?.capacity ?? 43);
    body.innerHTML = `
      <div class="cw-card" style="padding:18px;display:flex;flex-direction:column;gap:14px;">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
          <div>
            <strong style="font-size:1.05rem;">Synchronized Gate + Hall Playback (Walking-Delay Comparison)</strong>
            <div style="font-size:0.78rem;color:var(--text-secondary);">Simulated / cached replay comparing Gate entry flow against Hall occupancy</div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
            <button id="pbPlayBtn" class="cw-btn cw-btn-primary" style="padding:6px 12px;font-size:0.78rem;">Play Both</button>
            <button id="pbPauseBtn" class="cw-btn cw-btn-ghost" style="padding:6px 12px;font-size:0.78rem;">Pause Both</button>
            <button id="pbRestartBtn" class="cw-btn cw-btn-ghost" style="padding:6px 12px;font-size:0.78rem;">Restart</button>
            <button class="cw-pill pb-spd active" data-spd="1" style="padding:4px 9px;font-size:0.74rem;">x1</button>
            <button class="cw-pill pb-spd" data-spd="2" style="padding:4px 9px;font-size:0.74rem;">x2</button>
            <button class="cw-pill pb-spd" data-spd="4" style="padding:4px 9px;font-size:0.74rem;">x4</button>
          </div>
        </div>
        <div id="pbSyncStats" class="cw-card" style="padding:10px 14px;background:var(--bg-inset);display:flex;justify-content:space-between;flex-wrap:wrap;gap:10px;font-size:0.84rem;">
          <span>Gate Total Inside: <strong id="pbGateInside">${baseHall}</strong> / ${vCap}</span>
          <span>Hall Headcount: <strong id="pbHallCount">0</strong></span>
          <span>Walking-Delay Delta: <strong id="pbDelta">0</strong></span>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:14px;">
          <div class="cam-stage">
            <video id="pbGateVideo" controls autoplay loop muted playsinline src="${withToken('/api/demo/video/gate')}"></video>
            <canvas id="pbGateCanvas" class="overlay-canvas"></canvas>
            <div class="hud-top-row"><span class="cw-badge badge-live"><span class="live-dot"></span> GATE</span></div>
          </div>
          <div class="cam-stage">
            <video id="pbHallVideo" controls autoplay loop muted playsinline src="${withToken('/api/demo/video/hall')}"></video>
            <canvas id="pbHallCanvas" class="overlay-canvas"></canvas>
            <div class="hud-top-row"><span class="cw-badge badge-live"><span class="live-dot"></span> HALL</span></div>
          </div>
        </div>
      </div>
    `;
    const gv = document.getElementById('pbGateVideo');
    const gc = document.getElementById('pbGateCanvas');
    const hv = document.getElementById('pbHallVideo');
    const hc = document.getElementById('pbHallCanvas');
    let latestGateIn = baseHall;
    let latestHallCnt = 0;
    function updateDiff() {
      const ge = document.getElementById('pbGateInside');
      const he = document.getElementById('pbHallCount');
      const de = document.getElementById('pbDelta');
      if (ge) ge.textContent = latestGateIn;
      if (he) he.textContent = latestHallCnt;
      if (de) de.textContent = `${latestGateIn - latestHallCnt >= 0 ? '+' : ''}${latestGateIn - latestHallCnt} (walk-in lag)`;
    }
    const u1 = bindVideoOverlaySync(gv, gc, (mt) => {
      const f = interpolateOverlayFrame(gateReplay.frames, mt);
      if (!f) return;
      drawTelemetryOverlay(gc, { role: 'gate', ...f }, { sourceW: gv.videoWidth || gateReplay.width || 640, sourceH: gv.videoHeight || gateReplay.height || 360, countingLine: gateReplay.counting_line });
      if (f.gate) latestGateIn = Math.max(0, baseHall + Number(f.gate.in || 0) - Number(f.gate.out || 0));
      updateDiff();
    });
    const u2 = bindVideoOverlaySync(hv, hc, (mt) => {
      const f = interpolateOverlayFrame(hallReplay.frames, mt);
      if (!f) return;
      drawTelemetryOverlay(hc, { role: 'hall', ...f }, { sourceW: hv.videoWidth || hallReplay.width || 640, sourceH: hv.videoHeight || hallReplay.height || 360 });
      latestHallCnt = Number(f.count || 0);
      updateDiff();
    });
    document.getElementById('pbPlayBtn')?.addEventListener('click', () => { gv?.play().catch(() => {}); hv?.play().catch(() => {}); });
    document.getElementById('pbPauseBtn')?.addEventListener('click', () => { gv?.pause(); hv?.pause(); });
    document.getElementById('pbRestartBtn')?.addEventListener('click', () => {
      if (gv) { gv.currentTime = 0; gv.play().catch(() => {}); }
      if (hv) { hv.currentTime = 0; hv.play().catch(() => {}); }
    });
    document.querySelectorAll('.pb-spd').forEach((b) => {
      b.addEventListener('click', () => {
        document.querySelectorAll('.pb-spd').forEach((x) => x.classList.remove('active'));
        b.classList.add('active');
        const spd = parseFloat(b.dataset.spd || '1');
        if (gv) gv.playbackRate = spd;
        if (hv) hv.playbackRate = spd;
      });
    });
    return () => { u1(); u2(); };
  }

  // --- STEP 1: LIVE CAMERA PROOF ---
  async function renderStage1LiveCamera(body) {
    let disposed = false;
    let proofCamId = null;
    try {
      const camRes = await apiFetch('/api/cameras');
      if (disposed || !body.isConnected) return () => { disposed = true; };
      const cams = camRes.cameras || [];
      let liveCam = cams.find((c) => c.source_type === 'webcam' && c.name === 'Live Camera Proof') || cams.find((c) => c.source_type === 'webcam');
      if (!liveCam) {
        const created = await apiFetch('/api/cameras', {
          method: 'POST',
          body: JSON.stringify({ name: 'Live Camera Proof', role: 'hall', source_type: 'webcam', capacity: 15, conf: 0.25, fall_sensitivity: 0.65 }),
        });
        liveCam = created.camera;
      }
      proofCamId = liveCam?.id || null;
    } catch { }

    const devOpts = devices.length
      ? devices.map((d, i) => `<option value="${escapeHtml(d.deviceId)}">${escapeHtml(d.label || 'Webcam ' + (i + 1))}</option>`).join('')
      : '<option value="">Default Laptop Camera</option>';

    body.innerHTML = `
      <div class="cw-card" style="padding:20px;display:grid;grid-template-columns:1.6fr 1fr;gap:18px;align-items:start;">
        <div>
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px;flex-wrap:wrap;">
            <div>
              <strong style="font-size:1.05rem;">Stage 1: Live Camera Proof (Browser &rarr; Server WebSocket)</strong>
              <div style="font-size:0.8rem;color:var(--text-secondary);">Downscaled JPEG streamed via WebSocket; transparent &lt;canvas&gt; draws live detections, IDs, heatmap, pose skeleton &amp; FPS/latency.</div>
            </div>
            <div style="display:flex;gap:8px;align-items:center;">
              <select id="s1DevSel" class="cw-input" style="width:170px;padding:6px 10px;font-size:0.8rem;">${devOpts}</select>
              <button id="s1ToggleBtn" class="cw-btn cw-btn-primary" style="padding:8px 16px;">Start Webcam</button>
            </div>
          </div>

          <div class="cam-stage">
            <video id="s1Video" playsinline muted></video>
            <canvas id="s1Canvas" class="overlay-canvas"></canvas>
            <div class="hud-top-row">
              <span class="cw-badge badge-live"><span class="live-dot"></span> LIVE WEBCAM</span>
              <div id="s1HudMetrics" style="display:flex;gap:6px;flex-wrap:wrap;">
                <span class="cw-badge badge-neutral">0 people</span>
                <span class="cw-badge badge-ok">FPS: --</span>
                <span class="cw-badge badge-neutral">Latency: -- ms</span>
              </div>
            </div>
            <div id="s1ErrBox" style="display:none;position:absolute;inset:0;background:rgba(15,16,16,0.9);z-index:12;align-items:center;justify-content:center;padding:20px;text-align:center;color:#FCA5A5;font-size:0.88rem;"></div>
          </div>
        </div>

        <div style="display:flex;flex-direction:column;gap:12px;">
          <div class="cw-card" style="padding:14px;background:var(--bg-inset);">
            <div style="font-size:0.78rem;color:var(--text-secondary);">Live Telemetry Readout</div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px;">
              <div><div style="font-size:0.72rem;color:var(--text-muted);">Headcount</div><strong id="s1CntVal" style="font-size:1.5rem;color:var(--orange-primary);">0</strong></div>
              <div><div style="font-size:0.72rem;color:var(--text-muted);">Risk / Fall</div><strong id="s1RiskVal" style="font-size:1.2rem;color:#86EFAC;">LOW</strong></div>
              <div><div style="font-size:0.72rem;color:var(--text-muted);">Processed FPS</div><strong id="s1FpsVal" style="font-size:1.2rem;">--</strong></div>
              <div><div style="font-size:0.72rem;color:var(--text-muted);">WS Latency</div><strong id="s1LatVal" style="font-size:1.2rem;">-- ms</strong></div>
            </div>
          </div>
          <div class="cw-card" style="padding:14px;font-size:0.82rem;color:var(--text-secondary);">
            <strong>Two-Camera Live Option:</strong><br/>
            Open this same HTTPS Cloudflare URL in a second browser tab or on your phone under <a href="#dashboard" style="color:var(--orange-primary);text-decoration:underline;">Dashboard</a> to stream 2 webcams at once.
          </div>
        </div>
      </div>
    `;

    let ws = null;
    let streamer = null;
    const btn = document.getElementById('s1ToggleBtn');
    const errBox = document.getElementById('s1ErrBox');
    const videoEl = document.getElementById('s1Video');
    const canvasEl = document.getElementById('s1Canvas');

    function stopCam() {
      streamer?.stop();
      ws?.close();
      streamer = null;
      ws = null;
      if (btn) btn.textContent = 'Start Webcam';
    }

    async function startCam() {
      if (!proofCamId) {
        errBox.textContent = 'No webcam camera configured.';
        errBox.style.display = 'flex';
        return;
      }
      errBox.style.display = 'none';
      ws = new CameraWSClient(proofCamId, {
        streamSimulated: false,
        onStatus: (st, msg) => {
          if (st === 'error') {
            errBox.textContent = msg;
            errBox.style.display = 'flex';
          }
        },
        onTelemetry: (tel, meta = {}) => {
          drawTelemetryOverlay(canvasEl, tel, {
            sourceW: videoEl.videoWidth || 640,
            sourceH: videoEl.videoHeight || 360,
          });
          const falling = (tel.boxes || []).some((b) => b.falling);
          const latStr = meta.latencyMs !== null && meta.latencyMs !== undefined ? `${meta.latencyMs} ms` : '-- ms';
          const hud = document.getElementById('s1HudMetrics');
          if (hud) {
            hud.innerHTML = `
              <span class="cw-badge badge-neutral">${tel.count} people</span>
              <span class="cw-badge badge-ok">${tel.fps ?? '--'} fps</span>
              <span class="cw-badge badge-neutral">${latStr}</span>
              ${falling ? '<span class="cw-badge badge-crit">FALL DETECTED</span>' : ''}
            `;
          }
          const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
          set('s1CntVal', tel.count ?? 0);
          set('s1RiskVal', falling ? 'FALL ALERT' : (tel.risk_level || 'LOW'));
          set('s1FpsVal', tel.fps ?? '--');
          set('s1LatVal', latStr);
        },
      });
      ws.connect();
      streamer = new WebcamStreamer(videoEl, ws, {
        deviceId: document.getElementById('s1DevSel')?.value || '',
        fps: 8,
        onError: (m) => {
          errBox.textContent = m;
          errBox.style.display = 'flex';
          stopCam();
        },
      });
      const ok = await streamer.start();
      if (ok && btn) btn.textContent = 'Stop Webcam';
    }

    btn?.addEventListener('click', () => (streamer ? stopCam() : startCam()));
    return stopCam;
  }

  // --- STEPS 2 & 3: STAGE 2 RANGE STREAMING + CACHED OVERLAY REPLAY (OR LIVE WS FALLBACK) ---
  async function renderStage2VideoRole(body, role) {
    const isGate = role === 'gate';
    const title = isGate ? 'Stage 2A: Gate Footage Counting (Range + Synchronized Canvas)' : 'Stage 2B: Hall Footage Density & Fall Detection';
    let cachedReplay = null;
    const isCached = Boolean(isGate ? demoStatus?.gate_cached : demoStatus?.hall_cached);
    if (isCached) {
      try {
        cachedReplay = await apiFetch(`/api/demo/overlays/${role}`);
      } catch {
        cachedReplay = null;
      }
    }

    body.innerHTML = `
      <div class="cw-card" style="padding:20px;display:grid;grid-template-columns:1.6fr 1fr;gap:18px;align-items:start;">
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px;">
            <div>
              <strong style="font-size:1.05rem;">${escapeHtml(title)}</strong>
              <div style="font-size:0.78rem;color:var(--text-secondary);">
                ${cachedReplay ? `Cached instant replay synced to video timestamp (${cachedReplay.frames.length} overlay keyframes)` : 'Streaming live simulated frames via WebSocket (click Pre-analyze above for full-FPS Range replay)'}
              </div>
            </div>
            <span class="cw-badge ${cachedReplay ? 'badge-ok' : 'badge-warn'}">${replayMode && cachedReplay ? 'Replay Mode (Cached Only)' : cachedReplay ? 'Range + Synced Cache' : 'Live WS Simulation'}</span>
          </div>

          <div class="cam-stage">
            ${cachedReplay
        ? `<video id="s2Video" controls autoplay loop muted playsinline src="${withToken(`/api/demo/video/${role}`)}"></video>`
        : `<img id="s2SimImg" class="sim-frame" alt="Simulated stage"/>`}
            <canvas id="s2Canvas" class="overlay-canvas"></canvas>
            <div class="hud-top-row">
              <span class="cw-badge badge-live"><span class="live-dot"></span> ${role.toUpperCase()}</span>
              <div id="s2HudRow" style="display:flex;gap:6px;flex-wrap:wrap;"></div>
            </div>
          </div>

          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-top:10px;">
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
              ${cachedReplay ? `
                <button id="s2PlayBtn" class="cw-btn cw-btn-ghost" style="padding:5px 10px;font-size:0.75rem;">Play</button>
                <button id="s2PauseBtn" class="cw-btn cw-btn-ghost" style="padding:5px 10px;font-size:0.75rem;">Pause</button>
                <button id="s2RestartBtn" class="cw-btn cw-btn-ghost" style="padding:5px 10px;font-size:0.75rem;">Restart</button>
                <button class="cw-pill s2-speed active" data-spd="1" style="padding:4px 9px;font-size:0.74rem;">x1</button>
                <button class="cw-pill s2-speed" data-spd="2" style="padding:4px 9px;font-size:0.74rem;">x2</button>
                <button class="cw-pill s2-speed" data-spd="4" style="padding:4px 9px;font-size:0.74rem;">x4</button>
              ` : ''}
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
              <button class="cw-btn cw-btn-ghost s2-cap-preset" data-cap="10" style="padding:5px 9px;font-size:0.74rem;">Cap 10</button>
              <button class="cw-btn cw-btn-ghost s2-cap-preset" data-cap="20" style="padding:5px 9px;font-size:0.74rem;">Cap 20</button>
              <button id="s2Sim5Btn" class="cw-btn cw-btn-primary" style="padding:5px 11px;font-size:0.75rem;">Simulate +5 people</button>
            </div>
          </div>
          <div id="s2VenueBanner" style="margin-top:8px;font-size:0.78rem;color:var(--text-secondary);"></div>
        </div>

        <div style="display:flex;flex-direction:column;gap:12px;">
          <div class="cw-card" style="padding:14px;background:var(--bg-inset);" id="s2MetricsCard">
            Loading telemetry...
          </div>
          <div class="cw-card" style="padding:14px;max-height:220px;overflow-y:auto;" id="s2EventsBox">
            <strong style="font-size:0.86rem;display:block;margin-bottom:6px;">Timeline Events</strong>
            <div style="font-size:0.78rem;color:var(--text-muted);">Waiting for playback...</div>
          </div>
        </div>
      </div>
    `;

    const canvasEl = document.getElementById('s2Canvas');
    const hudRow = document.getElementById('s2HudRow');
    const metricsCard = document.getElementById('s2MetricsCard');
    const eventsBox = document.getElementById('s2EventsBox');
    const venueBanner = document.getElementById('s2VenueBanner');
    let liveHallBase = Number(cachedReplay?.venue_status?.starting_count ?? cachedReplay?.hall_baseline ?? 0);
    let liveVenueCap = Number(cachedReplay?.venue_status?.capacity ?? 43);

    function renderVenueLine(v) {
      if (!v) return;
      if (v.starting_count !== undefined && v.starting_count !== null) liveHallBase = Number(v.starting_count);
      if (v.capacity) liveVenueCap = Number(v.capacity);
      if (!venueBanner) return;
      const col = v.state === 'FULL' ? '#FCA5A5' : v.state === 'WARNING' ? '#FDE68A' : '#86EFAC';
      venueBanner.innerHTML = `Venue total: <strong style="color:${col};">${v.inside} / ${v.capacity} (${v.state})</strong> [Hall base ${v.starting_count ?? 0} + IN ${v.gate_in ?? 0} &minus; OUT ${v.gate_out ?? 0}] · <a href="/gate-display?token=${encodeURIComponent(v.display_token || '')}" target="_blank" rel="noopener" style="color:var(--orange-primary);text-decoration:underline;">Open Gate Display &nearr;</a>`;
    }
    apiFetch('/api/venue/status').then(renderVenueLine).catch(() => { });

    const s2VidCtrl = document.getElementById('s2Video');
    document.getElementById('s2PlayBtn')?.addEventListener('click', () => s2VidCtrl?.play().catch(() => { }));
    document.getElementById('s2PauseBtn')?.addEventListener('click', () => s2VidCtrl?.pause());
    document.getElementById('s2RestartBtn')?.addEventListener('click', () => {
      if (s2VidCtrl) { s2VidCtrl.currentTime = 0; s2VidCtrl.play().catch(() => { }); }
    });
    document.querySelectorAll('.s2-speed').forEach((btn) => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('.s2-speed').forEach((b) => b.classList.remove('active'));
        btn.classList.add('active');
        if (s2VidCtrl) s2VidCtrl.playbackRate = parseFloat(btn.dataset.spd || '1');
      });
    });
    document.querySelectorAll('.s2-cap-preset').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const cap = parseInt(btn.dataset.cap || '10', 10);
        try {
          const r = await apiFetch('/api/venue/capacity', { method: 'PUT', body: JSON.stringify({ capacity: cap, reason: 'Demo preset' }) });
          renderVenueLine(r.venue);
          showToast('Demo capacity updated', `Limit set to ${cap}`, 'info', { bypassMute: true });
        } catch (err) { showToast('Capacity error', err.message, 'error'); }
      });
    });
    document.getElementById('s2Sim5Btn')?.addEventListener('click', async () => {
      try {
        const r = await apiFetch('/api/venue/simulate-gate-in', { method: 'POST', body: JSON.stringify({ count: 5 }) });
        renderVenueLine(r.venue);
        showToast('Simulated +5 gate entries', `Inside: ${r.venue.inside}/${r.venue.capacity} (${r.venue.state})`, r.venue.state === 'FULL' ? 'warning' : 'info', { bypassMute: true });
      } catch (err) { showToast('Simulate error', err.message, 'error'); }
    });

    function updateCards(tel) {
      if (isGate && tel.gate) {
        const gIn = Number(tel.gate.in || 0);
        const gOut = Number(tel.gate.out || 0);
        const totalInside = Math.max(0, liveHallBase + gIn - gOut);
        hudRow.innerHTML = `
          <span class="cw-badge badge-neutral">HALL ${liveHallBase}</span>
          <span class="cw-badge badge-neutral">IN +${gIn}</span>
          <span class="cw-badge badge-neutral">OUT -${gOut}</span>
          <span class="cw-badge ${totalInside >= liveVenueCap ? 'badge-crit' : 'badge-warn'}">TOTAL ${totalInside}/${liveVenueCap}</span>
        `;
        metricsCard.innerHTML = `
          <div style="font-size:0.78rem;color:var(--text-secondary);">Hall Baseline + Virtual Gate Line</div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px;">
            <div><div style="font-size:0.72rem;color:var(--text-muted);">Initial Hall</div><strong style="font-size:1.35rem;">${liveHallBase}</strong></div>
            <div><div style="font-size:0.72rem;color:var(--text-muted);">Total Inside</div><strong style="font-size:1.45rem;color:${totalInside >= liveVenueCap ? '#EF4444' : '#FCD34D'};">${totalInside}/${liveVenueCap}</strong></div>
            <div><div style="font-size:0.72rem;color:var(--text-muted);">Gate IN</div><strong style="font-size:1.35rem;color:var(--orange-primary);">+${gIn}</strong></div>
            <div><div style="font-size:0.72rem;color:var(--text-muted);">Gate OUT</div><strong style="font-size:1.35rem;">-${gOut}</strong></div>
          </div>
        `;
      } else {
        const riskCls = tel.risk_level === 'CRITICAL' ? 'badge-crit' : tel.risk_level === 'HIGH' ? 'badge-warn' : 'badge-ok';
        hudRow.innerHTML = `
          <span class="cw-badge badge-neutral">Hall ${tel.count ?? 0} / ${tel.capacity ?? 12}</span>
          <span class="cw-badge ${riskCls}">Risk: ${tel.risk_level || 'LOW'}</span>
        `;
        metricsCard.innerHTML = `
          <div style="font-size:0.78rem;color:var(--text-secondary);">Hall Crowd &amp; Posture Telemetry</div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px;">
            <div><div style="font-size:0.72rem;color:var(--text-muted);">Hall Headcount</div><strong style="font-size:1.45rem;color:var(--orange-primary);">${tel.count ?? 0}/${tel.capacity ?? 12}</strong></div>
            <div><div style="font-size:0.72rem;color:var(--text-muted);">Initial Baseline</div><strong style="font-size:1.4rem;">${liveHallBase}</strong></div>
            <div><div style="font-size:0.72rem;color:var(--text-muted);">Peak Density</div><strong style="font-size:1.2rem;">${tel.peak_density ?? 0}</strong></div>
            <div><div style="font-size:0.72rem;color:var(--text-muted);">Speed</div><strong style="font-size:1.1rem;">${tel.median_speed ?? '--'} bh/s</strong></div>
            <div style="grid-column:1/-1;"><div style="font-size:0.72rem;color:var(--text-muted);">Alerts</div><strong style="font-size:0.95rem;color:#FCA5A5;">${escapeHtml((tel.active_alerts || []).join(', ') || 'None')}</strong></div>
          </div>
        `;
      }
    }

    if (cachedReplay && cachedReplay.frames?.length) {
      const videoEl = document.getElementById('s2Video');
      const frames = cachedReplay.frames;
      const lineCfg = cachedReplay.counting_line || null;
      const evList = cachedReplay.events || [];
      eventsBox.innerHTML = `
        <strong style="font-size:0.86rem;display:block;margin-bottom:6px;">Detected Events (${evList.length})</strong>
        ${evList.length ? evList.map((e) => `<div style="font-size:0.78rem;padding:4px 0;border-bottom:1px solid var(--border-subtle);"><strong>[${e.time_s}s]</strong> ${escapeHtml(e.alert)} (${e.state})</div>`).join('') : '<div style="font-size:0.78rem;color:var(--text-muted);">No anomalous transitions triggered.</div>'}
      `;

      const unbindSync = bindVideoOverlaySync(videoEl, canvasEl, (mediaTime) => {
        const best = interpolateOverlayFrame(frames, mediaTime);
        if (!best) return;
        const tel = {
          role,
          boxes: best.boxes || [],
          density_grid: best.density_grid || null,
          pose_keypoints: best.pose_keypoints || [],
          gate: best.gate || null,
          gate_trails: best.gate_trails || null,
          count: best.count,
          capacity: best.capacity,
          peak_density: best.peak_density,
          risk_level: best.risk_level,
          median_speed: best.median_speed,
          active_alerts: best.active_alerts || [],
        };
        drawTelemetryOverlay(canvasEl, tel, {
          sourceW: videoEl.videoWidth || cachedReplay.width || 640,
          sourceH: videoEl.videoHeight || cachedReplay.height || 360,
          countingLine: lineCfg,
        });
        updateCards(tel);
      });
      return unbindSync;
    }

    // Fallback: live simulated WebSocket stream when not pre-analyzed yet (disabled in Replay Mode)
    if (replayMode) {
      metricsCard.innerHTML = '<span class="cw-badge badge-warn">REPLAY MODE</span><div style="margin-top:8px;font-size:0.82rem;color:var(--text-secondary);">Offline Replay Mode is enabled, but no cached overlay exists yet. Click <strong>Pre-analyze footage</strong> above.</div>';
      return () => { };
    }
    const camObj = isGate ? demoStatus?.gate_camera : demoStatus?.hall_camera;
    if (!camObj) {
      metricsCard.innerHTML = 'No camera registered. Click <strong>Load demo footage</strong> above.';
      return () => { };
    }
    const simImg = document.getElementById('s2SimImg');
    const ws = new CameraWSClient(camObj.id, {
      streamSimulated: true,
      onTelemetry: (tel) => {
        if (tel.frame_b64 && simImg) simImg.src = 'data:image/jpeg;base64,' + tel.frame_b64;
        drawTelemetryOverlay(canvasEl, tel, {
          sourceW: simImg?.naturalWidth || 640,
          sourceH: simImg?.naturalHeight || 360,
          countingLine: camObj.counting_line,
        });
        updateCards(tel);
      },
    });
    ws.connect();
    return () => ws.close();
  }

  // --- STEP 4: PERSON SEARCH ("man in red hoodie") ---
  async function renderStage4Search(body) {
    body.innerHTML = `
      <div class="cw-card" style="padding:20px;display:grid;grid-template-columns:1.25fr 1fr;gap:18px;align-items:start;">
        <div>
          <form id="s4Form" style="display:flex;gap:8px;margin-bottom:12px;">
            <input id="s4Input" type="text" class="cw-input" value="man in red hoodie" placeholder="Describe person to find..."/>
            <button type="submit" class="cw-btn cw-btn-primary">Search</button>
          </form>
          <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px;">
            <button type="button" class="cw-pill s4-preset" data-q="man in red hoodie">man in red hoodie</button>
            <button type="button" class="cw-pill s4-preset" data-q="woman in green jacket">woman in green jacket</button>
            <button type="button" class="cw-pill s4-preset" data-q="dark clothing">dark clothing</button>
          </div>
          <div id="s4Results" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px;">
            <div style="color:var(--text-muted);font-size:0.84rem;">Searching...</div>
          </div>
          <div style="margin-top:12px;font-size:0.76rem;color:var(--text-muted);">
            Search uses appearance descriptions only, no face recognition.
          </div>
        </div>
        <div class="cw-card" style="padding:14px;background:var(--bg-inset);">
          <strong id="s4PrevTitle" style="display:block;font-size:0.9rem;margin-bottom:8px;">Timestamp Replay</strong>
          <div class="cam-stage">
            <video id="s4Video" controls playsinline style="display:none;"></video>
            <img id="s4Img" class="sim-frame" alt="Crop snapshot" style="display:none;"/>
            <canvas id="s4Canvas" class="overlay-canvas"></canvas>
          </div>
        </div>
      </div>
    `;

    let activeHit = null;
    const vidEl = document.getElementById('s4Video');
    const imgEl = document.getElementById('s4Img');
    const cEl = document.getElementById('s4Canvas');

    function drawBox() {
      if (!activeHit || !cEl) return;
      const cw = cEl.clientWidth || 420;
      const ch = cEl.clientHeight || 240;
      cEl.width = cw; cEl.height = ch;
      const ctx = cEl.getContext('2d');
      ctx.clearRect(0, 0, cw, ch);
      const sw = vidEl.style.display !== 'none' ? (vidEl.videoWidth || 640) : (imgEl.naturalWidth || 320);
      const sh = vidEl.style.display !== 'none' ? (vidEl.videoHeight || 360) : (imgEl.naturalHeight || 320);
      const r = computeContainRect(cw, ch, sw, sh);
      const [nx1, ny1, nx2, ny2] = activeHit.bbox || [0.1, 0.1, 0.9, 0.9];
      const x = vidEl.style.display !== 'none' ? r.x + nx1 * r.w : r.x + 6;
      const y = vidEl.style.display !== 'none' ? r.y + ny1 * r.h : r.y + 6;
      const w = vidEl.style.display !== 'none' ? (nx2 - nx1) * r.w : r.w - 12;
      const h = vidEl.style.display !== 'none' ? (ny2 - ny1) * r.h : r.h - 12;
      ctx.strokeStyle = '#F26B1D';
      ctx.lineWidth = 3;
      ctx.strokeRect(x, y, w, h);
    }
    vidEl.addEventListener('seeked', drawBox);
    imgEl.addEventListener('load', drawBox);

    let disposed = false;
    function jumpHit(hit) {
      if (disposed || !body.isConnected) return;
      const titleEl = document.getElementById('s4PrevTitle');
      if (!titleEl || !vidEl || !imgEl) return;
      activeHit = hit;
      titleEl.textContent = `${hit.source_name} · ${Number(hit.timestamp_s || 0).toFixed(1)}s (${hit.match_score}% match score)`;
      if (hit.video_url) {
        imgEl.style.display = 'none';
        vidEl.style.display = 'block';
        const targetSrc = withToken(hit.video_url);
        const rawSeek = hit.start_time !== undefined && hit.start_time !== null
          ? Number(hit.start_time)
          : Math.max(0, Number(hit.timestamp_s || 0) - 1.5);
        const seekAndPlay = () => {
          const dur = Number.isFinite(vidEl.duration) && vidEl.duration > 0 ? vidEl.duration : rawSeek + 1;
          vidEl.currentTime = Math.min(Math.max(0, rawSeek), Math.max(0, dur - 0.1));
          vidEl.play().catch(() => { });
          drawBox();
        };
        let curPath = '';
        let nextPath = '';
        try {
          curPath = vidEl.src ? new URL(vidEl.src, window.location.origin).pathname : '';
          nextPath = new URL(targetSrc, window.location.origin).pathname;
        } catch {
          curPath = vidEl.src || '';
          nextPath = hit.video_url;
        }
        if (curPath !== nextPath) {
          vidEl.onloadedmetadata = () => {
            vidEl.onloadedmetadata = null;
            seekAndPlay();
          };
          vidEl.src = targetSrc;
          vidEl.load();
        } else if (vidEl.readyState < 1) {
          vidEl.onloadedmetadata = () => {
            vidEl.onloadedmetadata = null;
            seekAndPlay();
          };
        } else {
          seekAndPlay();
        }
      } else {
        vidEl.style.display = 'none';
        imgEl.style.display = 'block';
        imgEl.src = withToken(hit.thumbnail_url);
      }
    }

    async function doSearch(q) {
      const box = document.getElementById('s4Results');
      if (!box || disposed || !body.isConnected) return;
      const res = await apiFetch('/api/search', { method: 'POST', body: JSON.stringify({ query: q, top_k: 6 }) });
      if (disposed || !body.isConnected || !box.isConnected) return;
      const hits = res.results || [];
      if (!hits.length) {
        box.innerHTML = '<div style="grid-column:1/-1;color:var(--text-secondary);font-size:0.84rem;">No indexed person crops yet. Click Pre-analyze footage above first.</div>';
        return;
      }
      box.innerHTML = hits.map((h, i) => `
        <div class="cw-card" style="padding:8px;display:flex;flex-direction:column;gap:6px;">
          <img src="${withToken(h.thumbnail_url)}" alt="Hit" style="width:100%;aspect-ratio:16/10;object-fit:cover;border-radius:8px;"/>
          <div style="font-size:0.74rem;display:flex;justify-content:space-between;">
            <strong>${h.match_score}% match score</strong>
            <span style="color:var(--text-muted);">${formatUtcTime(h.timestamp_s)}</span>
          </div>
          <button type="button" class="cw-btn cw-btn-primary s4-jump" data-i="${i}" style="padding:5px 8px;font-size:0.74rem;">Jump to timestamp</button>
        </div>
      `).join('');
      box.querySelectorAll('.s4-jump').forEach((b) => b.addEventListener('click', () => jumpHit(hits[parseInt(b.dataset.i, 10)])));
      jumpHit(hits[0]);
    }

    document.getElementById('s4Form')?.addEventListener('submit', (e) => {
      e.preventDefault();
      doSearch(document.getElementById('s4Input')?.value.trim() || 'man in red hoodie');
    });
    document.querySelectorAll('.s4-preset').forEach((p) => {
      p.addEventListener('click', () => {
        const inp = document.getElementById('s4Input');
        if (inp) inp.value = p.dataset.q;
        doSearch(p.dataset.q);
      });
    });
    await doSearch('man in red hoodie');
    return () => { disposed = true; };
  }

  // --- STEP 5: ALERTS & ANALYTICS ---
  async function renderStage5AlertsAnalytics(body) {
    const [alRes, sumRes] = await Promise.all([
      apiFetch('/api/alerts?status=all&limit=10'),
      apiFetch('/api/analytics/summary'),
    ]);
    if (!body.isConnected) return () => { };
    const alerts = alRes.alerts || [];
    body.innerHTML = `
      <div style="display:grid;grid-template-columns:1.2fr 1fr;gap:18px;align-items:start;">
        <div class="cw-card" style="padding:18px;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
            <strong style="font-size:1rem;">Recent Alerts (${alerts.length})</strong>
            <a href="#alerts" style="font-size:0.8rem;color:var(--orange-primary);">Open Alerts Tab &rarr;</a>
          </div>
          <div style="display:flex;flex-direction:column;gap:8px;max-height:300px;overflow-y:auto;">
            ${alerts.length ? alerts.map((a) => `
              <div style="padding:10px 12px;background:var(--bg-inset);border-radius:10px;display:flex;justify-content:space-between;align-items:center;gap:10px;">
                <div style="min-width:0;">
                  <div style="font-size:0.84rem;font-weight:700;">${escapeHtml(a.message)}</div>
                  <div style="font-size:0.74rem;color:var(--text-muted);">${escapeHtml(a.alert_type)} · status: ${escapeHtml(a.status)}</div>
                </div>
                ${a.status === 'new' ? `<button class="cw-btn cw-btn-ghost s5-ack" data-id="${a.id}" style="padding:5px 10px;font-size:0.74rem;">Ack</button>` : ''}
              </div>
            `).join('') : '<div style="color:var(--text-muted);font-size:0.84rem;">No alerts recorded yet.</div>'}
          </div>
        </div>
        <div class="cw-card" style="padding:18px;display:flex;flex-direction:column;gap:12px;">
          <strong style="font-size:1rem;">Venue Analytics Summary</strong>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
            <div style="background:var(--bg-inset);padding:12px;border-radius:12px;"><div style="font-size:0.74rem;color:var(--text-muted);">Peak Headcount</div><strong style="font-size:1.5rem;">${sumRes.peak_today ?? 0}</strong></div>
            <div style="background:var(--bg-inset);padding:12px;border-radius:12px;"><div style="font-size:0.74rem;color:var(--text-muted);">Gate Entries</div><strong style="font-size:1.5rem;color:var(--orange-primary);">${sumRes.total_entries ?? 0}</strong></div>
          </div>
          <div style="display:flex;gap:10px;margin-top:4px;">
            <button id="s5CsvBtn" class="cw-btn cw-btn-primary">Export Analytics CSV</button>
            <a href="#analytics" class="cw-btn cw-btn-ghost">Open Full Analytics</a>
          </div>
        </div>
      </div>
    `;
    body.querySelectorAll('.s5-ack').forEach((b) => {
      b.addEventListener('click', async () => {
        await apiFetch(`/api/alerts/${b.dataset.id}`, { method: 'PATCH', body: JSON.stringify({ status: 'ack' }) });
        showToast('Alert acknowledged', '', 'info', { bypassMute: true });
        renderStage5AlertsAnalytics(body);
      });
    });
    document.getElementById('s5CsvBtn')?.addEventListener('click', () => {
      window.open(withToken('/api/analytics/summary.csv'), '_blank');
    });
    return () => { };
  }

  function onDemoKeyDown(e) {
    const tag = (e.target?.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
    if (e.key === 'ArrowRight' || e.key === 'n' || e.key === 'N') {
      if (activeStep < STEPS.length) { playBothActive = false; activeStep += 1; renderFrame(); }
    } else if (e.key === 'ArrowLeft' || e.key === 'p' || e.key === 'P') {
      if (activeStep > 1) { playBothActive = false; activeStep -= 1; renderFrame(); }
    } else if (e.code === 'Space') {
      const vids = Array.from(document.querySelectorAll('#demoStepBody video'));
      if (vids.length) {
        e.preventDefault();
        const shouldPlay = vids.some((v) => v.paused);
        vids.forEach((v) => (shouldPlay ? v.play().catch(() => {}) : v.pause()));
      }
    } else if (e.key === '1' || e.key === '2' || e.key === '4') {
      const spd = parseInt(e.key, 10);
      document.querySelectorAll('#demoStepBody video').forEach((v) => { v.playbackRate = spd; });
    }
  }
  window.addEventListener('keydown', onDemoKeyDown);

  renderFrame();
  return () => {
    window.removeEventListener('keydown', onDemoKeyDown);
    if (pollTimer) clearInterval(pollTimer);
    if (cleanupStep) {
      try { cleanupStep(); } catch { }
    }
  };
}
