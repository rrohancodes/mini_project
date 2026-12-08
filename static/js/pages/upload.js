/**
 * Uploaded Videos Page (`#upload`):
 *   Restyled dark interface preserving the full batch video pipeline:
 *   upload / demonstration sample feed, progress polling, SHA-256 cache hits,
 *   authenticated HTTP Range playback with synchronized telemetry cards, CSV download,
 *   and SQLite archive table.
 */
import { apiFetch, escapeHtml, formatUtcTime, showToast, withToken } from '../api.js';
import { getToken } from '../auth.js';

export async function mountUpload(container) {
  let pollTimer = null;
  let animId = null;
  let timeline = [];
  let currentJobId = null;

  container.innerHTML = `
    <div class="cw-fade-in" style="display:flex;flex-direction:column;gap:20px;">
      <!-- Top Controls Card -->
      <div class="cw-card" style="padding:20px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:14px;">
        <div>
          <h2 style="margin:0;font-size:1.25rem;font-weight:800;">Uploaded Video Batch Analysis</h2>
          <p style="margin:4px 0 0;color:var(--text-secondary);font-size:0.85rem;">Upload CCTV clips (.mp4, .mov, .avi, .webm) for full YOLOv8 + Pose + CLIP indexing and H.264 playback.</p>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;">
          <select id="upRoleSel" class="cw-input" style="width:auto;padding:8px 14px;">
            <option value="hall">Role: Hall Density</option>
            <option value="gate">Role: Gate Line</option>
          </select>
          <input id="upCapInput" type="number" class="cw-input" style="width:110px;padding:8px 12px;" value="43" title="Capacity threshold"/>
          <label class="cw-btn cw-btn-primary" style="cursor:pointer;">
            Upload Video
            <input id="upFileInput" type="file" accept=".mp4,.mov,.avi,.webm" style="display:none;"/>
          </label>
          <button id="upSampleBtn" class="cw-btn cw-btn-ghost">Load Sample (test.mp4)</button>
        </div>
      </div>

      <!-- Monitor + Sync Telemetry -->
      <div style="display:grid;grid-template-columns:1.6fr 1fr;gap:18px;align-items:start;">
        <div class="cw-card" style="padding:16px;">
          <div id="upMonitorStage" class="cam-stage" style="display:flex;align-items:center;justify-content:center;">
            <div id="upIdleBox" style="text-align:center;color:var(--text-secondary);padding:24px;">
              <div style="font-weight:700;font-size:1rem;color:#fff;margin-bottom:6px;">No Video Loaded</div>
              <div style="font-size:0.84rem;">Select an MP4 file or load <code>test.mp4</code> above, or click Load on any archive row below.</div>
            </div>
            <div id="upProcBox" style="display:none;width:85%;max-width:440px;text-align:center;">
              <div style="display:flex;justify-content:space-between;font-size:0.82rem;margin-bottom:8px;">
                <span id="upProcMsg" style="font-weight:600;">Processing...</span>
                <strong id="upProcPct" style="color:var(--orange-primary);">0%</strong>
              </div>
              <div style="height:8px;background:#323535;border-radius:999px;overflow:hidden;">
                <div id="upProcBar" style="height:100%;width:0%;background:var(--orange-primary);transition:width 0.2s;"></div>
              </div>
              <div id="upProcMeta" style="font-size:0.76rem;color:var(--text-muted);margin-top:8px;">FRAME -- | ETA --</div>
            </div>
            <video id="upVideoPlayer" controls playsinline style="display:none;width:100%;height:100%;"></video>
          </div>
          <div id="upActionsRow" style="display:none;margin-top:12px;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between;">
            <div style="display:flex;gap:10px;">
              <a id="upDlVideo" class="cw-btn cw-btn-ghost" download>Download H.264</a>
              <a id="upDlCsv" class="cw-btn cw-btn-ghost" download>Export Alerts CSV</a>
            </div>
            <span id="upCacheBadge" class="cw-badge badge-warn" style="display:none;">Cached sample result (SHA-256)</span>
          </div>
        </div>

        <!-- Live Synchronized Telemetry -->
        <div style="display:flex;flex-direction:column;gap:14px;">
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">
            <div class="cw-card" style="padding:16px;">
              <div style="font-size:0.76rem;color:var(--text-secondary);">In Screen Now</div>
              <div id="upLiveCount" style="font-size:2rem;font-weight:800;color:var(--orange-primary);">0</div>
              <div style="font-size:0.74rem;color:var(--text-muted);">Peak: <strong id="upPeakCount">0</strong></div>
            </div>
            <div class="cw-card" style="padding:16px;">
              <div style="font-size:0.76rem;color:var(--text-secondary);">Live Risk</div>
              <div id="upLiveRisk" style="font-size:1.55rem;font-weight:800;margin-top:4px;color:#86EFAC;">LOW</div>
              <div style="font-size:0.74rem;color:var(--text-muted);">Peak Density: <strong id="upLiveDensity">0.0</strong></div>
            </div>
          </div>
          <div class="cw-card" style="padding:16px;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
              <strong style="font-size:0.9rem;">Detected Incident Markers</strong>
              <span id="upSpeedVal" class="cw-badge badge-neutral">-- bh/s</span>
            </div>
            <div id="upEventsBox" style="max-height:210px;overflow-y:auto;display:flex;flex-direction:column;gap:8px;font-size:0.8rem;color:var(--text-secondary);">
              No job loaded.
            </div>
          </div>
        </div>
      </div>

      <!-- SQLite History Archive -->
      <div class="cw-card" style="padding:20px;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
          <strong style="font-size:1rem;">Company Telemetry Archive (SQLite)</strong>
          <button id="upRefreshHistBtn" class="cw-btn cw-btn-ghost" style="padding:6px 14px;font-size:0.78rem;">Refresh</button>
        </div>
        <div style="overflow-x:auto;">
          <table style="width:100%;border-collapse:collapse;font-size:0.82rem;text-align:left;">
            <thead>
              <tr style="border-bottom:1px solid var(--border-subtle);color:var(--text-muted);">
                <th style="padding:8px;">Job ID</th>
                <th style="padding:8px;">File</th>
                <th style="padding:8px;">Max People</th>
                <th style="padding:8px;">Peak Density</th>
                <th style="padding:8px;">Risk</th>
                <th style="padding:8px;">Status</th>
                <th style="padding:8px;text-align:right;">Action</th>
              </tr>
            </thead>
            <tbody id="upHistoryTbody"></tbody>
          </table>
        </div>
      </div>
    </div>
  `;

  const videoEl = document.getElementById('upVideoPlayer');
  const idleBox = document.getElementById('upIdleBox');
  const procBox = document.getElementById('upProcBox');

  function syncTelemetry() {
    if (!timeline.length || !videoEl) return;
    const t = videoEl.currentTime || 0;
    let pt = timeline[0];
    for (const item of timeline) {
      if (item.t <= t) pt = item;
      else break;
    }
    const cnt = pt.c ?? 0;
    const pk = Number(pt.peak || 0);
    const cap = parseInt(document.getElementById('upCapInput')?.value || '43', 10) || 43;
    document.getElementById('upLiveCount').textContent = cnt;
    document.getElementById('upLiveDensity').textContent = pk.toFixed(2);
    document.getElementById('upSpeedVal').textContent = pt.spd !== null && pt.spd !== undefined ? `${pt.spd} bh/s` : '-- bh/s';

    let risk = 'LOW';
    if (cnt > cap || pk / 4.0 >= 0.9) risk = 'CRITICAL';
    else if (pk / 4.0 >= 0.66) risk = 'HIGH';
    else if (pk / 4.0 >= 0.4) risk = 'MEDIUM';
    const rEl = document.getElementById('upLiveRisk');
    rEl.textContent = risk;
    rEl.style.color = risk === 'CRITICAL' ? '#FCA5A5' : risk === 'HIGH' ? '#FDBA74' : risk === 'MEDIUM' ? '#FCD34D' : '#86EFAC';

    if (!videoEl.paused && !videoEl.ended) {
      animId = requestAnimationFrame(syncTelemetry);
    }
  }
  videoEl.addEventListener('play', () => { if (animId) cancelAnimationFrame(animId); animId = requestAnimationFrame(syncTelemetry); });
  videoEl.addEventListener('timeupdate', syncTelemetry);
  videoEl.addEventListener('seeked', syncTelemetry);

  async function loadJobCompleted(jobId, cached) {
    currentJobId = jobId;
    idleBox.style.display = 'none';
    procBox.style.display = 'none';
    videoEl.style.display = 'block';
    videoEl.src = withToken(`/api/jobs/${jobId}/video?t=${Date.now()}`);

    document.getElementById('upActionsRow').style.display = 'flex';
    document.getElementById('upDlVideo').href = withToken(`/api/jobs/${jobId}/video`);
    document.getElementById('upDlCsv').href = withToken(`/api/jobs/${jobId}/alerts.csv`);
    document.getElementById('upCacheBadge').style.display = cached ? 'inline-flex' : 'none';

    const res = await apiFetch(`/api/jobs/${jobId}/results`);
    timeline = res.timeline || [];
    document.getElementById('upPeakCount').textContent = res.max_people ?? 0;
    document.getElementById('upLiveCount').textContent = timeline[0]?.c ?? res.max_people ?? 0;
    const evs = res.events || [];
    document.getElementById('upEventsBox').innerHTML = evs.length
      ? evs.map((e) => `<div style="padding:8px 10px;background:var(--bg-inset);border-radius:10px;"><strong>[${e.time_s}s] ${escapeHtml(e.alert)}</strong> (${e.state})</div>`).join('')
      : '<div>No anomalous events logged.</div>';
    refreshHistory();
  }

  function pollJob(jobId) {
    if (pollTimer) clearInterval(pollTimer);
    idleBox.style.display = 'none';
    videoEl.style.display = 'none';
    procBox.style.display = 'block';

    let failStreak = 0;
    pollTimer = setInterval(async () => {
      if (document.hidden) return;
      try {
        const st = await apiFetch(`/api/jobs/${jobId}`);
        failStreak = 0;
        document.getElementById('upProcMsg').textContent = st.message || st.status;
        document.getElementById('upProcPct').textContent = `${st.progress || 0}%`;
        document.getElementById('upProcBar').style.width = `${st.progress || 0}%`;
        document.getElementById('upProcMeta').textContent = `FRAME: ${st.frame || 0}/${st.total_frames || '?'} | FPS: ${st.fps || '--'}`;
        if (st.status === 'done') {
          clearInterval(pollTimer);
          pollTimer = null;
          showToast('Video analysis complete', '', 'info', { bypassMute: true, dedupeKey: `up_done_${jobId}` });
          loadJobCompleted(jobId, st.cached);
        } else if (st.status === 'error') {
          clearInterval(pollTimer);
          pollTimer = null;
          document.getElementById('upProcMsg').textContent = 'Processing failed';
          document.getElementById('upProcMeta').textContent = st.message || 'Unknown error';
        }
      } catch (err) {
        failStreak += 1;
        document.getElementById('upProcMeta').textContent = `Status check retrying (${failStreak}/3)...`;
        if (failStreak >= 3) {
          clearInterval(pollTimer);
          pollTimer = null;
          document.getElementById('upProcMeta').textContent = `Polling stopped: ${err.message}`;
        }
      }
    }, 1000);
  }

  async function refreshHistory() {
    const tbody = document.getElementById('upHistoryTbody');
    try {
      const jobs = await apiFetch('/api/history');
      tbody.innerHTML = jobs.length ? jobs.map((j) => `
        <tr style="border-bottom:1px solid var(--border-subtle);">
          <td style="padding:9px 8px;font-family:var(--font-mono);color:var(--orange-primary);">${escapeHtml(j.id)}</td>
          <td style="padding:9px 8px;">${escapeHtml(j.filename)}</td>
          <td style="padding:9px 8px;">${j.max_people ?? '--'}</td>
          <td style="padding:9px 8px;">${j.peak_density !== null ? Number(j.peak_density).toFixed(2) : '--'}</td>
          <td style="padding:9px 8px;">${escapeHtml(j.risk_level || '--')}</td>
          <td style="padding:9px 8px;">${escapeHtml(j.status)}</td>
          <td style="padding:9px 8px;text-align:right;">
            <button class="cw-btn cw-btn-ghost load-job-btn" data-id="${j.id}" style="padding:5px 12px;font-size:0.75rem;">Load</button>
          </td>
        </tr>
      `).join('') : '<tr><td colspan="7" style="padding:18px;text-align:center;color:var(--text-muted);">No company jobs recorded yet.</td></tr>';

      tbody.querySelectorAll('.load-job-btn').forEach((b) => {
        b.addEventListener('click', () => loadJobCompleted(b.dataset.id, true));
      });
    } catch {}
  }

  document.getElementById('upSampleBtn')?.addEventListener('click', async () => {
    try {
      const cap = parseInt(document.getElementById('upCapInput').value || '43', 10);
      const role = document.getElementById('upRoleSel').value;
      const resp = await apiFetch('/api/sample', { method: 'POST', body: JSON.stringify({ capacity: cap, role }) });
      if (resp.cached) loadJobCompleted(resp.job_id, true);
      else pollJob(resp.job_id);
    } catch (err) {
      showToast('Sample load failed', err.message, 'error');
    }
  });

  document.getElementById('upFileInput')?.addEventListener('change', (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const fd = new FormData();
    fd.append('video', file);
    fd.append('capacity', document.getElementById('upCapInput').value || '43');
    fd.append('role', document.getElementById('upRoleSel').value || 'hall');

    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/upload', true);
    xhr.setRequestHeader('Authorization', `Bearer ${getToken()}`);
    idleBox.style.display = 'none';
    videoEl.style.display = 'none';
    procBox.style.display = 'block';
    document.getElementById('upProcMeta').textContent = 'Uploading clip...';
    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable) {
        const pct = Math.round((ev.loaded / ev.total) * 100);
        document.getElementById('upProcMsg').textContent = `Uploading ${file.name}...`;
        document.getElementById('upProcPct').textContent = `${pct}%`;
        document.getElementById('upProcBar').style.width = `${pct}%`;
      }
    };
    xhr.onerror = () => {
      document.getElementById('upProcMsg').textContent = 'Upload failed';
      document.getElementById('upProcMeta').textContent = 'Network unreachable during upload.';
    };
    xhr.onload = () => {
      let d = {};
      try { d = JSON.parse(xhr.responseText || '{}'); } catch {}
      if (xhr.status >= 200 && xhr.status < 300) {
        if (d.cached) loadJobCompleted(d.job_id, true);
        else pollJob(d.job_id);
      } else {
        document.getElementById('upProcMsg').textContent = 'Upload error';
        document.getElementById('upProcMeta').textContent = d.detail || `HTTP ${xhr.status}`;
      }
    };
    xhr.send(fd);
  });

  document.getElementById('upRefreshHistBtn')?.addEventListener('click', refreshHistory);
  refreshHistory();

  return () => {
    if (pollTimer) clearInterval(pollTimer);
    if (animId) cancelAnimationFrame(animId);
  };
}
