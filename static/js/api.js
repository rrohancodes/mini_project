/**
 * Authenticated HTTP client, media URL token-signer, offline banner controller,
 * and rate-limited / deduplicated UI notification manager (`api.js`).
 */
import { clearSession, getToken } from './auth.js';

const MUTE_STORAGE_KEY = 'cw_mute_notifications';
const MAX_VISIBLE_TOASTS = 3;
const SOUND_COOLDOWN_MS = 10000;

let _redirecting401 = false;
let _lastBeepAtMs = 0;
let _sharedAudioCtx = null;

export function isNotificationsMuted() {
  return localStorage.getItem(MUTE_STORAGE_KEY) === '1';
}

export function setNotificationsMuted(muted) {
  localStorage.setItem(MUTE_STORAGE_KEY, muted ? '1' : '0');
  window.dispatchEvent(new CustomEvent('cw:mute-changed', { detail: { muted: Boolean(muted) } }));
}

export function setServerOfflineBanner(isOffline, message = '') {
  const el = document.getElementById('globalOfflineBanner');
  if (!el) return;
  if (isOffline) {
    const txt = document.getElementById('globalOfflineText');
    if (txt && message) txt.textContent = message;
    el.style.display = 'flex';
  } else {
    el.style.display = 'none';
  }
}

export async function apiFetch(path, options = {}) {
  const token = getToken();
  const headers = { ...(options.headers || {}) };
  if (token) headers['Authorization'] = `Bearer ${token}`;

  const isFormData = options.body instanceof FormData;
  if (!isFormData && options.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }

  let res;
  try {
    res = await fetch(path, { ...options, headers });
  } catch (err) {
    setServerOfflineBanner(true, 'Server unreachable. Check Colab runtime or Cloudflare tunnel.');
    const netErr = new Error('Server unreachable');
    netErr.isNetwork = true;
    throw netErr;
  }

  // Successful HTTP round-trip clears any prior network-unreachable banner
  setServerOfflineBanner(false);

  if (res.status === 401) {
    clearSession();
    if (!_redirecting401) {
      _redirecting401 = true;
      window.location.href = '/login?next=' + encodeURIComponent('/app' + (window.location.hash || '#dashboard'));
    }
    throw new Error('Session expired');
  }

  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('application/json') ? await res.json().catch(() => ({})) : await res.text();
  if (!res.ok) {
    const detail = (data && data.detail) || (typeof data === 'string' ? data.slice(0, 180) : `HTTP ${res.status}`);
    if (res.status >= 500) {
      console.error(`[CrowdWatch API 5xx] ${options.method || 'GET'} ${path} -> ${res.status}:`, detail);
      showToast('Server error', `Request failed (${res.status}).`, 'error', { dedupeKey: `http5xx_${res.status}` });
    }
    const apiErr = new Error(detail);
    apiErr.status = res.status;
    throw apiErr;
  }
  return data;
}

/**
 * Append JWT `?token=` to protected media endpoints (`<img>` thumbnails, `<video>` streams, CSV downloads)
 * since HTML media tags cannot send `Authorization: Bearer` headers natively.
 */
export function withToken(url) {
  if (!url) return '';
  const tok = getToken();
  if (!tok) return url;
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}token=${encodeURIComponent(tok)}`;
}

/**
 * Play critical-only chime, muted automatically when DND is active or within 10s cooldown.
 * Gracefully ignores browser autoplay blocks without logging console warnings/errors.
 */
export function playCriticalBeep() {
  if (isNotificationsMuted()) return;
  const now = Date.now();
  if (now - _lastBeepAtMs < SOUND_COOLDOWN_MS) return;

  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    if (!_sharedAudioCtx) {
      _sharedAudioCtx = new AudioCtx();
    }
    if (_sharedAudioCtx.state === 'suspended') {
      _sharedAudioCtx.resume().catch(() => {});
    }
    if (_sharedAudioCtx.state !== 'running') return;

    _lastBeepAtMs = now;
    const t0 = _sharedAudioCtx.currentTime;
    const osc = _sharedAudioCtx.createOscillator();
    const gain = _sharedAudioCtx.createGain();
    osc.type = 'triangle';
    osc.frequency.setValueAtTime(880, t0);
    osc.frequency.setValueAtTime(660, t0 + 0.14);
    gain.gain.setValueAtTime(0.08, t0);
    gain.gain.exponentialRampToValueAtTime(0.001, t0 + 0.34);
    osc.connect(gain);
    gain.connect(_sharedAudioCtx.destination);
    osc.start(t0);
    osc.stop(t0 + 0.35);
  } catch {
    // Autoplay restricted prior to user interaction — ignore cleanly
  }
}

/**
 * Display toast following notification design rules:
 *   - Suppressed while muted unless `opts.bypassMute === true` (e.g. explicit Save feedback)
 *   - Max 3 visible toasts stacked at once
 *   - Identical active messages merge cleanly in-place with an `xN` counter badge
 *   - Non-critical toasts auto-dismiss after 4.5s; `critical` stays until explicitly dismissed
 *   - Chime plays ONLY for `critical` severity (capped at <= 1 per 10s)
 */
export function showToast(title, body = '', severity = 'info', opts = {}) {
  if (isNotificationsMuted() && !opts.bypassMute) return;
  const stack = document.getElementById('toastStack');
  if (!stack) return;

  const key = opts.dedupeKey || `${title}::${body}`;
  const existing = Array.from(stack.children).find((node) => node.dataset.dedupeKey === key);
  if (existing) {
    const count = (parseInt(existing.dataset.count || '1', 10) || 1) + 1;
    existing.dataset.count = String(count);
    const titleEl = existing.querySelector('.toast-title-txt');
    if (titleEl) titleEl.textContent = `${title} ×${count}`;
    if (severity !== 'critical') {
      clearTimeout(Number(existing.dataset.timerId || 0));
      const tid = setTimeout(() => _fadeRemoveToast(existing), 4500);
      existing.dataset.timerId = String(tid);
    }
    if (severity === 'critical') playCriticalBeep();
    return;
  }

  // Enforce hard cap of MAX_VISIBLE_TOASTS (drop oldest non-critical first)
  while (stack.children.length >= MAX_VISIBLE_TOASTS) {
    const victim = Array.from(stack.children).find((n) => n.dataset.severity !== 'critical') || stack.firstElementChild;
    if (!victim) break;
    victim.remove();
  }

  const el = document.createElement('div');
  el.className = 'cw-toast';
  el.dataset.dedupeKey = key;
  el.dataset.count = '1';
  el.dataset.severity = severity;
  if (severity === 'critical' || severity === 'error') el.style.borderLeftColor = 'var(--red)';
  else if (severity === 'warning') el.style.borderLeftColor = 'var(--amber)';

  el.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;">
      <div class="toast-title-txt" style="font-weight:700;font-size:0.84rem;color:#fff;margin-bottom:2px;">${escapeHtml(title)}</div>
      <button type="button" class="toast-close-btn" aria-label="Dismiss" style="background:none;border:none;color:var(--text-muted);cursor:pointer;font-size:0.95rem;line-height:1;padding:0;">&times;</button>
    </div>
    ${body ? `<div style="font-size:0.78rem;color:var(--text-secondary);">${escapeHtml(body)}</div>` : ''}
  `;
  el.querySelector('.toast-close-btn')?.addEventListener('click', () => _fadeRemoveToast(el));
  stack.appendChild(el);

  if (severity === 'critical') {
    playCriticalBeep();
  } else {
    const tid = setTimeout(() => _fadeRemoveToast(el), 4800);
    el.dataset.timerId = String(tid);
  }
}

function _fadeRemoveToast(el) {
  if (!el || !el.isConnected) return;
  clearTimeout(Number(el.dataset.timerId || 0));
  el.style.opacity = '0';
  el.style.transition = 'opacity 0.22s ease';
  setTimeout(() => el.remove(), 230);
}

export function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

export function formatUtcTime(isoOrSec) {
  if (isoOrSec === null || isoOrSec === undefined || isoOrSec === '') return '--';
  if (typeof isoOrSec === 'number') {
    const mins = Math.floor(isoOrSec / 60).toString().padStart(2, '0');
    const secs = Math.floor(isoOrSec % 60).toString().padStart(2, '0');
    return `${mins}:${secs}`;
  }
  const d = new Date(isoOrSec);
  if (Number.isNaN(d.getTime())) return String(isoOrSec);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}
