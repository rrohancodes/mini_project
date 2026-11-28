/**
 * CrowdWatch SPA Router, Global Alert WebSocket Listener & Shell Controller.
 */
import { apiFetch, showToast } from './api.js';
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
const bellUnreadDot = document.getElementById('bellUnreadDot');
const companyNameBadge = document.getElementById('companyNameBadge');
const userAvatarInitial = document.getElementById('userAvatarInitial');

let activeCleanup = null;
let sharedState = {
  runtimeInfo: { mock: false, device: 'Detecting...' },
  company: {},
  user: {},
  latestAlerts: [],
  latestSummary: null,
  onAlertsEvent: null, // active page listener
};

function updateHeaderUserUI() {
  const cname = sharedState.company?.name || 'Workspace';
  const uname = sharedState.user?.full_name || sharedState.user?.email || 'Operator';
  if (companyNameBadge) companyNameBadge.textContent = cname;
  if (userAvatarInitial) userAvatarInitial.textContent = uname.trim().charAt(0).toUpperCase() || 'C';
}

async function hydrateAppShell() {
  const cached = getSessionMeta();
  sharedState.company = cached.company || {};
  sharedState.user = cached.user || {};
  updateHeaderUserUI();

  try {
    const [info, me] = await Promise.all([
      fetch('/api/info').then((r) => r.json()),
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
  } catch (err) {
    if (serverStatusPill) {
      serverStatusPill.textContent = 'OFFLINE';
      serverStatusPill.className = 'cw-badge badge-crit';
    }
  }
}

const alertsClient = new AlertsWSClient({
  onStateChange: (st) => {
    if (serverStatusPill && st === 'offline') {
      serverStatusPill.textContent = 'RECONNECTING';
      serverStatusPill.className = 'cw-badge badge-warn';
    } else if (serverStatusPill && st === 'online') {
      serverStatusPill.textContent = sharedState.runtimeInfo?.mock ? 'MOCK ONLINE' : 'ONLINE';
      serverStatusPill.className = sharedState.runtimeInfo?.mock ? 'cw-badge badge-warn' : 'cw-badge badge-ok';
    }
  },
  onMessage: (msg) => {
    if (msg.type === 'init') {
      sharedState.latestAlerts = msg.alerts || [];
      sharedState.latestSummary = msg.summary || null;
    } else if (msg.type === 'alert' && msg.alert) {
      sharedState.latestAlerts = [msg.alert, ...sharedState.latestAlerts].slice(0, 50);
      if (msg.summary) sharedState.latestSummary = msg.summary;
      showToast(
        `${msg.alert.alert_type.replace('_', ' ').toUpperCase()} — ${msg.alert.source_name || 'Camera'}`,
        msg.alert.message,
        msg.alert.severity
      );
    } else if (msg.type === 'alert_updated' && msg.alert) {
      sharedState.latestAlerts = sharedState.latestAlerts.map((a) => (a.id === msg.alert.id ? msg.alert : a));
      if (msg.summary) sharedState.latestSummary = msg.summary;
    } else if (msg.type === 'kpi' && msg.summary) {
      sharedState.latestSummary = msg.summary;
    }

    const hasUnread = sharedState.latestAlerts.some((a) => a.status === 'new');
    if (bellUnreadDot) bellUnreadDot.style.display = hasUnread ? 'block' : 'none';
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

// Navigation bindings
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
