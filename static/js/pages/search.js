/**
 * Semantic Person Search Page (`#search`):
 *   Matches Design Image 3: "Find a person" prompt bar, source filters, 3-column
 *   result cards with thumbnail, orange match-score bar (0-100%, labeled match score),
 *   source, timestamp, "Jump to timestamp" button, embedded player with bounding-box
 *   canvas highlight, and privacy notice ("no face recognition").
 */
import { apiFetch, escapeHtml, formatUtcTime, showToast, withToken } from '../api.js';
import { bindVideoOverlaySync, computeContainRect } from '../overlay.js';

export async function mountSearch(container) {
  let sourceFilter = '';
  let lastQuery = sessionStorage.getItem('cw_pending_search') || '';
  if (lastQuery) sessionStorage.removeItem('cw_pending_search');

  container.innerHTML = `
    <div class="cw-fade-in" style="display:grid;grid-template-columns:1.35fr 1fr;gap:20px;align-items:start;">
      <!-- LEFT: QUERY BAR + FILTERS + RESULTS GRID -->
      <div style="display:flex;flex-direction:column;gap:16px;min-width:0;">
        <div class="cw-card" style="padding:18px 20px;">
          <form id="psForm" style="display:flex;align-items:center;gap:10px;background:var(--bg-inset);border:1px solid var(--border-strong);border-radius:999px;padding:6px 8px 6px 18px;">
            <span style="font-weight:700;font-size:0.86rem;color:var(--text-secondary);white-space:nowrap;">Find a person</span>
            <input id="psInput" type="text" value="${escapeHtml(lastQuery)}" style="flex:1;background:transparent;border:none;outline:none;color:#fff;font-size:0.94rem;" placeholder="e.g. woman in green jacket or man in dark hoodie with backpack"/>
            <button type="submit" class="cw-btn cw-btn-primary" style="width:38px;height:38px;padding:0;border-radius:50%;">&rarr;</button>
          </form>

          <div style="display:flex;gap:8px;margin-top:14px;flex-wrap:wrap;align-items:center;justify-content:space-between;">
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button class="cw-pill ps-filter active" data-filter="">All</button>
              <button class="cw-pill ps-filter" data-filter="hall">Hall</button>
              <button class="cw-pill ps-filter" data-filter="gate">Gate</button>
              <button class="cw-pill ps-filter" data-filter="uploaded">Uploaded</button>
            </div>
            <span style="font-size:0.75rem;color:var(--text-muted);">Match score (0–100%, cosine similarity)</span>
          </div>
        </div>

        <div id="psResultsGrid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:14px;">
          <div class="cw-card" style="grid-column:1/-1;padding:34px;text-align:center;color:var(--text-secondary);">
            Enter a clothing or appearance description above to search across indexed live cameras and uploaded footage.
          </div>
        </div>
      </div>

      <!-- RIGHT: PLAYER / SNAPSHOT HIGHLIGHT + PRIVACY NOTICE -->
      <div class="cw-card" style="padding:18px;display:flex;flex-direction:column;gap:14px;position:sticky;top:84px;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
          <strong style="font-size:1rem;">Source Playback &amp; Match Highlight</strong>
          <div style="display:flex;align-items:center;gap:10px;">
            <label style="display:flex;align-items:center;gap:5px;font-size:0.76rem;color:var(--text-secondary);cursor:pointer;">
              <input type="checkbox" id="psShowBoxes"/> Show boxes
            </label>
            <span id="psMatchMeta" style="font-size:0.76rem;color:var(--text-secondary);">Select any hit</span>
          </div>
        </div>

        <div class="cam-stage" style="background:#0F1010;">
          <video id="psVideo" controls playsinline style="display:none;width:100%;height:100%;"></video>
          <img id="psLiveImg" class="sim-frame" alt="Person snapshot" style="display:none;"/>
          <canvas id="psOverlayCanvas" class="overlay-canvas"></canvas>
          <div id="psPreviewPlaceholder" style="position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:var(--text-muted);font-size:0.86rem;padding:18px;text-align:center;">
            Click "Jump to timestamp" on a search result to seek to the exact frame and highlight the bounding box.
          </div>
        </div>

        <div id="psSelectionDetails" style="font-size:0.82rem;color:var(--text-secondary);background:var(--bg-inset);padding:10px 14px;border-radius:12px;">
          No result selected yet.
        </div>

        <div style="font-size:0.78rem;color:var(--text-muted);border-top:1px solid var(--border-subtle);padding-top:10px;">
          Search uses appearance descriptions only, no face recognition.
        </div>
      </div>
    </div>
  `;

  const videoEl = document.getElementById('psVideo');
  const liveImg = document.getElementById('psLiveImg');
  const overlayCanvas = document.getElementById('psOverlayCanvas');
  const placeholder = document.getElementById('psPreviewPlaceholder');
  const showBoxesEl = document.getElementById('psShowBoxes');
  let activeHit = null;

  function drawHighlightBox() {
    if (!overlayCanvas || !activeHit) return;
    const cw = overlayCanvas.clientWidth || 480;
    const ch = overlayCanvas.clientHeight || 270;
    const dpr = window.devicePixelRatio || 1;
    overlayCanvas.width = Math.round(cw * dpr);
    overlayCanvas.height = Math.round(ch * dpr);
    const ctx = overlayCanvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cw, ch);

    if (videoEl.style.display !== 'none' && showBoxesEl && !showBoxesEl.checked && !videoEl.paused) {
      return;
    }

    const sw = videoEl.style.display !== 'none' ? (videoEl.videoWidth || 640) : (liveImg.naturalWidth || 320);
    const sh = videoEl.style.display !== 'none' ? (videoEl.videoHeight || 360) : (liveImg.naturalHeight || 320);
    const rect = computeContainRect(cw, ch, sw, sh);

    const [nx1, ny1, nx2, ny2] = activeHit.bbox || [0.1, 0.1, 0.9, 0.9];
    const x = videoEl.style.display !== 'none' ? rect.x + nx1 * rect.w : rect.x + 6;
    const y = videoEl.style.display !== 'none' ? rect.y + ny1 * rect.h : rect.y + 6;
    const w = videoEl.style.display !== 'none' ? (nx2 - nx1) * rect.w : rect.w - 12;
    const h = videoEl.style.display !== 'none' ? (ny2 - ny1) * rect.h : rect.h - 12;

    ctx.save();
    ctx.shadowColor = 'rgba(242, 107, 29, 0.9)';
    ctx.shadowBlur = 14;
    ctx.strokeStyle = '#F26B1D';
    ctx.lineWidth = 3;
    ctx.strokeRect(x, y, w, h);
    ctx.fillStyle = '#F26B1D';
    ctx.font = '700 12px "Plus Jakarta Sans", sans-serif';
    ctx.fillText(`${activeHit.match_score}% match score • ID:${activeHit.track_id}`, x, Math.max(16, y - 6));
    ctx.restore();
  }

  bindVideoOverlaySync(videoEl, overlayCanvas, () => drawHighlightBox());
  liveImg.addEventListener('load', drawHighlightBox);
  if (showBoxesEl) showBoxesEl.addEventListener('change', drawHighlightBox);

  function previewHit(hit) {
    const metaEl = document.getElementById('psMatchMeta');
    const detEl = document.getElementById('psSelectionDetails');
    if (!metaEl || !detEl || !videoEl || !liveImg) return;
    activeHit = hit;
    if (placeholder) placeholder.style.display = 'none';
    metaEl.textContent = `${hit.match_score}% match • ${hit.source_name}`;
    detEl.innerHTML = `
      <div><strong>Source:</strong> ${escapeHtml(hit.source_name)} (${escapeHtml(hit.source_role || hit.source_type)})</div>
      <div><strong>Timestamp:</strong> ${Number(hit.timestamp_s || 0).toFixed(1)}s (starts at ${Number(hit.start_time ?? Math.max(0, (hit.timestamp_s || 0) - 1.5)).toFixed(1)}s) • Track ID: ${hit.track_id}</div>
    `;

    if (hit.video_url) {
      liveImg.style.display = 'none';
      videoEl.style.display = 'block';
      const targetSrc = withToken(hit.video_url);
      const rawSeek = hit.start_time !== undefined && hit.start_time !== null
        ? Number(hit.start_time)
        : Math.max(0, Number(hit.timestamp_s || 0) - 1.5);

      const seekAndPlay = () => {
        const dur = Number.isFinite(videoEl.duration) && videoEl.duration > 0 ? videoEl.duration : rawSeek + 1;
        const clamped = Math.min(Math.max(0, rawSeek), Math.max(0, dur - 0.1));
        videoEl.currentTime = clamped;
        videoEl.play().catch(() => { });
        drawHighlightBox();
      };

      let curPath = '';
      let nextPath = '';
      try {
        curPath = videoEl.src ? new URL(videoEl.src, window.location.origin).pathname : '';
        nextPath = new URL(targetSrc, window.location.origin).pathname;
      } catch {
        curPath = videoEl.src || '';
        nextPath = hit.video_url;
      }

      if (curPath !== nextPath) {
        videoEl.onloadedmetadata = () => {
          videoEl.onloadedmetadata = null;
          seekAndPlay();
        };
        videoEl.src = targetSrc;
        videoEl.load();
      } else if (videoEl.readyState < 1) {
        videoEl.onloadedmetadata = () => {
          videoEl.onloadedmetadata = null;
          seekAndPlay();
        };
      } else {
        seekAndPlay();
      }
    } else {
      videoEl.style.display = 'none';
      liveImg.style.display = 'block';
      liveImg.src = withToken(hit.thumbnail_url);
    }
  }

  async function runSearch(query) {
    const q = (query || '').trim();
    if (!q) return;
    const grid = document.getElementById('psResultsGrid');
    grid.innerHTML = '<div class="cw-card" style="grid-column:1/-1;padding:28px;text-align:center;color:var(--text-secondary);">Searching indexed embeddings...</div>';
    try {
      const resp = await apiFetch('/api/search', {
        method: 'POST',
        body: JSON.stringify({ query: q, source_filter: sourceFilter || null, top_k: 12 }),
      });
      if (!grid.isConnected) return;
      const hits = resp.results || [];
      if (hits.length === 0) {
        grid.innerHTML = '<div class="cw-card" style="grid-column:1/-1;padding:30px;text-align:center;color:var(--text-secondary);">No matching appearance crops indexed yet. Stream a camera or process a video first.</div>';
        return;
      }

      grid.innerHTML = hits.map((h, idx) => `
        <div class="cw-card" style="padding:12px;display:flex;flex-direction:column;gap:10px;">
          <div style="aspect-ratio:16/10;background:#101111;border-radius:12px;overflow:hidden;display:flex;align-items:center;justify-content:center;">
            <img src="${withToken(h.thumbnail_url)}" alt="Person crop" style="width:100%;height:100%;object-fit:cover;"/>
          </div>
          <div>
            <div style="height:8px;background:#323535;border-radius:999px;overflow:hidden;margin-bottom:5px;">
              <div style="height:100%;width:${h.match_score}%;background:var(--orange-primary);border-radius:999px;"></div>
            </div>
            <div style="display:flex;justify-content:space-between;font-size:0.76rem;">
              <strong style="color:#fff;">${h.match_score}% match score</strong>
              <span style="color:var(--text-muted);">${h.video_url ? `${Number(h.timestamp_s || 0).toFixed(1)}s video time` : formatUtcTime(h.wall_time)}</span>
            </div>
            <div style="font-size:0.78rem;color:var(--text-secondary);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(h.source_name)}</div>
          </div>
          <button class="cw-btn cw-btn-primary jump-hit-btn" data-idx="${idx}" style="width:100%;padding:8px 12px;font-size:0.78rem;">Jump to timestamp</button>
        </div>
      `).join('');

      grid.querySelectorAll('.jump-hit-btn').forEach((btn) => {
        btn.addEventListener('click', () => previewHit(hits[parseInt(btn.dataset.idx, 10)]));
      });
      previewHit(hits[0]);
    } catch (err) {
      showToast('Search error', err.message, 'error');
      grid.innerHTML = `<div class="cw-card" style="grid-column:1/-1;padding:24px;color:#FCA5A5;">${escapeHtml(err.message)}</div>`;
    }
  }

  document.getElementById('psForm').addEventListener('submit', (e) => {
    e.preventDefault();
    runSearch(document.getElementById('psInput').value);
  });

  document.querySelectorAll('.ps-filter').forEach((pill) => {
    pill.addEventListener('click', () => {
      document.querySelectorAll('.ps-filter').forEach((p) => p.classList.remove('active'));
      pill.classList.add('active');
      sourceFilter = pill.dataset.filter || '';
      const q = document.getElementById('psInput').value.trim();
      if (q) runSearch(q);
    });
  });

  if (lastQuery) {
    runSearch(lastQuery);
  }
}
