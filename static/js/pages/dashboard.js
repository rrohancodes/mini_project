/**
 * Live Workspace Dashboard (`#dashboard`):
 *   - Side-by-side Gate + Hall live panels with local `<video>` + transparent `<canvas>` overlay
 *   - Gate net-inside vs Hall headcount mismatch indicator
 *   - 4 KPI Cards (Inside now, Peak today, Total entries, Active alerts)
 *   - Smooth orange Chart.js occupancy timeline curve
 *   - Right-column Assistant & Alerts live chat stream with search bottom bar
 */
import { apiFetch, escapeHtml, formatUtcTime, showToast, withToken } from '../api.js';
import { listVideoInputDevices, WebcamStreamer } from '../camera.js';
import { drawTelemetryOverlay } from '../overlay.js';
import { CameraWSClient } from '../ws.js';

export async function mountDashboard(container, sharedState) {
  let cameras = [];
  let summary = sharedState.latestSummary || {
    inside_now: 0, peak_today: 0, total_entries: 0, active_alerts: 0,
    gate_inside: 0, hall_headcount: 0, mismatch_flag: false,
  };
  let occupancySeries = [];
  let devices = [];

  let venueStatus = null;
  try {
    const [camRes, sumRes, occRes, devList, venRes] = await Promise.all([
      apiFetch('/api/cameras'),
      apiFetch('/api/analytics/summary'),
      apiFetch('/api/analytics/occupancy'),
      listVideoInputDevices(),
      apiFetch('/api/venue/status'),
    ]);
    cameras = camRes.cameras || [];
    summary = sumRes;
    occupancySeries = occRes.series || [];
    devices = devList || [];
    venueStatus = venRes;
  } catch (err) {
    container.innerHTML = `<div class="cw-card" style="padding:24px;color:#FCA5A5;">Dashboard failed to load: ${escapeHtml(err.message)}</div>`;
    return;
  }

  // Pick initial Gate + Hall cameras (or first two available)
  let slotACam = cameras.find((c) => c.role === 'gate') || cameras[0] || null;
  let slotBCam = cameras.find((c) => c.role === 'hall' && c.id !== slotACam?.id) || cameras.find((c) => c.id !== slotACam?.id) || null;

  container.innerHTML = `
    <div class="cw-fade-in" style="display:grid;grid-template-columns:1fr 330px;gap:20px;align-items:start;">
      <!-- LEFT MAIN TELEMETRY COLUMN -->
      <div style="display:flex;flex-direction:column;gap:18px;min-width:0;">
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <a href="#demo" class="cw-btn cw-btn-primary" style="padding:7px 14px;font-size:0.8rem;">Live Camera Proof &amp; Guided Demo &rarr;</a>
            <button id="loadDemoFootBtn" class="cw-btn cw-btn-ghost" style="padding:7px 14px;font-size:0.8rem;">Load Demo Footage</button>
          </div>
          <span style="font-size:0.78rem;color:var(--text-muted);">Supports dual simultaneous WebSockets + Range replay</span>
        </div>

        <!-- Two Live Camera Panels -->
        ${cameras.length === 0 ? `
          <div class="cw-card" style="padding:32px;text-align:center;">
            <h2 style="margin:0 0 8px;">No cameras configured for this company yet</h2>
            <p style="color:var(--text-secondary);font-size:0.9rem;margin:0 0 18px;">
              Add a webcam or click below to seed Demo Main Gate (counting line) + Main Hall (heatmap) using bundled <code>test.mp4</code>.
            </p>
            <div style="display:flex;gap:10px;justify-content:center;flex-wrap:wrap;">
              <button id="seedPairBtn" class="cw-btn cw-btn-primary">Create Gate + Hall Simulated Cameras</button>
              <a href="#cameras" class="cw-btn cw-btn-ghost">Configure Manually</a>
            </div>
          </div>
        ` : `
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:16px;">
            ${renderCameraCardHtml('A', slotACam, cameras, devices)}
            ${renderCameraCardHtml('B', slotBCam, cameras, devices)}
          </div>
        `}

        <!-- Live Venue Capacity Control Card -->
        <div id="venueCapCard" class="cw-card" style="padding:18px 20px;display:flex;flex-direction:column;gap:12px;">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
            <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
              <strong style="font-size:1rem;">Live Venue Capacity</strong>
              <span id="vcStateBadge" class="cw-badge badge-ok">${escapeHtml(venueStatus?.state || 'NORMAL')}</span>
              <span id="vcFraction" style="font-size:1.1rem;font-weight:800;">${venueStatus?.inside ?? 0} / ${venueStatus?.capacity ?? 43}</span>
              <span id="vcFreeText" style="font-size:0.82rem;color:var(--text-secondary);">(${venueStatus?.free ?? 43} spots left)</span>
            </div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <a id="vcGateDisplayLink" href="/gate-display?token=${encodeURIComponent(venueStatus?.display_token || '')}" target="_blank" rel="noopener" class="cw-btn cw-btn-ghost" style="padding:6px 12px;font-size:0.78rem;">Gate Display &nearr;</a>
            </div>
          </div>

          <div style="height:12px;background:#232626;border-radius:999px;overflow:hidden;">
            <div id="vcProgressBar" style="height:100%;width:${Math.min(100, venueStatus?.pct || 0)}%;background:#22C55E;border-radius:999px;transition:width 0.3s ease,background-color 0.3s ease;"></div>
          </div>

          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <label style="font-size:0.78rem;color:var(--text-secondary);">Capacity:
                <input id="vcCapInput" type="number" min="1" max="50000" value="${venueStatus?.capacity ?? 43}" class="cw-input" style="width:76px;padding:5px 8px;font-size:0.82rem;margin-left:4px;"/>
              </label>
              <button id="vcSaveCapBtn" class="cw-btn cw-btn-primary" style="padding:6px 12px;font-size:0.78rem;">Save</button>
              <label style="font-size:0.78rem;color:var(--text-secondary);margin-left:6px;">Hall Baseline:
                <input id="vcStartInput" type="number" min="0" max="50000" value="${venueStatus?.starting_count ?? 0}" class="cw-input" style="width:68px;padding:5px 8px;font-size:0.82rem;margin-left:4px;"/>
              </label>
              <button id="vcSetStartBtn" class="cw-btn cw-btn-ghost" style="padding:6px 10px;font-size:0.78rem;">Set</button>
              <button id="vcSyncHallBtn" class="cw-btn cw-btn-ghost" style="padding:6px 10px;font-size:0.78rem;" title="Seed baseline from current Hall camera count">Sync Hall</button>
            </div>
            <div style="display:flex;align-items:center;gap:6px;">
              <button id="vcPlusOneBtn" class="cw-btn cw-btn-ghost" style="padding:6px 12px;font-size:0.82rem;font-weight:700;">+1</button>
              <button id="vcMinusOneBtn" class="cw-btn cw-btn-ghost" style="padding:6px 12px;font-size:0.82rem;font-weight:700;">-1</button>
              <button id="vcResetBtn" class="cw-btn cw-btn-ghost" style="padding:6px 12px;font-size:0.78rem;color:#FCA5A5;">Reset</button>
            </div>
          </div>

          <div id="vcResetConfirm" style="display:none;align-items:center;justify-content:space-between;gap:10px;padding:10px 14px;background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.4);border-radius:12px;">
            <span style="font-size:0.8rem;color:#FCA5A5;">Reset inside count &amp; gate counters to 0? (Logged to audit trail)</span>
            <div style="display:flex;gap:8px;">
              <button id="vcResetConfirmYes" class="cw-btn cw-btn-primary" style="padding:5px 12px;font-size:0.76rem;background:#EF4444;">Confirm Reset</button>
              <button id="vcResetConfirmNo" class="cw-btn cw-btn-ghost" style="padding:5px 10px;font-size:0.76rem;">Cancel</button>
            </div>
          </div>

          <div style="font-size:0.74rem;color:var(--text-muted);display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;">
            <span>Hall Base: <strong id="vcStartBase">${venueStatus?.starting_count ?? 0}</strong> + Gate IN: <strong id="vcGateIn">${venueStatus?.gate_in ?? 0}</strong> &minus; Gate OUT: <strong id="vcGateOut">${venueStatus?.gate_out ?? 0}</strong> = Total: <strong id="vcInsideFormula" style="color:#fff;">${venueStatus?.inside ?? 0}</strong></span>
            <span>Advisory only: alerts and signage do not physically block entry.</span>
          </div>
        </div>

        <!-- Gate vs Hall Mismatch Warning Banner -->
        <div id="mismatchBanner" class="cw-card" style="display:${summary.mismatch_flag ? 'flex' : 'none'};padding:12px 18px;align-items:center;justify-content:space-between;background:var(--amber-soft);border-color:rgba(245,158,11,0.4);">
          <div style="display:flex;align-items:center;gap:10px;font-size:0.85rem;">
            <span class="cw-badge badge-warn">COUNT MISMATCH</span>
            <span id="mismatchText">Gate net inside (${summary.gate_inside}) differs from Hall headcount (${summary.hall_headcount}). Check exits or occlusions.</span>
          </div>
        </div>

        <!-- 4 KPI Summary Cards -->
        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:14px;">
          <div class="cw-card" style="padding:18px 20px;">
            <div style="font-size:0.8rem;color:var(--text-secondary);">Inside now</div>
            <div id="kpiInsideNow" style="font-size:2rem;font-weight:800;margin-top:4px;">${summary.inside_now ?? 0}</div>
          </div>
          <div class="cw-card" style="padding:18px 20px;">
            <div style="font-size:0.8rem;color:var(--text-secondary);">Peak today</div>
            <div id="kpiPeakToday" style="font-size:2rem;font-weight:800;margin-top:4px;">${summary.peak_today ?? 0}</div>
          </div>
          <div class="cw-card" style="padding:18px 20px;">
            <div style="font-size:0.8rem;color:var(--text-secondary);">Total entries</div>
            <div id="kpiTotalEntries" style="font-size:2rem;font-weight:800;margin-top:4px;">${summary.total_entries ?? 0}</div>
          </div>
          <div class="cw-card" style="padding:18px 20px;">
            <div style="font-size:0.8rem;color:var(--text-secondary);">Active alerts</div>
            <div id="kpiActiveAlerts" style="font-size:2rem;font-weight:800;margin-top:4px;color:${(summary.active_alerts || 0) > 0 ? '#FCA5A5' : '#fff'};">${summary.active_alerts ?? 0}</div>
          </div>
        </div>

        <!-- Occupancy Trend Curve -->
        <div class="cw-card" style="padding:18px 20px;">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
            <span style="font-weight:700;font-size:0.95rem;">Live Venue Occupancy Trend</span>
            <a href="#analytics" style="font-size:0.8rem;color:var(--orange-primary);font-weight:600;">Full Analytics &rarr;</a>
          </div>
          <div style="height:200px;position:relative;">
            <canvas id="dashOccupancyChart"></canvas>
          </div>
        </div>
      </div>

      <!-- RIGHT SIDEBAR: ASSISTANT & ALERTS -->
      <aside class="alerts-rail">
        <div style="padding:16px 18px;border-bottom:1px solid var(--border-subtle);display:flex;align-items:center;justify-content:space-between;">
          <span style="font-weight:700;font-size:1rem;">Assistant &amp; Alerts</span>
          <a href="#alerts" style="font-size:0.78rem;color:var(--orange-primary);font-weight:600;">All alerts</a>
        </div>
        <div id="dashAlertBubbles" style="flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:12px;"></div>
        <form id="dashAssistantForm" style="padding:12px;border-top:1px solid var(--border-subtle);display:flex;gap:8px;align-items:center;">
          <input id="dashAssistantInput" type="text" class="cw-input" style="border-radius:999px;padding:9px 14px;font-size:0.82rem;" placeholder="Ask: find a man in a red hoodie..."/>
          <button type="submit" class="cw-btn cw-btn-primary" style="width:38px;height:38px;padding:0;border-radius:50%;shrink:0;">&rarr;</button>
        </form>
      </aside>
    </div>
  `;

  // Handle seed demo cameras button & top Load Demo Footage shortcut
  document.getElementById('loadDemoFootBtn')?.addEventListener('click', async (e) => {
    e.target.disabled = true;
    try {
      await apiFetch('/api/demo/load', { method: 'POST' });
      showToast('Stage 2 demo cameras ready!', '', 'info', { bypassMute: true });
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    } catch (err) {
      showToast('Load demo failed', err.message, 'error');
      e.target.disabled = false;
    }
  });

  document.getElementById('seedPairBtn')?.addEventListener('click', async (e) => {
    e.target.disabled = true;
    try {
      await apiFetch('/api/demo/load', { method: 'POST' });
      showToast('Simulated Gate & Hall cameras created!', '', 'info', { bypassMute: true });
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    } catch (err) {
      showToast('Failed to seed cameras', err.message, 'error');
      e.target.disabled = false;
    }
  });

  function applyVenueStatus(v) {
    if (!v) return;
    const badge = document.getElementById('vcStateBadge');
    const frac = document.getElementById('vcFraction');
    const freeEl = document.getElementById('vcFreeText');
    const bar = document.getElementById('vcProgressBar');
    const stBase = document.getElementById('vcStartBase');
    const gIn = document.getElementById('vcGateIn');
    const gOut = document.getElementById('vcGateOut');
    const insideForm = document.getElementById('vcInsideFormula');
    const capIn = document.getElementById('vcCapInput');
    const stIn = document.getElementById('vcStartInput');
    if (frac) frac.textContent = `${v.inside} / ${v.capacity}`;
    if (freeEl) {
      freeEl.textContent = v.state === 'FULL'
        ? (v.over_by > 0 ? `(Over capacity by ${v.over_by})` : '(VENUE FULL)')
        : `(${v.free} spots left · ${v.pct}%)`;
    }
    if (stBase) stBase.textContent = v.starting_count ?? 0;
    if (gIn) gIn.textContent = v.gate_in ?? 0;
    if (gOut) gOut.textContent = v.gate_out ?? 0;
    if (insideForm) insideForm.textContent = v.inside ?? 0;
    if (capIn && document.activeElement !== capIn) capIn.value = v.capacity;
    if (stIn && document.activeElement !== stIn) stIn.value = v.starting_count ?? 0;
    if (badge) {
      badge.textContent = v.state === 'FULL' ? 'FULL' : v.state === 'WARNING' ? 'WARNING' : 'NORMAL';
      badge.className = `cw-badge ${v.state === 'FULL' ? 'badge-crit' : v.state === 'WARNING' ? 'badge-warn' : 'badge-ok'}`;
    }
    if (bar) {
      bar.style.width = `${Math.min(100, Math.max(0, v.pct || 0))}%`;
      bar.style.background = v.state === 'FULL' ? '#EF4444' : v.state === 'WARNING' ? '#F59E0B' : '#22C55E';
    }
    const mb = document.getElementById('mismatchBanner');
    const mt = document.getElementById('mismatchText');
    if (mb && mt && v.hall_headcount !== null && v.hall_headcount !== undefined) {
      mb.style.display = v.mismatch_flag ? 'flex' : 'none';
      mt.textContent = `Gate inside (${v.inside}) differs from Hall headcount (${v.hall_headcount}) by ${v.mismatch_diff}.`;
    }
  }
  applyVenueStatus(venueStatus);

  document.getElementById('vcSaveCapBtn')?.addEventListener('click', async () => {
    const val = parseInt(document.getElementById('vcCapInput')?.value || '43', 10);
    try {
      const res = await apiFetch('/api/venue/capacity', { method: 'PUT', body: JSON.stringify({ capacity: Math.max(1, val) }) });
      applyVenueStatus(res.venue);
      showToast('Capacity saved', `Venue limit set to ${res.venue.capacity}`, 'info', { bypassMute: true });
    } catch (err) {
      showToast('Capacity update failed', err.message, 'error');
    }
  });

  document.getElementById('vcSetStartBtn')?.addEventListener('click', async () => {
    const val = parseInt(document.getElementById('vcStartInput')?.value || '0', 10);
    try {
      const res = await apiFetch('/api/venue/adjust', { method: 'POST', body: JSON.stringify({ starting_count: Math.max(0, val), reason: 'Dashboard starting count' }) });
      applyVenueStatus(res.venue);
      showToast('Hall baseline updated', `Inside now: ${res.venue.inside}`, 'info', { bypassMute: true });
    } catch (err) {
      showToast('Update failed', err.message, 'error');
    }
  });

  document.getElementById('vcSyncHallBtn')?.addEventListener('click', async () => {
    try {
      const res = await apiFetch('/api/venue/sync-hall-baseline', { method: 'POST' });
      applyVenueStatus(res.venue);
      showToast('Hall baseline synced', `Baseline: ${res.venue.starting_count} • Total inside: ${res.venue.inside}`, 'info', { bypassMute: true });
    } catch (err) {
      showToast('Sync failed', err.message, 'error');
    }
  });

  document.getElementById('vcPlusOneBtn')?.addEventListener('click', async () => {
    try {
      const res = await apiFetch('/api/venue/adjust', { method: 'POST', body: JSON.stringify({ delta: 1, reason: 'Manual +1' }) });
      applyVenueStatus(res.venue);
    } catch (err) { showToast('Adjust failed', err.message, 'error'); }
  });

  document.getElementById('vcMinusOneBtn')?.addEventListener('click', async () => {
    try {
      const res = await apiFetch('/api/venue/adjust', { method: 'POST', body: JSON.stringify({ delta: -1, reason: 'Manual -1' }) });
      applyVenueStatus(res.venue);
    } catch (err) { showToast('Adjust failed', err.message, 'error'); }
  });

  const resetBox = document.getElementById('vcResetConfirm');
  document.getElementById('vcResetBtn')?.addEventListener('click', () => {
    if (resetBox) resetBox.style.display = 'flex';
  });
  document.getElementById('vcResetConfirmNo')?.addEventListener('click', () => {
    if (resetBox) resetBox.style.display = 'none';
  });
  document.getElementById('vcResetConfirmYes')?.addEventListener('click', async () => {
    if (resetBox) resetBox.style.display = 'none';
    try {
      const res = await apiFetch('/api/venue/reset', { method: 'POST', body: JSON.stringify({ reason: 'Dashboard reset' }) });
      applyVenueStatus(res.venue);
      showToast('Counts reset', 'Inside count & gate counters reset to 0.', 'info', { bypassMute: true });
    } catch (err) { showToast('Reset failed', err.message, 'error'); }
  });

  // Render initial alert bubbles & KPIs
  renderAlertBubbles(sharedState.latestAlerts);
  updateKpiDom(summary);

  // Build Chart.js occupancy wave
  let occChart = buildOccupancyChart(document.getElementById('dashOccupancyChart'), occupancySeries);

  // Wire live Alerts WS callbacks into Dashboard
  sharedState.onAlertsEvent = (msg) => {
    renderAlertBubbles(sharedState.latestAlerts);
    if (msg.venue) applyVenueStatus(msg.venue);
    if (msg.summary) {
      updateKpiDom(msg.summary);
      if (occChart) {
        const label = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
        occChart.data.labels.push(label);
        occChart.data.datasets[0].data.push(msg.summary.inside_now || 0);
        if (occChart.data.labels.length > 40) {
          occChart.data.labels.shift();
          occChart.data.datasets[0].data.shift();
        }
        occChart.update('none');
      }
    }
  };

  // Assistant bottom search bar routes straight to Person Search
  document.getElementById('dashAssistantForm')?.addEventListener('submit', (e) => {
    e.preventDefault();
    const q = document.getElementById('dashAssistantInput').value.trim();
    if (!q) return;
    sessionStorage.setItem('cw_pending_search', q);
    window.location.hash = '#search';
  });

  // Active camera streams lifecycle controller
  const slotControllers = {};
  function stopSlot(slotKey) {
    const ctrl = slotControllers[slotKey];
    if (!ctrl) return;
    ctrl.streamer?.stop();
    ctrl.ws?.close();
    delete slotControllers[slotKey];
    const dot = document.getElementById(`slot${slotKey}LiveBadge`);
    if (dot) dot.style.opacity = '0.4';
  }

  async function startSlot(slotKey, camObj) {
    stopSlot(slotKey);
    if (!camObj) return;
    const videoEl = document.getElementById(`slot${slotKey}Video`);
    const simImg = document.getElementById(`slot${slotKey}SimImg`);
    const canvasEl = document.getElementById(`slot${slotKey}Canvas`);
    const errEl = document.getElementById(`slot${slotKey}Error`);
    const liveBadge = document.getElementById(`slot${slotKey}LiveBadge`);
    const devSel = document.getElementById(`slot${slotKey}DeviceSel`);

    if (errEl) errEl.style.display = 'none';
    if (liveBadge) liveBadge.style.opacity = '1';

    const isSim = camObj.source_type === 'simulated';
    if (videoEl) videoEl.style.display = isSim ? 'none' : 'block';
    if (simImg) simImg.style.display = isSim ? 'block' : 'none';

    const ws = new CameraWSClient(camObj.id, {
      streamSimulated: isSim,
      onStatus: (st, msg) => {
        if (st === 'error' && errEl) {
          errEl.textContent = msg;
          errEl.style.display = 'flex';
        }
      },
      onTelemetry: (tel, meta = {}) => {
        let srcW = 640;
        let srcH = 360;
        if (tel.frame_b64 && simImg) {
          simImg.src = 'data:image/jpeg;base64,' + tel.frame_b64;
          if (simImg.naturalWidth) {
            srcW = simImg.naturalWidth;
            srcH = simImg.naturalHeight;
          }
        } else if (videoEl && videoEl.videoWidth) {
          srcW = videoEl.videoWidth;
          srcH = videoEl.videoHeight;
        }
        drawTelemetryOverlay(canvasEl, tel, {
          sourceW: srcW,
          sourceH: srcH,
          countingLine: camObj.counting_line,
        });
        updateSlotBadges(slotKey, tel, meta.latencyMs);
      },
    });
    ws.connect();

    let streamer = null;
    if (!isSim && videoEl) {
      const deviceId = devSel?.value || camObj.source_ref || '';
      streamer = new WebcamStreamer(videoEl, ws, {
        deviceId,
        fps: 8,
        onError: (msg) => {
          if (errEl) {
            errEl.textContent = msg;
            errEl.style.display = 'flex';
          }
        },
      });
      await streamer.start();
    }
    slotControllers[slotKey] = { ws, streamer, camObj };
  }

  for (const [key, cam] of [['A', slotACam], ['B', slotBCam]]) {
    const startBtn = document.getElementById(`slot${key}ToggleBtn`);
    const camSel = document.getElementById(`slot${key}CamSel`);
    if (cam) {
      // Auto-start simulated feeds cleanly; let webcam wait for 1 click or start automatically
      if (cam.source_type === 'simulated') {
        startSlot(key, cam);
        if (startBtn) startBtn.textContent = 'Stop';
      }
    }
    startBtn?.addEventListener('click', () => {
      const active = slotControllers[key];
      if (active) {
        stopSlot(key);
        startBtn.textContent = 'Start Live';
      } else {
        const chosen = cameras.find((c) => c.id === camSel?.value) || cam;
        if (chosen) {
          startSlot(key, chosen);
          startBtn.textContent = 'Stop';
        }
      }
    });
    camSel?.addEventListener('change', () => {
      const chosen = cameras.find((c) => c.id === camSel.value);
      if (chosen) {
        startSlot(key, chosen);
        if (startBtn) startBtn.textContent = 'Stop';
      }
    });
  }

  return () => {
    stopSlot('A');
    stopSlot('B');
    if (occChart) occChart.destroy();
  };
}

function renderCameraCardHtml(slotKey, cam, allCameras, devices) {
  if (!cam) {
    return `
      <div class="cw-card" style="padding:18px;display:flex;flex-direction:column;justify-content:center;align-items:center;min-height:260px;">
        <div style="font-weight:700;margin-bottom:8px;">Camera Slot ${slotKey}</div>
        <a href="#cameras" class="cw-btn cw-btn-ghost">+ Add second camera</a>
      </div>
    `;
  }
  const camOpts = allCameras
    .map((c) => `<option value="${escapeHtml(c.id)}" ${c.id === cam.id ? 'selected' : ''}>${escapeHtml(c.name)} (${c.role.toUpperCase()})</option>`)
    .join('');
  const devOpts = devices.length
    ? devices.map((d, idx) => `<option value="${escapeHtml(d.deviceId)}">${escapeHtml(d.label || 'Camera ' + (idx + 1))}</option>`).join('')
    : '<option value="">Default Webcam</option>';

  return `
    <div class="cw-card" style="padding:14px;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;flex-wrap:wrap;">
        <select id="slot${slotKey}CamSel" class="cw-input" style="width:auto;padding:5px 10px;font-weight:700;font-size:0.86rem;border-radius:10px;">
          ${camOpts}
        </select>
        <div style="display:flex;align-items:center;gap:6px;">
          ${cam.source_type === 'webcam' ? `<select id="slot${slotKey}DeviceSel" class="cw-input" style="width:130px;padding:4px 8px;font-size:0.75rem;border-radius:10px;">${devOpts}</select>` : ''}
          <button id="slot${slotKey}ToggleBtn" class="cw-btn cw-btn-ghost" style="padding:5px 12px;font-size:0.76rem;">Start Live</button>
        </div>
      </div>

      <div class="cam-stage">
        <video id="slot${slotKey}Video" playsinline muted style="display:none;"></video>
        <img id="slot${slotKey}SimImg" class="sim-frame" alt="Simulated feed" style="display:none;"/>
        <canvas id="slot${slotKey}Canvas" class="overlay-canvas"></canvas>

        <div class="hud-top-row">
          <span id="slot${slotKey}LiveBadge" class="cw-badge badge-live" style="opacity:0.5;">
            <span class="live-dot"></span> LIVE
          </span>
          <div id="slot${slotKey}MetricsRow" style="display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end;">
            ${cam.role === 'gate'
              ? '<span class="cw-badge badge-neutral">IN 0</span><span class="cw-badge badge-neutral">OUT 0</span><span class="cw-badge badge-warn">INSIDE 0</span>'
              : `<span class="cw-badge badge-neutral">0 / ${cam.capacity} people</span><span class="cw-badge badge-ok">Risk: LOW</span><span class="cw-badge badge-ok">Flow: --</span>`}
          </div>
        </div>

        <div id="slot${slotKey}Error" style="display:none;position:absolute;inset:0;background:rgba(15,16,16,0.86);z-index:12;align-items:center;justify-content:center;padding:18px;text-align:center;color:#FCA5A5;font-size:0.85rem;"></div>
      </div>
    </div>
  `;
}

function updateSlotBadges(slotKey, tel, latencyMs = null) {
  const row = document.getElementById(`slot${slotKey}MetricsRow`);
  if (!row) return;
  const latTxt = latencyMs !== null && latencyMs !== undefined ? ` · ${latencyMs}ms` : '';
  const perfBadge = `<span class="cw-badge badge-neutral">${tel.fps ?? '--'} fps${latTxt}</span>`;
  if (tel.role === 'gate' && tel.gate) {
    const netVal = tel.gate.net ?? (Number(tel.gate.in || 0) - Number(tel.gate.out || 0));
    const totalIn = tel.venue_inside !== undefined && tel.venue_inside !== null ? tel.venue_inside : tel.gate.inside;
    row.innerHTML = `
      <span class="cw-badge badge-neutral">IN ${tel.gate.in}</span>
      <span class="cw-badge badge-neutral">OUT ${tel.gate.out}</span>
      <span class="cw-badge badge-neutral">NET ${netVal >= 0 ? '+' + netVal : netVal}</span>
      <span class="cw-badge badge-warn">TOTAL ${totalIn}</span>
      ${perfBadge}
    `;
  } else {
    const riskCls = tel.risk_level === 'CRITICAL' ? 'badge-crit' : tel.risk_level === 'HIGH' || tel.risk_level === 'MEDIUM' ? 'badge-warn' : 'badge-ok';
    const flowLabel = tel.median_speed === null || tel.median_speed === undefined ? '--' : `${tel.median_speed} bh/s`;
    const flowCls = tel.median_speed !== null && tel.median_speed < 0.15 && tel.count >= 4 ? 'badge-crit' : 'badge-ok';
    row.innerHTML = `
      <span class="cw-badge badge-neutral">${tel.count} / ${tel.capacity} people</span>
      <span class="cw-badge ${riskCls}">Risk: ${tel.risk_level}</span>
      <span class="cw-badge ${flowCls}">Flow: ${flowLabel}</span>
      ${perfBadge}
    `;
  }
}

function updateKpiDom(summary) {
  const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
  set('kpiInsideNow', summary.inside_now ?? 0);
  set('kpiPeakToday', summary.peak_today ?? 0);
  set('kpiTotalEntries', summary.total_entries ?? 0);
  const aa = document.getElementById('kpiActiveAlerts');
  if (aa) {
    aa.textContent = summary.active_alerts ?? 0;
    aa.style.color = (summary.active_alerts || 0) > 0 ? '#FCA5A5' : '#fff';
  }
  const mb = document.getElementById('mismatchBanner');
  const mt = document.getElementById('mismatchText');
  if (mb && mt) {
    mb.style.display = summary.mismatch_flag ? 'flex' : 'none';
    mt.textContent = `Venue total (${summary.inside_now ?? 0}) differs from Hall count (${summary.hall_headcount ?? 0}) by ${summary.mismatch_diff ?? 0}.`;
  }
}

function renderAlertBubbles(alerts) {
  const box = document.getElementById('dashAlertBubbles');
  if (!box) return;
  if (!alerts || alerts.length === 0) {
    box.innerHTML = '<div style="color:var(--text-muted);font-size:0.84rem;text-align:center;margin-top:28px;">No alerts yet. Live monitoring active.</div>';
    return;
  }
  box.innerHTML = alerts.slice(0, 15).map((a) => {
    const cls = a.severity === 'critical' ? 'crit' : a.severity === 'warning' ? 'warn' : 'info';
    return `
      <div>
        <div style="font-size:0.7rem;color:var(--text-muted);margin-bottom:3px;display:flex;justify-content:space-between;">
          <span>${escapeHtml(a.source_name || a.alert_type)}</span>
          <span>${formatUtcTime(a.created_at)}</span>
        </div>
        <div class="chat-bubble ${cls}">
          <div>${escapeHtml(a.message)}</div>
          ${a.snapshot_url ? `<a href="#alerts" style="display:inline-block;margin-top:5px;font-size:0.75rem;text-decoration:underline;opacity:0.9;">View snapshot</a>` : ''}
        </div>
      </div>
    `;
  }).join('');
}

function buildOccupancyChart(canvas, series) {
  if (!canvas || !window.Chart) return null;
  const labels = series.map((s) => formatUtcTime(s.timestamp));
  const vals = series.map((s) => s.headcount);
  const ctx = canvas.getContext('2d');
  const grad = ctx.createLinearGradient(0, 0, 0, 200);
  grad.addColorStop(0, 'rgba(242, 107, 29, 0.72)');
  grad.addColorStop(1, 'rgba(242, 107, 29, 0.04)');

  return new window.Chart(ctx, {
    type: 'line',
    data: {
      labels: labels.length ? labels : ['Now'],
      datasets: [{
        label: 'Headcount',
        data: vals.length ? vals : [0],
        borderColor: '#F26B1D',
        backgroundColor: grad,
        fill: true,
        tension: 0.4,
        borderWidth: 2.5,
        pointRadius: 0,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        x: { ticks: { color: '#71717A', maxTicksLimit: 6 }, grid: { color: 'rgba(255,255,255,0.04)' } },
        y: { beginAtZero: true, ticks: { color: '#71717A' }, grid: { color: 'rgba(255,255,255,0.06)' } },
      },
    },
  });
}
