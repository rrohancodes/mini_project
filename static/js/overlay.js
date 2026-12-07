/**
 * Transparent `<canvas>` telemetry renderer (`overlay.js`).
 *
 * Draws real-time computer-vision overlays directly in the browser on top of
 * either local `<video>` webcam streams or simulated video frames, avoiding any
 * server-side re-encoding latency:
 *   1. Resizes canvas to match container CSS pixels (`devicePixelRatio`-safe)
 *   2. Computes exact `object-contain` letterbox geometry so `[0..1]` normalized
 *      coordinates align pixel-accurately with the underlying video frame
 *   3. Renders smooth 32x18 spatial crowd density heatmap (hall mode) via offscreen canvas
 *   4. Draws person bounding boxes, Track IDs, perspective-normalized speed (`bh/s`),
 *      fall status highlights, and MediaPipe pose skeleton lines
 *   5. Draws Gate virtual counting line `(x1, y1)->(x2, y2)` and directional IN arrow
 */

const HEAT_W = 32;
const HEAT_H = 18;
const _heatCanvas = document.createElement('canvas');
_heatCanvas.width = HEAT_W;
_heatCanvas.height = HEAT_H;
const _heatCtx = _heatCanvas.getContext('2d');

/**
 * Map video intrinsic aspect ratio onto canvas CSS pixel box matching `object-fit: contain`.
 */
export function computeContainRect(canvasW, canvasH, sourceW, sourceH) {
  if (!sourceW || !sourceH) return { x: 0, y: 0, w: canvasW, h: canvasH };
  const scale = Math.min(canvasW / sourceW, canvasH / sourceH);
  const w = sourceW * scale;
  const h = sourceH * scale;
  return {
    x: (canvasW - w) * 0.5,
    y: (canvasH - h) * 0.5,
    w,
    h,
  };
}

function heatColor(val) {
  // Maps normalized intensity [0..1.5] to smooth amber -> orange -> crimson heat gradient
  const v = Math.max(0, Math.min(val, 1.35));
  if (v < 0.08) return [0, 0, 0, 0];
  if (v < 0.45) {
    const t = (v - 0.08) / 0.37;
    return [245, 190, 55, Math.round(t * 115)];
  }
  if (v < 0.85) {
    const t = (v - 0.45) / 0.40;
    return [242, 107 + Math.round((1 - t) * 60), 29, Math.round(115 + t * 75)];
  }
  return [239, 48, 48, 195];
}

export function drawDensityHeatmap(ctx, rect, grid) {
  if (!grid || !grid.length || !grid[0]?.length) return;
  const rows = grid.length;
  const cols = grid[0].length;
  if (_heatCanvas.width !== cols || _heatCanvas.height !== rows) {
    _heatCanvas.width = cols;
    _heatCanvas.height = rows;
  }
  const imgData = _heatCtx.createImageData(cols, rows);
  for (let y = 0; y < rows; y++) {
    const row = grid[y];
    for (let x = 0; x < cols; x++) {
      const [r, g, b, a] = heatColor(row[x] || 0);
      const idx = (y * cols + x) * 4;
      imgData.data[idx] = r;
      imgData.data[idx + 1] = g;
      imgData.data[idx + 2] = b;
      imgData.data[idx + 3] = a;
    }
  }
  _heatCtx.putImageData(imgData, 0, 0);

  ctx.save();
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(_heatCanvas, rect.x, rect.y, rect.w, rect.h);
  ctx.restore();
}

export function drawCountingLine(ctx, rect, lineCfg, interactive = false) {
  if (!lineCfg) return;
  const x1 = rect.x + (lineCfg.x1 ?? 0.15) * rect.w;
  const y1 = rect.y + (lineCfg.y1 ?? 0.55) * rect.h;
  const x2 = rect.x + (lineCfg.x2 ?? 0.85) * rect.w;
  const y2 = rect.y + (lineCfg.y2 ?? 0.55) * rect.h;

  // Compute perpendicular IN normal vector
  const lx = x2 - x1;
  const ly = y2 - y1;
  const len = Math.hypot(lx, ly) || 1;
  let nx = -ly / len;
  let ny = lx / len;
  const dot = nx * (lineCfg.in_dx ?? 0) + ny * (lineCfg.in_dy ?? 1);
  if (dot < 0) {
    nx = -nx;
    ny = -ny;
  }

  ctx.save();
  // Hysteresis dead-zone band
  const hystPx = (lineCfg.hysteresis ?? 0.025) * rect.h;
  ctx.setLineDash([5, 5]);
  ctx.strokeStyle = 'rgba(56, 189, 248, 0.55)';
  ctx.lineWidth = 1.25;
  for (const sign of [-1, 1]) {
    ctx.beginPath();
    ctx.moveTo(x1 + nx * hystPx * sign, y1 + ny * hystPx * sign);
    ctx.lineTo(x2 + nx * hystPx * sign, y2 + ny * hystPx * sign);
    ctx.stroke();
  }
  ctx.setLineDash([]);

  ctx.shadowColor = 'rgba(242, 107, 29, 0.85)';
  ctx.shadowBlur = 10;
  ctx.strokeStyle = '#F26B1D';
  ctx.lineWidth = 3;
  ctx.beginPath();
  ctx.moveTo(x1, y1);
  ctx.lineTo(x2, y2);
  ctx.stroke();

  const mx = (x1 + x2) * 0.5;
  const my = (y1 + y2) * 0.5;
  const ax = mx + nx * 36;
  const ay = my + ny * 36;

  ctx.beginPath();
  ctx.moveTo(mx, my);
  ctx.lineTo(ax, ay);
  ctx.stroke();

  const ang = Math.atan2(ny, nx);
  ctx.beginPath();
  ctx.moveTo(ax, ay);
  ctx.lineTo(ax - 10 * Math.cos(ang - 0.45), ay - 10 * Math.sin(ang - 0.45));
  ctx.lineTo(ax - 10 * Math.cos(ang + 0.45), ay - 10 * Math.sin(ang + 0.45));
  ctx.closePath();
  ctx.fillStyle = '#F26B1D';
  ctx.fill();

  ctx.shadowBlur = 0;
  ctx.font = '700 11px "Plus Jakarta Sans", sans-serif';
  ctx.fillStyle = '#fff';
  ctx.fillText('IN', ax + 8, ay + 4);

  if (interactive) {
    for (const [px, py, lbl] of [[x1, y1, 'P1'], [x2, y2, 'P2']]) {
      ctx.beginPath();
      ctx.arc(px, py, 8, 0, Math.PI * 2);
      ctx.fillStyle = '#F26B1D';
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = '#fff';
      ctx.stroke();
      ctx.fillStyle = '#fff';
      ctx.fillText(lbl, px - 7, py - 12);
    }
  }
  ctx.restore();
}

export function drawTelemetryOverlay(canvas, telemetry, { sourceW = 640, sourceH = 360, countingLine = null } = {}) {
  if (!canvas) return;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const cw = canvas.clientWidth || 640;
  const ch = canvas.clientHeight || 360;
  if (canvas.width !== Math.round(cw * dpr) || canvas.height !== Math.round(ch * dpr)) {
    canvas.width = Math.round(cw * dpr);
    canvas.height = Math.round(ch * dpr);
  }
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cw, ch);

  const rect = computeContainRect(cw, ch, sourceW, sourceH);

  // 1. Hall spatial heatmap overlay
  if (telemetry?.density_grid?.length) {
    drawDensityHeatmap(ctx, rect, telemetry.density_grid);
  }

  // 2. Gate counting line + track trails overlay
  if (telemetry?.role === 'gate' && countingLine) {
    drawCountingLine(ctx, rect, countingLine, false);
    const trails = telemetry?.gate_trails || {};
    ctx.lineWidth = 1.75;
    for (const pts of Object.values(trails)) {
      if (!Array.isArray(pts) || pts.length < 2) continue;
      ctx.strokeStyle = 'rgba(250, 204, 21, 0.75)';
      ctx.beginPath();
      pts.forEach(([tx, ty], i) => {
        const px = rect.x + tx * rect.w;
        const py = rect.y + ty * rect.h;
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      ctx.stroke();
    }
  }

  // 3. Bounding boxes + IDs + speed (`bh/s`) + fall warnings
  const boxes = telemetry?.boxes || [];
  ctx.font = '600 11px "JetBrains Mono", monospace';
  for (const b of boxes) {
    const [nx1, ny1, nx2, ny2] = b.norm_bbox || [0, 0, 0, 0];
    const x = rect.x + nx1 * rect.w;
    const y = rect.y + ny1 * rect.h;
    const w = (nx2 - nx1) * rect.w;
    const h = (ny2 - ny1) * rect.h;

    const isFalling = Boolean(b.falling);
    const col = isFalling ? '#EF4444' : b.in_hotspot ? '#F59E0B' : '#38BDF8';

    ctx.strokeStyle = col;
    ctx.lineWidth = isFalling ? 3 : 1.75;
    ctx.strokeRect(x, y, w, h);

    const spdStr = b.speed_bh !== null && b.speed_bh !== undefined ? ` ${b.speed_bh}bh` : '';
    const tag = isFalling ? `FALL ID:${b.id ?? '?'}` : `ID:${b.id ?? '?'}${spdStr}`;
    const tw = ctx.measureText(tag).width + 8;
    const ty = Math.max(14, y);
    ctx.fillStyle = isFalling ? 'rgba(239, 68, 68, 0.92)' : 'rgba(20, 21, 21, 0.85)';
    ctx.fillRect(x, ty - 14, tw, 15);
    ctx.fillStyle = '#fff';
    ctx.fillText(tag, x + 4, ty - 3);
  }

  // 4. Pose keypoints (drawn as crisp glowing nodes + torso connection when available)
  const kps = telemetry?.pose_keypoints || [];
  for (const kp of kps) {
    const pts = kp.points || [];
    ctx.fillStyle = '#22C55E';
    for (const [nx, ny] of pts) {
      const px = rect.x + nx * rect.w;
      const py = rect.y + ny * rect.h;
      ctx.beginPath();
      ctx.arc(px, py, 3, 0, Math.PI * 2);
      ctx.fill();
    }
    // Draw torso links when 13-keypoint subset is populated (indices 1,2=shoulders, 7,8=hips)
    if (pts.length >= 9) {
      ctx.strokeStyle = 'rgba(34, 197, 94, 0.85)';
      ctx.lineWidth = 2;
      const linkPairs = [[1, 2], [7, 8], [1, 7], [2, 8], [1, 3], [3, 5], [2, 4], [4, 6], [7, 9], [9, 11], [8, 10], [10, 12]];
      for (const [i, j] of linkPairs) {
        if (pts[i] && pts[j]) {
          ctx.beginPath();
          ctx.moveTo(rect.x + pts[i][0] * rect.w, rect.y + pts[i][1] * rect.h);
          ctx.lineTo(rect.x + pts[j][0] * rect.w, rect.y + pts[j][1] * rect.h);
          ctx.stroke();
        }
      }
    }
  }
}

export function interpolateOverlayFrame(frames, mediaTime) {
  if (!Array.isArray(frames) || frames.length === 0) return null;
  const t = Number(mediaTime || 0);
  if (t <= frames[0].t || frames.length === 1) return frames[0];
  const last = frames[frames.length - 1];
  if (t >= last.t) return last;

  let lo = 0;
  let hi = frames.length - 1;
  while (lo < hi - 1) {
    const mid = (lo + hi) >> 1;
    if (frames[mid].t <= t) lo = mid;
    else hi = mid;
  }
  const f0 = frames[lo];
  const f1 = frames[lo + 1];
  const dt = (f1.t || 0) - (f0.t || 0);
  if (dt <= 1e-4) return f0;
  const alpha = Math.max(0, Math.min(1, (t - f0.t) / dt));

  const map1 = new Map();
  for (const b of (f1.boxes || [])) {
    if (b.id !== undefined && b.id !== null) map1.set(b.id, b);
  }
  const boxes = [];
  for (const b0 of (f0.boxes || [])) {
    const b1 = b0.id !== undefined && b0.id !== null ? map1.get(b0.id) : null;
    if (b1 && Array.isArray(b0.norm_bbox) && Array.isArray(b1.norm_bbox)) {
      const nb = [
        b0.norm_bbox[0] * (1 - alpha) + b1.norm_bbox[0] * alpha,
        b0.norm_bbox[1] * (1 - alpha) + b1.norm_bbox[1] * alpha,
        b0.norm_bbox[2] * (1 - alpha) + b1.norm_bbox[2] * alpha,
        b0.norm_bbox[3] * (1 - alpha) + b1.norm_bbox[3] * alpha,
      ];
      boxes.push({
        ...(alpha < 0.5 ? b0 : b1),
        norm_bbox: nb,
      });
    } else if (alpha < 0.85) {
      boxes.push(b0);
    }
  }
  return { ...f0, t, boxes };
}

export function bindVideoOverlaySync(videoEl, canvasEl, renderFn) {
  if (!videoEl || !canvasEl || typeof renderFn !== 'function') return () => {};
  let stopped = false;
  let rvfcId = null;
  let rafId = null;

  function syncCanvasSize() {
    if (stopped || !canvasEl.isConnected) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const cw = canvasEl.clientWidth || videoEl.clientWidth || 640;
    const ch = canvasEl.clientHeight || videoEl.clientHeight || 360;
    const tw = Math.round(cw * dpr);
    const th = Math.round(ch * dpr);
    if (canvasEl.width !== tw || canvasEl.height !== th) {
      canvasEl.width = tw;
      canvasEl.height = th;
    }
  }

  function renderAt(mediaTime) {
    if (stopped || !videoEl.isConnected) return;
    syncCanvasSize();
    renderFn(mediaTime !== undefined && mediaTime !== null ? mediaTime : (videoEl.currentTime || 0));
  }

  const hasRvfc = typeof videoEl.requestVideoFrameCallback === 'function';

  function scheduleNext() {
    if (stopped) return;
    if (hasRvfc) {
      rvfcId = videoEl.requestVideoFrameCallback((_now, metadata) => {
        if (stopped) return;
        renderAt(metadata && typeof metadata.mediaTime === 'number' ? metadata.mediaTime : videoEl.currentTime);
        if (!videoEl.paused && !videoEl.ended) scheduleNext();
      });
    } else if (!videoEl.paused && !videoEl.ended) {
      rafId = requestAnimationFrame(() => {
        if (stopped) return;
        renderAt(videoEl.currentTime || 0);
        scheduleNext();
      });
    }
  }

  const onPlay = () => {
    renderAt(videoEl.currentTime || 0);
    scheduleNext();
  };
  const onSeekOrLoad = () => renderAt(videoEl.currentTime || 0);
  const onResize = () => {
    syncCanvasSize();
    renderAt(videoEl.currentTime || 0);
  };

  videoEl.addEventListener('play', onPlay);
  videoEl.addEventListener('seeked', onSeekOrLoad);
  videoEl.addEventListener('loadedmetadata', onSeekOrLoad);
  videoEl.addEventListener('loadeddata', onSeekOrLoad);
  videoEl.addEventListener('pause', onSeekOrLoad);
  window.addEventListener('resize', onResize);
  document.addEventListener('fullscreenchange', onResize);

  let ro = null;
  if (typeof ResizeObserver !== 'undefined') {
    ro = new ResizeObserver(onResize);
    ro.observe(videoEl);
  }

  renderAt(videoEl.currentTime || 0);
  if (!videoEl.paused && !videoEl.ended) scheduleNext();

  return () => {
    stopped = true;
    if (rvfcId !== null && typeof videoEl.cancelVideoFrameCallback === 'function') {
      try { videoEl.cancelVideoFrameCallback(rvfcId); } catch {}
    }
    if (rafId !== null) cancelAnimationFrame(rafId);
    videoEl.removeEventListener('play', onPlay);
    videoEl.removeEventListener('seeked', onSeekOrLoad);
    videoEl.removeEventListener('loadedmetadata', onSeekOrLoad);
    videoEl.removeEventListener('loadeddata', onSeekOrLoad);
    videoEl.removeEventListener('pause', onSeekOrLoad);
    window.removeEventListener('resize', onResize);
    document.removeEventListener('fullscreenchange', onResize);
    if (ro) ro.disconnect();
  };
}
