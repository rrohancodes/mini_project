/**
 * Company Settings & Workspace Management Page (`#settings`).
 */
import { apiFetch, escapeHtml, isNotificationsMuted, setNotificationsMuted, showToast, withToken } from '../api.js';
import { clearSession, saveSession } from '../auth.js';

export async function mountSettings(container, sharedState) {
  const me = await apiFetch('/api/auth/me');
  const comp = me.company || sharedState.company || {};
  const user = me.user || sharedState.user || {};
  const info = sharedState.runtimeInfo || {};
  const mutedNow = isNotificationsMuted();

  container.innerHTML = `
    <div class="cw-fade-in" style="max-width:780px;display:flex;flex-direction:column;gap:20px;">
      <div>
        <h2 style="margin:0;font-size:1.35rem;font-weight:800;">Company Settings &amp; Threshold Defaults</h2>
        <p style="margin:4px 0 0;color:var(--text-secondary);font-size:0.86rem;">Manage organization parameters, model thresholds, and isolated tenant data exports.</p>
      </div>

      <form id="setForm" class="cw-card" style="padding:24px;display:flex;flex-direction:column;gap:16px;">
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:14px;">
          <div>
            <label style="display:block;font-size:0.8rem;color:var(--text-secondary);margin-bottom:6px;">Company / Venue Name</label>
            <input id="setCompName" class="cw-input" value="${escapeHtml(comp.name || '')}"/>
          </div>
          <div>
            <label style="display:block;font-size:0.8rem;color:var(--text-secondary);margin-bottom:6px;">Signed in Operator</label>
            <input class="cw-input" value="${escapeHtml(user.full_name || '')} (${escapeHtml(user.email || '')})" disabled style="opacity:0.65;"/>
          </div>
        </div>

        <div style="display:grid;grid-template-columns:1fr 1fr;gap:14px;">
          <div>
            <label style="display:block;font-size:0.8rem;color:var(--text-secondary);margin-bottom:6px;">Default Capacity Limit (--capacity)</label>
            <input id="setDefCap" type="number" min="1" max="50000" class="cw-input" value="${comp.default_capacity ?? 500}"/>
          </div>
          <div>
            <label style="display:block;font-size:0.8rem;color:var(--text-secondary);margin-bottom:6px;">Density Alert Ratio (--density-alert)</label>
            <input id="setDefDa" type="number" step="0.05" min="0.1" max="2.0" class="cw-input" value="${comp.default_density_alert ?? 0.66}"/>
          </div>
        </div>

        <div>
          <div style="display:flex;justify-content:space-between;font-size:0.8rem;margin-bottom:6px;">
            <span style="color:var(--text-secondary);">Default Detection Confidence (--conf)</span>
            <strong id="setConfVal">${Number(comp.default_conf ?? 0.25).toFixed(2)}</strong>
          </div>
          <input id="setConfSlider" type="range" min="0.10" max="0.80" step="0.05" value="${comp.default_conf ?? 0.25}" class="cw-slider"/>
        </div>

        <div>
          <div style="display:flex;justify-content:space-between;font-size:0.8rem;margin-bottom:6px;">
            <span style="color:var(--text-secondary);">Default Fall Sensitivity</span>
            <strong id="setFallVal">${Number(comp.default_fall_sensitivity ?? 0.60).toFixed(2)}</strong>
          </div>
          <input id="setFallSlider" type="range" min="0.0" max="1.0" step="0.05" value="${comp.default_fall_sensitivity ?? 0.60}" class="cw-slider"/>
        </div>

        <label style="display:flex;align-items:center;justify-content:space-between;background:var(--bg-inset);padding:12px 14px;border-radius:12px;border:1px solid var(--border-subtle);cursor:pointer;">
          <div>
            <strong style="font-size:0.86rem;">Do Not Disturb (Mute alert popups &amp; critical sound)</strong>
            <div style="font-size:0.75rem;color:var(--text-secondary);">Alerts still record cleanly in the Alerts Feed and header bell badge.</div>
          </div>
          <input id="setMuteToggle" type="checkbox" ${mutedNow ? 'checked' : ''} style="width:18px;height:18px;accent-color:var(--orange-primary);"/>
        </label>

        <div style="display:flex;justify-content:flex-end;">
          <button type="submit" class="cw-btn cw-btn-primary">Save Settings</button>
        </div>
      </form>

      <div class="cw-card" style="padding:22px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:14px;">
        <div>
          <strong style="display:block;">Runtime &amp; Storage Export</strong>
          <span style="font-size:0.8rem;color:var(--text-secondary);">Device: ${escapeHtml(info.device || '--')} &bull; Storage: <code>${escapeHtml(info.data_dir || './data')}</code></span>
        </div>
        <div style="display:flex;gap:10px;">
          <a href="${withToken('/api/export')}" download="crowdwatch_export.json" class="cw-btn cw-btn-ghost">Export Company JSON</a>
          <button id="signOutBtn" type="button" class="cw-btn cw-btn-danger">Sign out</button>
        </div>
      </div>
    </div>
  `;

  document.getElementById('setConfSlider')?.addEventListener('input', (e) => {
    document.getElementById('setConfVal').textContent = parseFloat(e.target.value).toFixed(2);
  });
  document.getElementById('setFallSlider')?.addEventListener('input', (e) => {
    document.getElementById('setFallVal').textContent = parseFloat(e.target.value).toFixed(2);
  });
  document.getElementById('setMuteToggle')?.addEventListener('change', (e) => {
    setNotificationsMuted(e.target.checked);
    showToast(
      e.target.checked ? 'Do Not Disturb enabled' : 'Notifications enabled',
      '',
      'info',
      { bypassMute: true, dedupeKey: e.target.checked ? 'dnd_muted' : 'dnd_enabled' }
    );
  });

  document.getElementById('setForm')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      const updated = await apiFetch('/api/auth/settings', {
        method: 'PATCH',
        body: JSON.stringify({
          name: document.getElementById('setCompName').value.trim(),
          default_capacity: parseInt(document.getElementById('setDefCap').value, 10),
          default_density_alert: parseFloat(document.getElementById('setDefDa').value),
          default_conf: parseFloat(document.getElementById('setConfSlider').value),
          default_fall_sensitivity: parseFloat(document.getElementById('setFallSlider').value),
        }),
      });
      sharedState.company = updated.company;
      saveSession({ user, company: updated.company });
      const badge = document.getElementById('companyNameBadge');
      if (badge) badge.textContent = updated.company?.name || 'Workspace';
      showToast('Company defaults saved.', '', 'info', { bypassMute: true });
    } catch (err) {
      showToast('Failed to save settings', err.message, 'error');
    }
  });

  document.getElementById('signOutBtn')?.addEventListener('click', () => {
    clearSession();
    window.location.href = '/login';
  });
}
