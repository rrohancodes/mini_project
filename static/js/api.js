/**
 * Authenticated HTTP client, media URL token-signer, and UI notification utilities.
 */
import { clearSession, getToken } from './auth.js';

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
    throw new Error('Server unreachable. Check Colab tunnel or local process.');
  }

  if (res.status === 401) {
    clearSession();
    window.location.href = '/login?next=' + encodeURIComponent('/app' + (window.location.hash || '#dashboard'));
    throw new Error('Session expired');
  }

  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('application/json') ? await res.json() : await res.text();
  if (!res.ok) {
    const detail = (data && data.detail) || (typeof data === 'string' ? data : `HTTP ${res.status}`);
    throw new Error(detail);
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

export function playCriticalBeep() {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = 'triangle';
    osc.frequency.setValueAtTime(880, ctx.currentTime);
    osc.frequency.setValueAtTime(660, ctx.currentTime + 0.14);
    gain.gain.setValueAtTime(0.08, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.34);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.35);
  } catch {
    // Ignore autoplay blocks prior to user gesture
  }
}

export function showToast(title, body = '', severity = 'info') {
  const stack = document.getElementById('toastStack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = 'cw-toast';
  if (severity === 'critical') el.style.borderLeftColor = 'var(--red)';
  else if (severity === 'warning') el.style.borderLeftColor = 'var(--amber)';

  el.innerHTML = `
    <div style="font-weight:700;font-size:0.84rem;color:#fff;margin-bottom:2px;">${escapeHtml(title)}</div>
    ${body ? `<div style="font-size:0.78rem;color:var(--text-secondary);">${escapeHtml(body)}</div>` : ''}
  `;
  stack.appendChild(el);
  if (severity === 'critical') playCriticalBeep();
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity 0.25s ease';
    setTimeout(() => el.remove(), 260);
  }, 4500);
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
