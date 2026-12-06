// Advanced data features in the UI:
//  * "Load diff" tab of Run details: what the incremental (CDC) load inserted, updated or skipped, with
//    field-level before / after values of updated rows and the dataset's high watermark;
//  * "Drift" tab of Run details: per-column drift against the repair model's training data and the columns that
//    give the new rows away (domain classifier);
//  * Settings > Audit Log: who did what, filterable, with a CSV export.

(function () {
    const esc = (v) => (window.escapeHtml ? window.escapeHtml(v == null ? '' : String(v)) : String(v == null ? '' : v)
        .replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])));
    const num = (v) => (window.fmtNumber ? window.fmtNumber(v) : String(v ?? '-'));
    const pct = (v) => (v == null ? '-' : `${(v * 100).toFixed(v < 0.1 ? 1 : 0)}%`);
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

    // ------------------------------------------------------------ Drift

    const driftState = {};

    function driftLevelBadge(level) {
        const cls = `drift-${level}`;
        return `<span class="sev-tag ${cls}">${esc(level)}</span>`;
    }

    function renderDrift(batchId, pane) {
        const data = driftState[batchId];
        const r = data && data.report;
        if (!r) {
            pane.innerHTML = `<div class="sheet-empty"><i class="fa-solid fa-chart-area"></i><p>No drift report for this run.</p></div>`;
            return;
        }
        const maxPsi = Math.max(0.3, ...r.columns.map(c => c.psi || 0));
        const dc = r.domain_classifier;
        const rows = r.columns.map(c => {
            const detail = c.kind === 'categorical' || c.kind === 'boolean'
                ? [c.unseen_share ? `${pct(c.unseen_share)} new values${(c.unseen_examples || []).length ? ` (${c.unseen_examples.slice(0, 3).map(esc).join(', ')})` : ''}` : '',
                   ...(c.largest_shifts || []).slice(0, 2).map(s => `${esc(s.value)} ${s.share_change > 0 ? '+' : ''}${pct(s.share_change)}`)].filter(Boolean).join(' · ')
                : `median ${esc(c.reference_median)} &rarr; ${esc(c.current_median)}${c.ks_pvalue != null ? ` · KS p=${c.ks_pvalue < 0.001 ? '&lt;0.001' : c.ks_pvalue.toFixed(3)}` : ''}`;
            return `<div class="bar-row drift-row">
                <span class="bar-label" title="${esc(c.column)} (${esc(c.kind)})">${esc(c.column)}</span>
                <span class="bar-track"><span class="bar-fill drift-${esc(c.level)}" style="width:${Math.min(100, (c.psi / maxPsi) * 100)}%"></span>
                    <span class="drift-mark" style="left:${(0.1 / maxPsi) * 100}%" title="PSI 0.10: moderate"></span>
                    <span class="drift-mark" style="left:${(0.25 / maxPsi) * 100}%" title="PSI 0.25: major"></span></span>
                <span class="bar-value">${(c.psi || 0).toFixed(2)}</span>
                ${driftLevelBadge(c.level)}
                <span class="drift-detail text-secondary">${detail}${c.missing_change && Math.abs(c.missing_change) >= 0.01 ? ` · missing ${c.missing_change > 0 ? '+' : ''}${pct(c.missing_change)}` : ''}</span>
            </div>`;
        }).join('');
        pane.innerHTML = `
            <div class="drift-head">
                ${driftLevelBadge(r.level)}
                <p class="detail-summary">${esc(r.summary)}.</p>
                <button class="btn-refresh-table" data-drift-recompute="${esc(batchId)}" title="Compare with the model's current training data"><i class="fa-solid fa-rotate"></i> Recompute</button>
            </div>
            <div class="stat-chips">
                <div class="stat-chip"><span>Training rows compared</span><strong>${num(r.reference_rows)}</strong></div>
                <div class="stat-chip" title="${r.overlap_rows ? `${num(r.overlap_rows)} rows already in the training data were left out` : ''}"><span>${r.overlap_rows ? 'New or changed rows compared' : 'Rows compared'}</span><strong>${num(r.current_rows)}</strong></div>
                ${dc ? `<div class="stat-chip" title="How well a classifier tells this run's rows from the training rows: 0.5 = indistinguishable, 1.0 = completely different"><span>Separability (AUC)</span><strong>${dc.auc.toFixed(2)}</strong></div>` : ''}
            </div>
            ${dc && dc.drivers && dc.drivers.length ? `
                <section class="drift-drivers">
                    <h4><i class="fa-solid fa-magnifying-glass-chart"></i> What gives the new rows away</h4>
                    ${dc.drivers.map(d => `<div class="bar-row"><span class="bar-label">${esc(d.column)}</span>
                        <span class="bar-track"><span class="bar-fill" style="width:${d.importance * 100}%"></span></span>
                        <span class="bar-value">${pct(d.importance)}</span></div>`).join('')}
                </section>` : ''}
            <h4 class="cdc-heading"><i class="fa-solid fa-chart-column"></i> Population stability per column</h4>
            ${rows || '<p class="text-secondary sheet-note">No comparable columns (identifiers and free text are not compared).</p>'}
            <p class="text-secondary sheet-note">PSI below 0.10 is stable, 0.10&ndash;0.25 moderate, above 0.25 major. A shift only counts when it is also statistically significant, so small files do not raise false alarms. Major drift flags the repair model for retraining.</p>`;
    }

    window.loadDriftPane = async function (batchId, pane, recompute = false) {
        if (!pane) return;
        if (driftState[batchId] && !recompute) { renderDrift(batchId, pane); return; }
        pane.innerHTML = window.sheetLoading ? window.sheetLoading(recompute ? 'Recomputing drift...' : 'Loading the drift report...') : '<p>Loading...</p>';
        try {
            driftState[batchId] = await fetchJson(`/api/v1/ml/drift/${encodeURIComponent(batchId)}${recompute ? '?recompute=true' : ''}`);
            renderDrift(batchId, pane);
        } catch (e) {
            pane.innerHTML = `<div class="sheet-empty"><i class="fa-solid fa-chart-area"></i><p>${esc(e.message)}</p></div>`;
        }
    };

    document.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-drift-recompute]');
        if (!btn) return;
        const pane = btn.closest('[data-sheet-pane="drift"]');
        window.loadDriftPane(btn.getAttribute('data-drift-recompute'), pane, true);
    });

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
