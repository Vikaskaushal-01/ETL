// Advanced data features in the UI:
//  * "Load diff" tab of Run details: what the incremental (CDC) load inserted, updated or skipped, with
//    field-level before / after values of updated rows and the dataset's high watermark;
//  * Settings > Audit Log: who did what, filterable, with a CSV export.

(function () {
    const esc = (v) => (window.escapeHtml ? window.escapeHtml(v == null ? '' : String(v)) : String(v == null ? '' : v)
        .replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])));
    const num = (v) => (window.fmtNumber ? window.fmtNumber(v) : String(v ?? '-'));
    const shown = (v) => (v == null || v === '' ? '<span class="text-secondary">empty</span>' : esc(v));

    // ------------------------------------------------------------ Load diff (CDC)

    window.cdcPaneHtml = function (cdc) {
        if (!cdc) {
            return `<div class="sheet-empty"><i class="fa-solid fa-code-compare"></i>
                <p>No change capture for this run: it loaded no rows, or ran before incremental loads were switched on.</p></div>`;
        }
        const s = cdc.summary || {};
        const total = (s.inserted || 0) + (s.updated || 0) + (s.unchanged || 0) + (s.unkeyed || 0);
        const seg = (n, cls, label) => n ? `<span class="cdc-seg ${cls}" style="flex:${n}" title="${num(n)} ${label}"></span>` : '';
        const modeNote = cdc.mode === 'incremental'
            ? (cdc.key ? `Incremental load on key <code>${esc(cdc.key)}</code>: unchanged rows were not written again.`
                : esc(cdc.reason || 'No key column, so every row was loaded.'))
            : `Full load (<code>CDC_MODE=${esc(cdc.mode)}</code>): every row was written; the diff is for information.`;
        const wm = cdc.watermark;
        const wmHtml = wm ? `
            <div class="stat-chip"><span>Watermark (${esc(wm.column)})</span><strong>${esc((wm.current || '-').slice(0, 19))}</strong></div>` : '';
        const changes = (cdc.changes || []).map(c => {
            const fields = Object.entries(c.fields || {});
            return `<tr>
                <td><code>${esc(c.key)}</code><div class="text-secondary cell-sub">row ${num(c.row)}</div></td>
                <td>${fields.map(([f, v]) => `<div class="cdc-field"><strong>${esc(f)}</strong>
                    <span class="cdc-before">${shown(v.before)}</span><i class="fa-solid fa-arrow-right-long"></i>
                    <span class="cdc-after">${shown(v.after)}</span></div>`).join('')}</td>
            </tr>`;
        }).join('');
        return `
            <p class="sheet-note">${modeNote}</p>
            <div class="cdc-bar" role="img" aria-label="${num(s.inserted)} inserted, ${num(s.updated)} updated, ${num(s.unchanged)} unchanged">
                ${seg(s.inserted, 'ins', 'inserted')}${seg(s.updated, 'upd', 'updated')}${seg(s.unchanged, 'same', 'unchanged')}${seg(s.unkeyed, 'nokey', 'without key')}
            </div>
            <div class="stat-chips">
                <div class="stat-chip"><span><i class="cdc-dot ins"></i>Inserted</span><strong>${num(s.inserted)}</strong></div>
                <div class="stat-chip"><span><i class="cdc-dot upd"></i>Updated</span><strong>${num(s.updated)}</strong></div>
                <div class="stat-chip"><span><i class="cdc-dot same"></i>Unchanged</span><strong>${num(s.unchanged)}</strong></div>
                <div class="stat-chip"><span>Not in this delivery</span><strong>${num(s.not_in_delivery)}</strong></div>
                ${s.late_rows ? `<div class="stat-chip"><span>Late-arriving</span><strong class="text-red">${num(s.late_rows)}</strong></div>` : ''}
                ${wmHtml}
            </div>
            ${s.not_in_delivery ? `<p class="text-secondary sheet-note">${num(s.not_in_delivery)} keys loaded by earlier runs are missing from this file: deleted upstream, or this is a partial delivery. They were kept.</p>` : ''}
            ${changes ? `
                <h4 class="cdc-heading"><i class="fa-solid fa-pen-to-square"></i> Updated rows${(cdc.changes || []).length < (s.updated || 0) ? ` (first ${num(cdc.changes.length)} of ${num(s.updated)})` : ''}</h4>
                <div class="table-scroll sheet-table"><table class="data-table compact wrap">
                    <thead><tr><th>Key</th><th>What changed</th></tr></thead><tbody>${changes}</tbody>
                </table></div>` : (total ? '<p class="text-secondary sheet-note">No row changed values since the last load.</p>' : '')}`;
    };

    // ------------------------------------------------------------ Audit log (Settings)

    const auditState = { offset: 0, limit: 50, action: '', status: '', days: '' };

    function auditQuery(extra = {}) {
        const p = new URLSearchParams();
        const q = { ...auditState, ...extra };
        ['limit', 'offset', 'action', 'status', 'days'].forEach(k => { if (q[k] !== '' && q[k] != null) p.set(k, q[k]); });
        return p.toString();
    }

    async function loadAudit() {
        const body = document.getElementById('audit-tbody');
        if (!body) return;
        body.innerHTML = '<tr><td colspan="6" class="text-secondary" style="text-align:center;padding:16px">Loading...</td></tr>';
        try {
            const data = await fetchJson(`/api/v1/audit?${auditQuery()}`);
            document.getElementById('audit-scope').textContent = `Showing ${data.scope} · ${num(data.total)} entries`;
            body.innerHTML = data.entries.map(e => `
                <tr>
                    <td class="nowrap">${esc(window.fmtDateTime ? window.fmtDateTime(e.at) : e.at)}</td>
                    <td>${e.actor ? esc(e.actor) : '<span class="text-secondary">anonymous</span>'}<div class="text-secondary cell-sub">${esc(e.auth_method || '')}</div></td>
                    <td><code>${esc(e.action)}</code>${e.resource ? `<div class="text-secondary cell-sub">${esc(e.resource)}</div>` : ''}</td>
                    <td><span class="audit-status ${e.status >= 400 ? 'bad' : 'ok'}">${esc(e.status)}</span></td>
                    <td class="text-secondary">${esc(e.ip || '')}</td>
                    <td class="text-secondary nowrap">${e.duration_ms != null ? `${num(e.duration_ms)} ms` : ''}</td>
                </tr>`).join('') || '<tr><td colspan="6" class="text-secondary" style="text-align:center;padding:16px">Nothing recorded yet.</td></tr>';
            const prev = document.getElementById('audit-prev'), next = document.getElementById('audit-next');
            if (prev) prev.disabled = auditState.offset <= 0;
            if (next) next.disabled = auditState.offset + data.entries.length >= data.total;
            const top = document.getElementById('audit-top');
            if (top) top.innerHTML = (data.top_actions || []).map(a =>
                `<button class="audit-chip" data-audit-action="${esc(a.action)}"><code>${esc(a.action)}</code> <span>${num(a.count)}</span></button>`).join('');
        } catch (err) {
            body.innerHTML = `<tr><td colspan="6" class="sheet-error">${esc(err.message)}</td></tr>`;
        }
    }
    window.loadAuditLog = loadAudit;

    document.addEventListener('DOMContentLoaded', () => {
        document.getElementById('tab-btn-audit')?.addEventListener('click', () => { auditState.offset = 0; loadAudit(); });
        const filter = document.getElementById('audit-filter');
        let timer = null;
        filter?.addEventListener('input', () => {
            clearTimeout(timer);
            timer = setTimeout(() => { auditState.action = filter.value.trim(); auditState.offset = 0; loadAudit(); }, 300);
        });
        document.getElementById('audit-status')?.addEventListener('change', (e) => { auditState.status = e.target.value; auditState.offset = 0; loadAudit(); });
        document.getElementById('audit-days')?.addEventListener('change', (e) => { auditState.days = e.target.value; auditState.offset = 0; loadAudit(); });
        document.getElementById('audit-prev')?.addEventListener('click', () => { auditState.offset = Math.max(0, auditState.offset - auditState.limit); loadAudit(); });
        document.getElementById('audit-next')?.addEventListener('click', () => { auditState.offset += auditState.limit; loadAudit(); });
        document.getElementById('audit-refresh')?.addEventListener('click', loadAudit);
        document.getElementById('audit-export')?.addEventListener('click', () => {
            const link = document.createElement('a');
            link.href = withAuthToken(`/api/v1/audit/export.csv?${auditQuery({ limit: '', offset: '' })}`);
            link.download = 'audit_log.csv';
            document.body.appendChild(link);
            link.click();
            link.remove();
        });
        document.getElementById('audit-top')?.addEventListener('click', (e) => {
            const chip = e.target.closest('[data-audit-action]');
            if (!chip || !filter) return;
            filter.value = chip.getAttribute('data-audit-action');
            auditState.action = filter.value;
            auditState.offset = 0;
            loadAudit();
        });
    });
})();
