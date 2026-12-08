/**
 * Camera Management & Interactive Counting-Line Editor (`#cameras`).
 * Matches Design Image 4: Camera roster on left, role toggle (`Gate`/`Hall`), source selector,
 * draggable normalized counting-line preview with IN direction flip, sliders, and Save & Start.
 */
import { apiFetch, escapeHtml, showToast, withToken } from '../api.js';
import { listVideoInputDevices } from '../camera.js';
import { computeContainRect, drawCountingLine } from '../overlay.js';

export async function mountCameras(container) {
  let cameras = [];
  let historyJobs = [];
  let devices = [];
  let groundTruth = {};
  let selectedId = null;

  async function refreshData() {
    const [camRes, histRes, devList, gtRes] = await Promise.all([
      apiFetch('/api/cameras'),
      apiFetch('/api/history').catch(() => []),
      listVideoInputDevices(),
      apiFetch('/api/demo/ground-truth').catch(() => ({})),
    ]);
    cameras = camRes.cameras || [];
    historyJobs = Array.isArray(histRes) ? histRes.filter((j) => j.status === 'done') : [];
    devices = devList || [];
    groundTruth = gtRes?.ground_truth || {};
    if (!selectedId && cameras.length) selectedId = cameras[0].id;
  }

  try {
    await refreshData();
  } catch (err) {
    container.innerHTML = `<div class="cw-card" style="padding:24px;color:#FCA5A5;">${escapeHtml(err.message)}</div>`;
    return;
  }

  let draft = makeDraft(cameras.find((c) => c.id === selectedId));

  function makeDraft(cam) {
    if (!cam) {
      return {
        id: null,
        name: 'New Camera',
        role: 'gate',
        source_type: 'simulated',
        source_ref: 'test.mp4',
        counting_line: { x1: 0.15, y1: 0.55, x2: 0.85, y2: 0.55, in_dx: 0, in_dy: 1 },
        capacity: 50,
        conf: 0.25,
        fall_sensitivity: 0.60,
      };
    }
    return {
      ...cam,
      counting_line: { ...(cam.counting_line || { x1: 0.15, y1: 0.55, x2: 0.85, y2: 0.55, in_dx: 0, in_dy: 1 }) },
    };
  }

  function render() {
    const simSources = [
      `<option value="test.mp4" ${draft.source_ref === 'test.mp4' ? 'selected' : ''}>test.mp4 (Bundled Sample)</option>`,
      ...historyJobs.map((j) => `<option value="${escapeHtml(j.id + '.mp4')}" ${draft.source_ref === j.id + '.mp4' ? 'selected' : ''}>Uploaded: ${escapeHtml(j.filename)} (${j.id})</option>`),
    ].join('');

    const devOptions = devices.length
      ? devices.map((d, i) => `<option value="${escapeHtml(d.deviceId)}" ${draft.source_ref === d.deviceId ? 'selected' : ''}>${escapeHtml(d.label || 'Browser Camera ' + (i + 1))}</option>`).join('')
      : '<option value="">Default Browser Camera</option>';

    container.innerHTML = `
      <div class="cw-fade-in" style="display:grid;grid-template-columns:1fr 1.15fr;gap:20px;align-items:start;">
        <!-- LEFT CAMERA LIST -->
        <div style="display:flex;flex-direction:column;gap:14px;">
          ${cameras.length === 0 ? `
            <div class="cw-card" style="padding:24px;color:var(--text-secondary);">No cameras configured yet. Use the form on the right to add your Gate or Hall camera.</div>
          ` : cameras.map((c) => `
            <div class="cw-card" style="padding:16px;border-color:${c.id === draft.id ? 'var(--orange-primary)' : 'var(--border-subtle)'};">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px;">
                <div style="display:flex;align-items:center;gap:8px;">
                  <strong style="font-size:1rem;">${escapeHtml(c.name)}</strong>
                  <span class="cw-badge badge-neutral" style="text-transform:uppercase;">${escapeHtml(c.role)}</span>
                  ${c.source_type === 'simulated' ? '<span class="cw-badge badge-warn">Simulated</span>' : ''}
                </div>
                <div style="display:flex;align-items:center;gap:8px;">
                  <span class="cw-badge ${c.status === 'online' ? 'badge-ok' : 'badge-neutral'}">${c.status === 'online' ? '● Online' : '● Offline'}</span>
                  <button class="cw-btn cw-btn-ghost edit-cam-btn" data-id="${c.id}" style="padding:6px 10px;font-size:0.78rem;">Edit</button>
                  <button class="cw-btn cw-btn-danger del-cam-btn" data-id="${c.id}" style="padding:6px 10px;font-size:0.78rem;">Del</button>
                </div>
              </div>
              <div style="font-size:0.8rem;color:var(--text-secondary);display:flex;gap:14px;flex-wrap:wrap;">
                <span>Source: ${escapeHtml(c.source_type)} (${escapeHtml(c.source_ref || 'default')})</span>
                <span>Cap: ${c.capacity}</span>
                <span>Conf: ${c.conf}</span>
              </div>
            </div>
          `).join('')}

          <button id="addNewCamBtn" class="cw-btn cw-btn-primary" style="width:100%;padding:13px;">+ Add camera</button>
        </div>

        <!-- RIGHT CAMERA EDITOR -->
        <div class="cw-card" style="padding:22px;display:flex;flex-direction:column;gap:16px;">
          <div>
            <label style="display:block;font-size:0.8rem;color:var(--text-secondary);margin-bottom:6px;">Camera Name</label>
            <input id="camNameInput" class="cw-input" value="${escapeHtml(draft.name)}"/>
          </div>

          <!-- Gate / Hall Toggle -->
          <div style="display:flex;background:var(--bg-inset);padding:4px;border-radius:999px;border:1px solid var(--border-subtle);">
            <button type="button" id="roleGateBtn" class="cw-pill ${draft.role === 'gate' ? 'active' : ''}" style="flex:1;justify-content:center;border:none;padding:9px;">Gate (Counting Line)</button>
            <button type="button" id="roleHallBtn" class="cw-pill ${draft.role === 'hall' ? 'active' : ''}" style="flex:1;justify-content:center;border:none;padding:9px;">Hall (Density &amp; Surge)</button>
          </div>

          <!-- Source Mode Selector -->
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
            <div>
              <label style="display:block;font-size:0.78rem;color:var(--text-secondary);margin-bottom:5px;">Source Type</label>
              <select id="camSourceTypeSel" class="cw-input">
                <option value="webcam" ${draft.source_type === 'webcam' ? 'selected' : ''}>Browser camera (Webcam)</option>
                <option value="simulated" ${draft.source_type === 'simulated' ? 'selected' : ''}>Simulate from uploaded video</option>
              </select>
            </div>
            <div>
              <label style="display:block;font-size:0.78rem;color:var(--text-secondary);margin-bottom:5px;">Device / Video File</label>
              <select id="camSourceRefSel" class="cw-input">
                ${draft.source_type === 'simulated' ? simSources : devOptions}
              </select>
            </div>
          </div>

          <!-- Calibrate Gate Tool (Gate role) -->
          <div id="lineEditorWrap" style="display:${draft.role === 'gate' ? 'block' : 'none'};">
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;gap:8px;flex-wrap:wrap;">
              <strong style="font-size:0.84rem;">Calibrate Gate (drag P1 / P2 over video)</strong>
              <div style="display:flex;gap:8px;align-items:center;">
                <label style="font-size:0.76rem;color:var(--text-secondary);display:flex;align-items:center;gap:4px;cursor:pointer;">
                  <input id="calMirrorChk" type="checkbox" ${draft.counting_line?.mirrored ? 'checked' : ''}/> Mirrored webcam
                </label>
                <button type="button" id="flipDirBtn" class="cw-pill">Flip IN Arrow</button>
              </div>
            </div>
            <div style="position:relative;aspect-ratio:16/9;background:#111212;border-radius:14px;overflow:hidden;border:1px solid var(--border-subtle);">
              <video id="calGateVideo" muted loop playsinline autoplay style="position:absolute;inset:0;width:100%;height:100%;object-fit:contain;" src="${draft.id && draft.source_type === 'simulated' ? withToken(`/api/cameras/${draft.id}/video`) : withToken('/api/demo/video/gate')}"></video>
              <canvas id="lineEditorCanvas" width="480" height="270" style="position:absolute;inset:0;width:100%;height:100%;cursor:crosshair;display:block;z-index:2;"></canvas>
            </div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px;">
              <div>
                <div style="display:flex;justify-content:space-between;font-size:0.74rem;color:var(--text-secondary);"><span>Hysteresis band</span><strong id="calHystVal">${Number(draft.counting_line?.hysteresis ?? 0.025).toFixed(3)}</strong></div>
                <input id="calHystSlider" type="range" min="0.01" max="0.08" step="0.005" value="${draft.counting_line?.hysteresis ?? 0.025}" class="cw-slider"/>
              </div>
              <div>
                <div style="display:flex;justify-content:space-between;font-size:0.74rem;color:var(--text-secondary);"><span>Confirm frames (N)</span><strong id="calConfNVal">${draft.counting_line?.confirm_frames ?? 2}</strong></div>
                <input id="calConfNSlider" type="range" min="1" max="6" step="1" value="${draft.counting_line?.confirm_frames ?? 2}" class="cw-slider"/>
              </div>
            </div>

            <!-- Gate Debug & Manual Comparison Panel -->
            <div class="cw-card" style="padding:12px;margin-top:10px;background:var(--bg-inset);">
              <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
                <strong style="font-size:0.8rem;">Compare with manual count &amp; Event Log</strong>
                <button type="button" id="calRefreshLogBtn" class="cw-pill" style="padding:3px 10px;font-size:0.72rem;">Refresh Log</button>
              </div>
              <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;align-items:end;font-size:0.76rem;">
                <div><label style="color:var(--text-muted);">Real IN</label><input id="calRealIn" type="number" min="0" class="cw-input" style="padding:6px 8px;" value="${groundTruth.gate_in ?? ''}" placeholder="e.g. 8"/></div>
                <div><label style="color:var(--text-muted);">Real OUT</label><input id="calRealOut" type="number" min="0" class="cw-input" style="padding:6px 8px;" value="${groundTruth.gate_out ?? ''}" placeholder="e.g. 9"/></div>
                <div id="calErrSummary" style="font-size:0.75rem;color:var(--text-secondary);">Enter real IN/OUT to compare</div>
              </div>
              <div id="calEventLogBox" style="margin-top:8px;max-height:110px;overflow-y:auto;font-size:0.74rem;color:var(--text-secondary);">
                No crossings logged yet.
              </div>
            </div>
          </div>

          <div>
            <label style="display:block;font-size:0.78rem;color:var(--text-secondary);margin-bottom:5px;">Venue Capacity Threshold</label>
            <input id="camCapacityInput" type="number" min="1" max="50000" class="cw-input" value="${draft.capacity}"/>
          </div>

          <div>
            <div style="display:flex;justify-content:space-between;font-size:0.8rem;margin-bottom:6px;">
              <span style="color:var(--text-secondary);">Detection sensitivity (--conf)</span>
              <strong id="camConfVal">${Number(draft.conf || 0.25).toFixed(2)}</strong>
            </div>
            <input id="camConfSlider" type="range" min="0.10" max="0.80" step="0.05" value="${draft.conf}" class="cw-slider"/>
          </div>

          <div>
            <div style="display:flex;justify-content:space-between;font-size:0.8rem;margin-bottom:6px;">
              <span style="color:var(--text-secondary);">Fall detection sensitivity</span>
              <strong id="camFallVal">${Number(draft.fall_sensitivity || 0.60).toFixed(2)}</strong>
            </div>
            <input id="camFallSlider" type="range" min="0.0" max="1.0" step="0.05" value="${draft.fall_sensitivity}" class="cw-slider"/>
          </div>

          <button id="saveStartCamBtn" type="button" class="cw-btn cw-btn-primary" style="width:100%;padding:13px;">Save &amp; start</button>
        </div>
      </div>
    `;

    bindEditorEvents();
  }

  function bindEditorEvents() {
    document.querySelectorAll('.edit-cam-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        selectedId = btn.dataset.id;
        draft = makeDraft(cameras.find((c) => c.id === selectedId));
        render();
      });
    });

    document.querySelectorAll('.del-cam-btn').forEach((btn) => {
      btn.addEventListener('click', async () => {
        await apiFetch(`/api/cameras/${btn.dataset.id}`, { method: 'DELETE' });
        showToast('Camera removed', '', 'info', { bypassMute: true });
        selectedId = null;
        await refreshData();
        draft = makeDraft(cameras[0]);
        render();
      });
    });

    document.getElementById('addNewCamBtn')?.addEventListener('click', () => {
      selectedId = null;
      draft = makeDraft(null);
      render();
    });

    document.getElementById('roleGateBtn')?.addEventListener('click', () => { draft.role = 'gate'; render(); });
    document.getElementById('roleHallBtn')?.addEventListener('click', () => { draft.role = 'hall'; render(); });

    document.getElementById('camSourceTypeSel')?.addEventListener('change', (e) => {
      draft.source_type = e.target.value;
      draft.source_ref = draft.source_type === 'simulated' ? 'test.mp4' : (devices[0]?.deviceId || '');
      render();
    });

    document.getElementById('camNameInput')?.addEventListener('input', (e) => { draft.name = e.target.value; });
    document.getElementById('camSourceRefSel')?.addEventListener('change', (e) => { draft.source_ref = e.target.value; });
    document.getElementById('camCapacityInput')?.addEventListener('input', (e) => { draft.capacity = parseInt(e.target.value, 10) || 50; });

    document.getElementById('camConfSlider')?.addEventListener('input', (e) => {
      draft.conf = parseFloat(e.target.value);
      document.getElementById('camConfVal').textContent = draft.conf.toFixed(2);
    });
    document.getElementById('camFallSlider')?.addEventListener('input', (e) => {
      draft.fall_sensitivity = parseFloat(e.target.value);
      document.getElementById('camFallVal').textContent = draft.fall_sensitivity.toFixed(2);
    });

    document.getElementById('flipDirBtn')?.addEventListener('click', () => {
      draft.counting_line.in_dx = -(draft.counting_line.in_dx || 0);
      draft.counting_line.in_dy = -(draft.counting_line.in_dy ?? 1);
      paintLineEditor();
    });

    // Interactive endpoint dragging on transparent calibration canvas over gate video
    const c = document.getElementById('lineEditorCanvas');
    const calVid = document.getElementById('calGateVideo');
    if (c) {
      let draggingPt = null;
      const paintLineEditor = () => {
        const ctx = c.getContext('2d');
        ctx.clearRect(0, 0, c.width, c.height);
        const rect = computeContainRect(c.width, c.height, calVid?.videoWidth || 640, calVid?.videoHeight || 360);
        drawCountingLine(ctx, rect, draft.counting_line, true);
      };
      window._cwPaintLine = paintLineEditor;
      calVid?.addEventListener('loadedmetadata', paintLineEditor);
      paintLineEditor();

      const getNormPos = (evt) => {
        const r = c.getBoundingClientRect();
        return [
          Math.max(0.02, Math.min(0.98, (evt.clientX - r.left) / r.width)),
          Math.max(0.02, Math.min(0.98, (evt.clientY - r.top) / r.height)),
        ];
      };
      c.addEventListener('pointerdown', (evt) => {
        const [nx, ny] = getNormPos(evt);
        const d1 = Math.hypot(nx - draft.counting_line.x1, ny - draft.counting_line.y1);
        const d2 = Math.hypot(nx - draft.counting_line.x2, ny - draft.counting_line.y2);
        draggingPt = d1 <= d2 ? 'p1' : 'p2';
        c.setPointerCapture(evt.pointerId);
      });
      c.addEventListener('pointermove', (evt) => {
        if (!draggingPt) return;
        const [nx, ny] = getNormPos(evt);
        if (draggingPt === 'p1') {
          draft.counting_line.x1 = Number(nx.toFixed(3));
          draft.counting_line.y1 = Number(ny.toFixed(3));
        } else {
          draft.counting_line.x2 = Number(nx.toFixed(3));
          draft.counting_line.y2 = Number(ny.toFixed(3));
        }
        paintLineEditor();
      });
      c.addEventListener('pointerup', () => { draggingPt = null; });
    }

    document.getElementById('calMirrorChk')?.addEventListener('change', (e) => {
      draft.counting_line.mirrored = e.target.checked;
      paintLineEditor();
    });
    document.getElementById('calHystSlider')?.addEventListener('input', (e) => {
      draft.counting_line.hysteresis = parseFloat(e.target.value);
      document.getElementById('calHystVal').textContent = draft.counting_line.hysteresis.toFixed(3);
      paintLineEditor();
    });
    document.getElementById('calConfNSlider')?.addEventListener('input', (e) => {
      draft.counting_line.confirm_frames = parseInt(e.target.value, 10);
      document.getElementById('calConfNVal').textContent = draft.counting_line.confirm_frames;
    });

    async function refreshCalEvents() {
      if (!draft.id || draft.role !== 'gate') return;
      const box = document.getElementById('calEventLogBox');
      const errBox = document.getElementById('calErrSummary');
      if (!box) return;
      try {
        const [res, ven] = await Promise.all([
          apiFetch(`/api/cameras/${draft.id}/gate-events`),
          apiFetch('/api/venue/status').catch(() => null),
        ]);
        const cnt = res.counts || { in: 0, out: 0, inside: 0 };
        const baseHall = Number(ven?.starting_count || 0);
        const totalIn = Math.max(0, baseHall + Number(cnt.in || 0) - Number(cnt.out || 0));
        const rIn = parseInt(document.getElementById('calRealIn')?.value || '', 10);
        const rOut = parseInt(document.getElementById('calRealOut')?.value || '', 10);
        if (errBox) {
          if (!Number.isNaN(rIn) || !Number.isNaN(rOut)) {
            const eIn = Number.isNaN(rIn) ? '--' : (cnt.in - rIn);
            const eOut = Number.isNaN(rOut) ? '--' : (cnt.out - rOut);
            errBox.innerHTML = `Detected <strong>+${cnt.in}/-${cnt.out}</strong> (Total: <strong>${totalIn}</strong>) · Err IN: <strong>${eIn}</strong>, OUT: <strong>${eOut}</strong>`;
          } else {
            errBox.innerHTML = `IN: <strong>+${cnt.in}</strong> · OUT: <strong>-${cnt.out}</strong> · Hall Base: <strong>${baseHall}</strong> · Total: <strong>${totalIn}</strong>`;
          }
        }
        const evs = res.events || [];
        box.innerHTML = evs.length
          ? evs.slice(0, 20).map((ev) => `
            <div style="display:flex;align-items:center;gap:8px;padding:4px 0;border-bottom:1px solid var(--border-subtle);">
              ${ev.thumbnail_b64 ? `<img src="data:image/jpeg;base64,${ev.thumbnail_b64}" style="width:24px;height:32px;object-fit:cover;border-radius:4px;"/>` : ''}
              <span class="cw-badge ${ev.direction === 'IN' ? 'badge-ok' : 'badge-warn'}" style="padding:2px 6px;">${ev.direction}</span>
              <span>ID:${ev.track_id} @ ${ev.time_s}s</span>
              <span style="color:var(--text-muted);">(${ev.pos?.[0]}, ${ev.pos?.[1]})</span>
            </div>`).join('')
          : 'No crossings logged yet.';
      } catch { }
    }
    document.getElementById('calRefreshLogBtn')?.addEventListener('click', refreshCalEvents);
    document.getElementById('calRealIn')?.addEventListener('input', refreshCalEvents);
    document.getElementById('calRealOut')?.addEventListener('input', refreshCalEvents);
    if (draft.id && draft.role === 'gate') refreshCalEvents();

    document.getElementById('saveStartCamBtn')?.addEventListener('click', async () => {
      const payload = {
        name: draft.name.trim() || 'Camera',
        role: draft.role,
        source_type: draft.source_type,
        source_ref: draft.source_ref || '',
        counting_line: draft.counting_line,
        capacity: draft.capacity,
        conf: draft.conf,
        fall_sensitivity: draft.fall_sensitivity,
      };
      try {
        if (draft.id) {
          await apiFetch(`/api/cameras/${draft.id}`, { method: 'PATCH', body: JSON.stringify(payload) });
          showToast('Camera configuration updated!', '', 'info', { bypassMute: true });
        } else {
          await apiFetch('/api/cameras', { method: 'POST', body: JSON.stringify(payload) });
          showToast('New camera saved!', '', 'info', { bypassMute: true });
        }
        window.location.hash = '#dashboard';
      } catch (err) {
        showToast('Save failed', err.message, 'error');
      }
    });
  }

  function paintLineEditor() {
    if (typeof window._cwPaintLine === 'function') window._cwPaintLine();
  }

  render();
}
