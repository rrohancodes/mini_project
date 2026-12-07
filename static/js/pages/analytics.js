/**
 * Venue Analytics & Reporting Page (`#analytics`):
 *   Matches Design Image 5 right panels: "Occupancy over time" orange area curve,
 *   "Entries vs exits per hour" bar chart, "Peak time" summary card, alert breakdown
 *   by type, and authenticated "Export CSV" download.
 */
import { apiFetch, escapeHtml, formatUtcTime, showToast, withToken } from '../api.js';

export async function mountAnalytics(container) {
  let occ = [];
  let traffic = [];
  let summary = {};
  let venueCap = 43;

  try {
    const [oRes, tRes, sRes, vRes] = await Promise.all([
      apiFetch('/api/analytics/occupancy'),
      apiFetch('/api/analytics/traffic'),
      apiFetch('/api/analytics/summary'),
      apiFetch('/api/venue/status'),
    ]);
    occ = oRes.series || [];
    traffic = tRes.hourly || [];
    summary = sRes || {};
    venueCap = Number(vRes?.capacity || 43);
  } catch (err) {
    container.innerHTML = `<div class="cw-card" style="padding:24px;color:#FCA5A5;">${escapeHtml(err.message)}</div>`;
    return;
  }

  const byType = summary.alerts_by_type || {};
  const breakdownHtml = Object.keys(byType).length
    ? Object.entries(byType).map(([k, v]) => `<div class="cw-badge badge-neutral" style="padding:8px 14px;">${escapeHtml(k.replace('_', ' '))}: <strong>${v}</strong></div>`).join('')
    : '<span style="color:var(--text-muted);font-size:0.84rem;">No alerts recorded yet.</span>';

  container.innerHTML = `
    <div class="cw-fade-in" style="display:flex;flex-direction:column;gap:20px;">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;">
        <div>
          <h2 style="margin:0;font-size:1.35rem;font-weight:800;">Crowd Analytics &amp; Audit Reports</h2>
          <p style="margin:4px 0 0;color:var(--text-secondary);font-size:0.85rem;">Company-scoped occupancy curves, hourly gate flow, peak windows, and CSV telemetry exports.</p>
        </div>
        <button id="anExportCsvBtn" class="cw-btn cw-btn-primary">Export CSV</button>
      </div>

      <div style="display:grid;grid-template-columns:1fr 1fr;gap:18px;">
        <div class="cw-card" style="padding:20px;">
          <strong style="display:block;margin-bottom:12px;font-size:0.98rem;">Occupancy over time</strong>
          <div style="height:240px;"><canvas id="anOccChart"></canvas></div>
        </div>
        <div class="cw-card" style="padding:20px;">
          <strong style="display:block;margin-bottom:12px;font-size:0.98rem;">Entries vs exits per hour</strong>
          <div style="height:240px;"><canvas id="anTrafficChart"></canvas></div>
        </div>
      </div>

      <div style="display:grid;grid-template-columns:1fr 2fr;gap:18px;">
        <div class="cw-card" style="padding:22px;">
          <div style="font-size:0.82rem;color:var(--text-secondary);">Inside Now &amp; Peak</div>
          <div style="font-size:1.45rem;font-weight:800;margin:6px 0;">${summary.inside_now ?? 0} / ${venueCap} inside</div>
          <div style="font-size:0.78rem;color:var(--text-secondary);margin-bottom:4px;">Hall base ${summary.starting_count ?? 0} + IN ${summary.gate_in ?? 0} &minus; OUT ${summary.gate_out ?? 0}</div>
          <div style="font-size:1.05rem;color:var(--orange-primary);font-weight:700;">${summary.peak_today ?? 0} peak ${summary.peak_time ? `(${escapeHtml(formatUtcTime(summary.peak_time))})` : ''}</div>
        </div>
        <div class="cw-card" style="padding:22px;">
          <div style="font-size:0.82rem;color:var(--text-secondary);margin-bottom:12px;">Alerts by type (Total: ${summary.total_alerts ?? 0})</div>
          <div style="display:flex;gap:10px;flex-wrap:wrap;">${breakdownHtml}</div>
        </div>
      </div>
    </div>
  `;

  let c1 = null;
  let c2 = null;
  if (window.Chart) {
    const ctx1 = document.getElementById('anOccChart').getContext('2d');
    const g1 = ctx1.createLinearGradient(0, 0, 0, 240);
    g1.addColorStop(0, 'rgba(242, 107, 29, 0.72)');
    g1.addColorStop(1, 'rgba(242, 107, 29, 0.04)');
    c1 = new window.Chart(ctx1, {
      type: 'line',
      data: {
        labels: occ.length ? occ.map((x) => formatUtcTime(x.timestamp)) : ['Now'],
        datasets: [
          {
            label: 'Occupancy',
            data: occ.length ? occ.map((x) => x.headcount) : [0],
            borderColor: '#F26B1D',
            backgroundColor: g1,
            fill: true,
            tension: 0.4,
            pointRadius: 0,
          },
          {
            label: `Capacity (${venueCap})`,
            data: (occ.length ? occ : [0]).map(() => venueCap),
            borderColor: '#EF4444',
            borderDash: [6, 4],
            borderWidth: 1.5,
            pointRadius: 0,
            fill: false,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { display: true, labels: { color: '#A1A1AA' } } },
        scales: {
          x: { ticks: { color: '#71717A', maxTicksLimit: 6 }, grid: { color: 'rgba(255,255,255,0.04)' } },
          y: { beginAtZero: true, ticks: { color: '#71717A' }, grid: { color: 'rgba(255,255,255,0.06)' } },
        },
      },
    });

    const ctx2 = document.getElementById('anTrafficChart').getContext('2d');
    c2 = new window.Chart(ctx2, {
      type: 'bar',
      data: {
        labels: traffic.length ? traffic.map((x) => x.hour.slice(11)) : ['Current'],
        datasets: [
          { label: 'Entries (IN)', data: traffic.length ? traffic.map((x) => x.entries) : [0], backgroundColor: '#F26B1D', borderRadius: 6 },
          { label: 'Exits (OUT)', data: traffic.length ? traffic.map((x) => x.exits) : [0], backgroundColor: '#64748B', borderRadius: 6 },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { labels: { color: '#A1A1AA' } } },
        scales: {
          x: { ticks: { color: '#71717A' }, grid: { display: false } },
          y: { beginAtZero: true, ticks: { color: '#71717A' }, grid: { color: 'rgba(255,255,255,0.06)' } },
        },
      },
    });
  }

  document.getElementById('anExportCsvBtn')?.addEventListener('click', () => {
    window.open(withToken('/api/analytics/summary.csv'), '_blank');
    showToast('Analytics CSV export initiated.', '', 'info', { bypassMute: true });
  });

  return () => {
    if (c1) c1.destroy();
    if (c2) c2.destroy();
  };
}
