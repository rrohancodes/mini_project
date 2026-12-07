/**
 * Unified Alerts Page (`#alerts`):
 *   Matches Design Image 5 left panel: type filter pills, status tabs (New / Acknowledged / Resolved),
 *   snapshot thumbnails (protected by tenant token), and Acknowledge / Resolve actions.
 */
import { apiFetch, escapeHtml, formatUtcTime, showToast, withToken } from '../api.js';

export async function mountAlerts(container, sharedState) {
  let typeFilter = 'all';
  let statusFilter = 'new';

  container.innerHTML = `
    <div class="cw-fade-in" style="display:flex;flex-direction:column;gap:18px;">
      <!-- Filters Header -->
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;">
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button class="cw-pill al-type active" data-type="all">All</button>
          <button class="cw-pill al-type" data-type="fall">Fall</button>
          <button class="cw-pill al-type" data-type="over_capacity">Over capacity</button>
          <button class="cw-pill al-type" data-type="high_density">High density</button>
          <button class="cw-pill al-type" data-type="crowd_stalled">Crowd stalled</button>
          <button class="cw-pill al-type" data-type="camera_offline">Camera offline</button>
        </div>
        <div style="display:flex;gap:6px;background:var(--bg-panel);padding:4px;border-radius:999px;border:1px solid var(--border-subtle);">
          <button class="cw-pill al-status active" data-st="new">New</button>
          <button class="cw-pill al-status" data-st="ack">Acknowledged</button>
          <button class="cw-pill al-status" data-st="resolved">Resolved</button>
          <button class="cw-pill al-status" data-st="all">All</button>
        </div>
      </div>

      <!-- Alert List -->
      <div id="alListBox" style="display:flex;flex-direction:column;gap:14px;">
        <div class="cw-card" style="padding:32px;text-align:center;color:var(--text-secondary);">Loading company alerts...</div>
      </div>
    </div>

    <!-- Snapshot Lightbox Modal -->
    <div id="alSnapModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,0.82);z-index:80;align-items:center;justify-content:center;padding:24px;">
      <div class="cw-card" style="max-width:760px;width:100%;padding:16px;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
          <strong id="alSnapTitle">Snapshot Evidence</strong>
          <button id="alSnapClose" class="cw-btn cw-btn-ghost" style="padding:5px 12px;">Close</button>
        </div>
        <img id="alSnapImg" alt="Alert Snapshot" style="width:100%;border-radius:12px;max-height:70vh;object-fit:contain;background:#0F1010;"/>
      </div>
    </div>
  `;

  async function loadAlerts() {
    const box = document.getElementById('alListBox');
    try {
      const qs = new URLSearchParams({ alert_type: typeFilter, status: statusFilter });
      const res = await apiFetch('/api/alerts?' + qs.toString());
      if (!box.isConnected) return;
      const rows = res.alerts || [];
      if (!rows.length) {
        box.innerHTML = `<div class="cw-card" style="padding:32px;text-align:center;color:var(--text-secondary);">No ${escapeHtml(statusFilter)} alerts found matching your filters.</div>`;
        return;
      }

      box.innerHTML = rows.map((a) => {
        const sevCls = a.severity === 'critical' ? 'badge-crit' : a.severity === 'warning' ? 'badge-warn' : 'badge-neutral';
        const occCount = Number(a.occurrence_count || 1);
        const occBadge = occCount > 1 ? `<span class="cw-badge badge-neutral">&times;${occCount}</span>` : '';
        return `
          <div class="cw-card" style="padding:14px 18px;display:grid;grid-template-columns:160px 1fr auto;gap:16px;align-items:center;">
            <div style="aspect-ratio:16/10;background:#111212;border-radius:12px;overflow:hidden;cursor:${a.snapshot_url ? 'pointer' : 'default'};" class="al-thumb" data-url="${escapeHtml(a.snapshot_url || '')}" data-title="${escapeHtml(a.message)}">
              ${a.snapshot_url
            ? `<img src="${withToken(a.snapshot_url)}" alt="Snapshot" style="width:100%;height:100%;object-fit:cover;"/>`
            : '<div style="width:100%;height:100%;display:flex;align-items:center;justify-content:center;font-size:0.75rem;color:var(--text-muted);">No snapshot</div>'}
            </div>

            <div style="min-width:0;">
              <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;flex-wrap:wrap;">
                <span class="cw-badge ${sevCls}" style="text-transform:uppercase;">${escapeHtml(a.alert_type.replace('_', ' '))}</span>
                ${occBadge}
                <strong style="font-size:1.02rem;color:#fff;">${escapeHtml(a.message)}</strong>
              </div>
              <div style="font-size:0.82rem;color:var(--text-secondary);">
                Source: ${escapeHtml(a.source_name || a.camera_id || a.job_id || 'System')} &bull; Last seen: ${formatUtcTime(a.last_seen_at || a.created_at)} &bull; Status: <strong>${escapeHtml(a.status)}</strong>
              </div>
            </div>

            <div style="display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end;">
              ${a.status === 'new' ? `<button class="cw-btn cw-btn-ghost al-act-btn" data-id="${a.id}" data-st="ack" style="background:#F4F4F5;color:#111;">Acknowledge</button>` : ''}
              ${a.status !== 'resolved' ? `<button class="cw-btn cw-btn-primary al-act-btn" data-id="${a.id}" data-st="resolved">Resolve</button>` : ''}
            </div>
          </div>
        `;
      }).join('');

      box.querySelectorAll('.al-act-btn').forEach((btn) => {
        btn.addEventListener('click', async () => {
          try {
            await apiFetch(`/api/alerts/${btn.dataset.id}`, {
              method: 'PATCH',
              body: JSON.stringify({ status: btn.dataset.st }),
            });
            showToast(`Alert marked ${btn.dataset.st}`, '', 'info', { bypassMute: true });
            loadAlerts();
          } catch (err) {
            showToast('Update failed', err.message, 'error');
          }
        });
      });

      box.querySelectorAll('.al-thumb').forEach((el) => {
        if (!el.dataset.url) return;
        el.addEventListener('click', () => {
          document.getElementById('alSnapTitle').textContent = el.dataset.title;
          document.getElementById('alSnapImg').src = withToken(el.dataset.url);
          document.getElementById('alSnapModal').style.display = 'flex';
        });
      });
    } catch (err) {
      box.innerHTML = `<div class="cw-card" style="padding:24px;color:#FCA5A5;">${escapeHtml(err.message)}</div>`;
    }
  }

  document.getElementById('alSnapClose')?.addEventListener('click', () => {
    document.getElementById('alSnapModal').style.display = 'none';
  });

  document.querySelectorAll('.al-type').forEach((b) => {
    b.addEventListener('click', () => {
      document.querySelectorAll('.al-type').forEach((x) => x.classList.remove('active'));
      b.classList.add('active');
      typeFilter = b.dataset.type || 'all';
      loadAlerts();
    });
  });

  document.querySelectorAll('.al-status').forEach((b) => {
    b.addEventListener('click', () => {
      document.querySelectorAll('.al-status').forEach((x) => x.classList.remove('active'));
      b.classList.add('active');
      statusFilter = b.dataset.st || 'new';
      loadAlerts();
    });
  });

  sharedState.onAlertsEvent = (msg) => {
    if (msg.type === 'alert' || msg.type === 'alert_updated' || msg.type === 'alerts_resolved') loadAlerts();
  };

  await loadAlerts();
}
