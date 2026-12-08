/**
 * CrowdWatch SPA Router, Global Alert WebSocket Listener & Shell Controller.
 */
import { apiFetch, isNotificationsMuted, setNotificationsMuted, setServerOfflineBanner, showToast } from './api.js';
import { getSessionMeta, requireAuthOrRedirect, saveSession } from './auth.js';
import { AlertsWSClient } from './ws.js';

import { mountDashboard } from './pages/dashboard.js';
import { mountCameras } from './pages/cameras.js';
import { mountUpload } from './pages/upload.js';
import { mountSearch } from './pages/search.js';
import { mountAlerts } from './pages/alerts.js';
import { mountAnalytics } from './pages/analytics.js';
import { mountDemo } from './pages/demo.js';
import { mountSettings } from './pages/settings.js';

if (!requireAuthOrRedirect()) {
  throw new Error('Redirecting to login');
}

const ROUTES = {
  dashboard: mountDashboard,
  demo: mountDemo,
  cameras: mountCameras,
  upload: mountUpload,
  search: mountSearch,
  alerts: mountAlerts,
  analytics: mountAnalytics,
  settings: mountSettings,
};

const ROUTE_TITLES = {
  dashboard: 'Live Dashboard — CrowdWatch',
  demo: 'Guided Two-Stage Demo — CrowdWatch',
  cameras: 'Cameras & Gate Lines — CrowdWatch',
  upload: 'Uploaded Videos — CrowdWatch',
  search: 'Person Search — CrowdWatch',
  alerts: 'Alerts Feed — CrowdWatch',
  analytics: 'Analytics & CSV — CrowdWatch',
  settings: 'Settings — CrowdWatch',
};

const pageContainer = document.getElementById('pageContainer');
const serverStatusPill = document.getElementById('serverStatusPill');
const bellUnreadBadge = document.getElementById('bellUnreadBadge');
const companyNameBadge = document.getElementById('companyNameBadge');
const userAvatarInitial = document.getElementById('userAvatarInitial');
const dndToggleBtn = document.getElementById('dndToggleBtn');
const dndLabel = document.getElementById('dndLabel');

const shownAlertIds = new Set();
let activeCleanup = null;
let sharedState = {
  runtimeInfo: { mock: false, device: 'Detecting...' },
  company: {},
  user: {},
  latestAlerts: [],
  latestSummary: null,
  onAlertsEvent: null,
};

function updateMuteUI() {
  const muted = isNotificationsMuted();
  if (dndToggleBtn) dndToggleBtn.classList.toggle('active', muted);
  if (dndLabel) dndLabel.textContent = muted ? 'Muted (DND)' : 'Alerts On';
}

function updateHeaderUserUI() {
  const cname = sharedState.company?.name || 'Workspace';
  const uname = sharedState.user?.full_name || sharedState.user?.email || 'Operator';
  if (companyNameBadge) companyNameBadge.textContent = cname;
  if (userAvatarInitial) userAvatarInitial.textContent = uname.trim().charAt(0).toUpperCase() || 'C';
}

function updateUnreadBadge() {
  if (!bellUnreadBadge) return;
  const unread = sharedState.latestAlerts.filter((a) => a.status === 'new').length;
  if (unread > 0) {
    bellUnreadBadge.textContent = unread > 99 ? '99+' : String(unread);
    bellUnreadBadge.style.display = 'inline-block';
  } else {
    bellUnreadBadge.style.display = 'none';
  }
}

async function hydrateAppShell() {
  const cached = getSessionMeta();
  sharedState.company = cached.company || {};
  sharedState.user = cached.user || {};
  updateHeaderUserUI();
  updateMuteUI();

  try {
    const [info, me] = await Promise.all([
      apiFetch('/api/info'),
      apiFetch('/api/auth/me'),
    ]);
    sharedState.runtimeInfo = info;
    sharedState.user = me.user || sharedState.user;
    sharedState.company = me.company || sharedState.company;
    saveSession({ user: sharedState.user, company: sharedState.company });
    updateHeaderUserUI();

    if (serverStatusPill) {
      serverStatusPill.textContent = info.mock ? 'MOCK ONLINE' : 'LIVE GPU ONLINE';
      serverStatusPill.className = info.mock ? 'cw-badge badge-warn' : 'cw-badge badge-ok';
    }
    const demoNavBtn = document.querySelector('.nav-rail-btn[data-page="demo"]');
    if (demoNavBtn && info.demo_mode === false) {
      demoNavBtn.style.display = 'none';
    }
  } catch {
    if (serverStatusPill) {
      serverStatusPill.textContent = 'OFFLINE';
      serverStatusPill.className = 'cw-badge badge-crit';
    }
  }
}

const alertsClient = new AlertsWSClient({
  onStateChange: (st) => {
    if (!serverStatusPill) return;
    if (st === 'reconnecting') {
      serverStatusPill.textContent = 'Reconnecting...';
      serverStatusPill.className = 'cw-badge badge-warn';
    } else if (st === 'online') {
      setServerOfflineBanner(false);
      serverStatusPill.textContent = sharedState.runtimeInfo?.mock ? 'MOCK ONLINE' : 'ONLINE';
      serverStatusPill.className = sharedState.runtimeInfo?.mock ? 'cw-badge badge-warn' : 'cw-badge badge-ok';
    }
  },
  onConnectionTransition: (kind) => {
    if (kind === 'lost') {
      setServerOfflineBanner(true, 'Live connection lost — reconnecting automatically.');
      showToast('Connection lost', 'Attempting automatic WebSocket reconnect...', 'info', { dedupeKey: 'ws_conn_state' });
    } else if (kind === 'restored') {
      setServerOfflineBanner(false);
      showToast('Connection restored', 'Live telemetry stream active again.', 'info', { dedupeKey: 'ws_conn_state' });
    }
  },
  onMessage: (msg) => {
    if (msg.type === 'init') {
      sharedState.latestAlerts = msg.alerts || [];
      for (const a of sharedState.latestAlerts) {
        if (a?.id) shownAlertIds.add(a.id);
      }
      sharedState.latestSummary = msg.summary || null;
    } else if (msg.type === 'alert' && msg.alert) {
      const al = msg.alert;
      const alreadyShown = Boolean(al.id && shownAlertIds.has(al.id));
      if (al.id) shownAlertIds.add(al.id);

      const existsIdx = sharedState.latestAlerts.findIndex((x) => x.id === al.id);
      if (existsIdx >= 0) {
        sharedState.latestAlerts[existsIdx] = al;
      } else {
        sharedState.latestAlerts = [al, ...sharedState.latestAlerts].slice(0, 50);
      }
      if (msg.summary) sharedState.latestSummary = msg.summary;

      // Notification design rules: popup toast + chime ONLY for NEW CRITICAL alerts!
      // Non-critical warnings/info flow silently to the Alerts feed and bell counter badge.
      if (!alreadyShown && !al.deduplicated && al.severity === 'critical') {
        showToast(
          `${al.alert_type.replace('_', ' ').toUpperCase()} — ${al.source_name || 'Camera'}`,
          al.message,
          'critical',
          { dedupeKey: `crit_${al.camera_id || al.job_id || ''}_${al.alert_type}` }
        );
      }
    } else if (msg.type === 'alert_updated' && msg.alert) {
      const al = msg.alert;
      const idx = sharedState.latestAlerts.findIndex((a) => a.id === al.id);
      if (idx >= 0) {
        sharedState.latestAlerts[idx] = al;
      } else {
        sharedState.latestAlerts = [al, ...sharedState.latestAlerts].slice(0, 50);
      }
      if (msg.summary) sharedState.latestSummary = msg.summary;
    } else if (msg.type === 'alerts_resolved' && msg.alert_type) {
      sharedState.latestAlerts = sharedState.latestAlerts.map((a) =>
        a.alert_type === msg.alert_type ? { ...a, status: 'resolved' } : a
      );
    } else if (msg.type === 'kpi' && msg.summary) {
      sharedState.latestSummary = msg.summary;
    }

    updateUnreadBadge();
    if (typeof sharedState.onAlertsEvent === 'function') {
      sharedState.onAlertsEvent(msg, sharedState);
    }
  },
});

async function renderRoute() {
  const rawHash = (window.location.hash || '#dashboard').replace(/^#/, '');
  const routeName = ROUTES[rawHash] ? rawHash : 'dashboard';
  document.title = ROUTE_TITLES[routeName] || 'CrowdWatch Workspace';

  document.querySelectorAll('.nav-rail-btn[data-page]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.page === routeName);
  });

  if (typeof activeCleanup === 'function') {
    try { activeCleanup(); } catch {}
    activeCleanup = null;
  }
  sharedState.onAlertsEvent = null;

  pageContainer.innerHTML = `<div class="cw-card" style="padding:36px;text-align:center;color:var(--text-secondary);">Loading ${routeName}...</div>`;
  try {
    const cleanup = await ROUTES[routeName](pageContainer, sharedState);
    if (typeof cleanup === 'function') activeCleanup = cleanup;
  } catch (err) {
    pageContainer.innerHTML = `
      <div class="cw-card" style="padding:28px;border-color:rgba(239,68,68,0.45);">
        <h3 style="margin:0 0 6px;color:#FCA5A5;">Unable to load ${routeName}</h3>
        <p style="margin:0;color:var(--text-secondary);font-size:0.88rem;">${err.message}</p>
      </div>
    `;
  }
}

dndToggleBtn?.addEventListener('click', () => {
  const nextMuted = !isNotificationsMuted();
  setNotificationsMuted(nextMuted);
  showToast(
    nextMuted ? 'Notifications muted (DND)' : 'Notifications enabled',
    '',
    'info',
    { bypassMute: true, dedupeKey: nextMuted ? 'dnd_muted' : 'dnd_enabled' }
  );
});
window.addEventListener('cw:mute-changed', updateMuteUI);

document.querySelectorAll('.nav-rail-btn[data-page]').forEach((btn) => {
  btn.addEventListener('click', () => {
    window.location.hash = '#' + btn.dataset.page;
  });
});

document.getElementById('topbarBellBtn')?.addEventListener('click', () => {
  window.location.hash = '#alerts';
});
document.getElementById('userCompanyPill')?.addEventListener('click', () => {
  window.location.hash = '#settings';
});

document.getElementById('globalSearchForm')?.addEventListener('submit', (e) => {
  e.preventDefault();
  const q = document.getElementById('globalSearchInput').value.trim();
  if (!q) return;
  sessionStorage.setItem('cw_pending_search', q);
  if (window.location.hash === '#search') {
    renderRoute();
  } else {
    window.location.hash = '#search';
  }
});

window.addEventListener('hashchange', renderRoute);

(async function boot() {
  await hydrateAppShell();
  alertsClient.connect();
  await renderRoute();
})();
