// ML data-repair model: the "ML Models" page (versions, accuracy, training, rollback) and the
// "Repairs" tab of Run details (original vs repaired values, confidence, undo, CSV export).

const mlState = { models: [], training: new Set(), repairs: {}, filters: {} };
const ML_METHOD_LABELS = {
    anomaly: 'Anomaly', format: 'Format', fuzzy: 'Fuzzy match', imputer: 'Imputer', predictor: 'Predictor', key: 'Key'
};
const ML_METHOD_ICONS = {
    anomaly: 'fa-wave-square', format: 'fa-wand-magic-sparkles', fuzzy: 'fa-spell-check',
    imputer: 'fa-fill-drip', predictor: 'fa-brain', key: 'fa-key'
};
const ML_ERROR_LABELS = {
    typo: 'Typos', case: 'Letter case', format: 'Number formats', date_format: 'Date formats',
    null: 'Missing values', outlier: 'Outliers', negative: 'Wrong sign'
};

const mlReducedMotion = () => window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
const mlPct = (v, digits = 1) => (typeof v === 'number' ? `${(v * 100).toFixed(digits)}%` : '—');
const mlEsc = (v) => (typeof escapeHtml === 'function' ? escapeHtml(v) : String(v ?? ''));

function mlWhen(iso) {
    if (!iso) return '—';
    const d = new Date(iso.endsWith('Z') ? iso : `${iso}Z`);
    return isNaN(d) ? iso : d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function mlModelName(key) {
    if (!key) return '—';
    if (key.startsWith('dataset__')) return key.slice(9).replace(/\.[a-z0-9]+$/i, '');
    return key.charAt(0).toUpperCase() + key.slice(1);
}

// Counts up from 0 to the target value (respects reduced motion)
function mlCountUp(el, target, { suffix = '', digits = 0, duration = 900 } = {}) {
    if (!el) return;
    if (typeof target !== 'number' || isNaN(target)) { el.textContent = '—'; return; }
    if (mlReducedMotion()) { el.textContent = `${target.toFixed(digits)}${suffix}`; return; }
    const start = performance.now();
    const step = (now) => {
        const t = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - t, 3);
        el.textContent = `${(target * eased).toFixed(digits)}${suffix}`;
        if (t < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
}

// Accuracy ring: an SVG arc that draws itself once the card is on screen
function mlRing(value, size = 92) {
    const r = size / 2 - 8;
    const c = 2 * Math.PI * r;
    const pct = typeof value === 'number' ? Math.max(0, Math.min(1, value)) : 0;
    const tone = pct >= 0.9 ? 'good' : pct >= 0.75 ? 'ok' : 'low';
    return `
        <div class="ml-ring ${tone}" style="--ring-size:${size}px">
            <svg viewBox="0 0 ${size} ${size}" aria-hidden="true">
                <circle class="ml-ring-track" cx="${size / 2}" cy="${size / 2}" r="${r}"/>
                <circle class="ml-ring-arc" cx="${size / 2}" cy="${size / 2}" r="${r}"
                        stroke-dasharray="${c.toFixed(2)}" stroke-dashoffset="${c.toFixed(2)}"
                        data-target-offset="${(c * (1 - pct)).toFixed(2)}"/>
            </svg>
            <div class="ml-ring-label">
                <strong data-count="${typeof value === 'number' ? (value * 100).toFixed(1) : ''}">${typeof value === 'number' ? '0.0%' : '—'}</strong>
                <span>accuracy</span>
            </div>
        </div>`;
}

// Accuracy of every version as a small line chart (newest on the right)
function mlSparkline(versions) {
    const pts = versions.slice().reverse().filter(v => typeof v.accuracy === 'number');
    if (pts.length < 2) return '';
    const w = 160, h = 38, pad = 4;
    const lo = Math.min(...pts.map(p => p.accuracy)) - 0.02, hi = Math.max(...pts.map(p => p.accuracy)) + 0.02;
    const x = i => pad + (i * (w - 2 * pad)) / (pts.length - 1);
    const y = a => h - pad - ((a - lo) / (hi - lo || 1)) * (h - 2 * pad);
    const line = pts.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)} ${y(p.accuracy).toFixed(1)}`).join(' ');
    const area = `${line} L${x(pts.length - 1).toFixed(1)} ${h} L${x(0).toFixed(1)} ${h} Z`;
    return `
        <svg class="ml-spark" viewBox="0 0 ${w} ${h}" role="img" aria-label="Accuracy of the last ${pts.length} versions">
            <path class="ml-spark-area" d="${area}"/>
            <path class="ml-spark-line" d="${line}" pathLength="1"/>
            ${pts.map((p, i) => `<circle class="ml-spark-dot" cx="${x(i).toFixed(1)}" cy="${y(p.accuracy).toFixed(1)}" r="2.5"><title>v${p.version}: ${mlPct(p.accuracy)}</title></circle>`).join('')}
        </svg>`;
}

function mlErrorBars(metrics) {
    const by = (metrics && metrics.by_error_type) || {};
    const rows = Object.entries(by).filter(([, v]) => v && (v.total || v.count));
    if (!rows.length) return '<p class="ml-muted">No held-out evaluation yet (needs at least 40 clean rows).</p>';
    return `<div class="ml-bars">${rows.map(([kind, v], i) => `
        <div class="ml-bar-row" style="--i:${i}">
            <span class="ml-bar-label">${mlEsc(ML_ERROR_LABELS[kind] || kind)}</span>
            <div class="ml-bar"><div class="ml-bar-fill ${v.accuracy >= 0.9 ? 'good' : v.accuracy >= 0.75 ? 'ok' : 'low'}" style="--w:${(v.accuracy * 100).toFixed(1)}%"></div></div>
            <span class="ml-bar-value">${mlPct(v.accuracy, 0)}<small> of ${v.total ?? v.count}</small></span>
        </div>`).join('')}</div>`;
}

function mlModelCard(m, index) {
    const key = m.dataset_type;
    const current = m.versions.find(v => v.version === m.active_version) || m.versions[0] || {};
    const metrics = current.metrics || {};
    const summary = current.summary || {};
    const poolShare = Math.min(100, Math.round(100 * (m.new_rows_since_train || 0) / (m.retrain_after_rows || 500)));
    const training = mlState.training.has(key);
    const columns = Object.entries(summary.columns || {});
    const relations = summary.relations || [];
    return `
        <article class="ml-card ${training ? 'is-training' : ''}" style="--i:${index}" data-ml-model="${mlEsc(key)}">
            <div class="ml-card-glow" aria-hidden="true"></div>
            <header class="ml-card-head">
                <div class="ml-card-title">
                    <span class="ml-card-icon"><i class="fa-solid fa-brain"></i></span>
                    <div>
                        <h3>${mlEsc(mlModelName(key))}</h3>
                        <span class="ml-muted">${mlEsc(key)} · active v${m.active_version ?? '—'} · trained ${mlEsc(mlWhen(m.trained_at))}</span>
                    </div>
                </div>
                <div class="ml-card-actions">
                    ${m.drift ? `<span class="ml-chip warn" title="${mlEsc(m.drift.reason || '')}"><i class="fa-solid fa-triangle-exclamation"></i> Drift detected</span>` : ''}
                    <button class="btn-primary-glow ml-train-btn" data-ml-train="${mlEsc(key)}" ${training ? 'disabled' : ''}>
                        ${training ? '<span class="ml-spinner"></span> Training…' : '<i class="fa-solid fa-graduation-cap"></i> Train new version'}
                    </button>
                </div>
            </header>
            <div class="ml-card-body">
                <div class="ml-card-score">
                    ${mlRing(m.accuracy)}
                    <dl class="ml-kv">
                        <div><dt>Rows learned</dt><dd>${(m.rows_used ?? 0).toLocaleString()}</dd></div>
                        <div><dt>Detection rate</dt><dd>${mlPct(metrics.detection_rate)}</dd></div>
                        <div><dt>False changes</dt><dd>${mlPct(metrics.false_change_rate, 2)}</dd></div>
                        <div><dt>Primary key</dt><dd>${mlEsc(summary.primary_key || '—')}</dd></div>
                    </dl>
                </div>
                <div class="ml-card-section">
                    <h4>Repair accuracy by error type <span class="ml-muted">(held-out clean rows with injected errors)</span></h4>
                    ${mlErrorBars(metrics)}
                </div>
                <div class="ml-card-section ml-learned">
                    <h4>What the model learned</h4>
                    <div class="ml-tags">
                        ${columns.slice(0, 14).map(([c, info]) => `<span class="ml-tag" title="${mlEsc(info.predictor ? `predictor: ${info.predictor}${typeof info.predictor_quality === 'number' ? ` (quality ${info.predictor_quality.toFixed(2)})` : ''}` : '')}"><b>${mlEsc(c)}</b> ${mlEsc(info.kind || '')}</span>`).join('')}
                        ${columns.length > 14 ? `<span class="ml-tag more">+${columns.length - 14} more</span>` : ''}
                    </div>
                    ${relations.length ? `<div class="ml-relations">${relations.map(r => `<code>${mlEsc(r)}</code>`).join('')}</div>` : ''}
                    ${(summary.foreign_keys || []).length ? `<p class="ml-muted">Foreign keys: ${summary.foreign_keys.map(mlEsc).join(', ')}</p>` : ''}
                </div>
                <div class="ml-card-section">
                    <h4>Automatic retraining</h4>
                    <div class="ml-pool">
                        <div class="ml-pool-bar"><div class="ml-pool-fill" style="--w:${poolShare}%"></div></div>
                        <span class="ml-muted">${(m.new_rows_since_train || 0).toLocaleString()} / ${(m.retrain_after_rows || 0).toLocaleString()} new clean rows · pool ${(m.pool_rows || 0).toLocaleString()} rows</span>
                    </div>
                </div>
            </div>
            <details class="ml-versions">
                <summary><i class="fa-solid fa-clock-rotate-left"></i> ${plural(m.versions.length, 'version')} ${mlSparkline(m.versions)}</summary>
                <ol class="ml-timeline">
                    ${m.versions.map(v => `
                        <li class="${v.version === m.active_version ? 'active' : ''}">
                            <span class="ml-timeline-dot"></span>
                            <div class="ml-timeline-main">
                                <strong>v${v.version}</strong>
                                <span class="ml-muted">${mlEsc(mlWhen(v.trained_at))} · ${(v.rows_used ?? 0).toLocaleString()} rows · ${mlEsc(v.reason || '')}${v.note ? ` · ${mlEsc(v.note)}` : ''}</span>
                            </div>
                            <span class="ml-timeline-acc">${mlPct(v.accuracy)}</span>
                            ${v.version === m.active_version
                                ? '<span class="ml-chip good"><i class="fa-solid fa-circle-check"></i> Active</span>'
                                : `<button class="btn-refresh-table" data-ml-rollback="${mlEsc(key)}" data-version="${v.version}"><i class="fa-solid fa-rotate-left"></i> Use this version</button>`}
                        </li>`).join('')}
                </ol>
            </details>
        </article>`;
}

function mlEmptyState() {
    return `
        <div class="ml-empty">
            <div class="ml-empty-orb" aria-hidden="true"><i class="fa-solid fa-brain"></i></div>
            <h3>No repair model yet</h3>
            <p class="ml-muted">Run a file through the pipeline. The first run of each dataset trains its model on the file's clean rows, then repairs the rest.</p>
            <button class="btn-primary-glow" onclick="window.activateView && window.activateView('dashboard-view')"><i class="fa-solid fa-upload"></i> Upload a file</button>
        </div>`;
}

function mlAnimateIn(root) {
    root.querySelectorAll('.ml-ring-arc').forEach(arc => {
        const target = arc.getAttribute('data-target-offset');
        if (mlReducedMotion()) { arc.style.strokeDashoffset = target; return; }
        requestAnimationFrame(() => requestAnimationFrame(() => { arc.style.strokeDashoffset = target; }));
    });
    root.querySelectorAll('[data-count]').forEach(el => {
        const v = parseFloat(el.getAttribute('data-count'));
        if (!isNaN(v)) mlCountUp(el, v, { suffix: '%', digits: 1, duration: 1100 });
    });
    requestAnimationFrame(() => root.querySelectorAll('.ml-bars, .ml-pool, .ml-spark').forEach(el => el.classList.add('is-in')));
}

function renderMlModels() {
    const host = document.getElementById('ml-models');
    if (!host) return;
    host.innerHTML = mlState.models.length ? mlState.models.map(mlModelCard).join('') : mlEmptyState();
    mlAnimateIn(host);

    const stats = document.getElementById('ml-hero-stats');
    if (stats) {
        const accs = mlState.models.map(m => m.accuracy).filter(a => typeof a === 'number');
        const avg = accs.length ? accs.reduce((a, b) => a + b, 0) / accs.length : null;
        const versions = mlState.models.reduce((n, m) => n + m.versions.length, 0);
        stats.innerHTML = `
            <div class="ml-stat"><strong data-stat="models">0</strong><span>models</span></div>
            <div class="ml-stat"><strong data-stat="versions">0</strong><span>versions</span></div>
            <div class="ml-stat"><strong data-stat="acc">—</strong><span>mean accuracy</span></div>
            <div class="ml-stat"><strong>${mlPct(mlState.minConfidence, 0)}</strong><span>review below</span></div>
            <div class="ml-stat"><span class="ml-chip ${mlState.enabled ? 'good' : 'warn'}"><span class="ml-live-dot"></span>${mlState.enabled ? 'Repair on' : 'Repair off'}</span></div>`;
        mlCountUp(stats.querySelector('[data-stat="models"]'), mlState.models.length, { duration: 600 });
        mlCountUp(stats.querySelector('[data-stat="versions"]'), versions, { duration: 700 });
        if (avg !== null) mlCountUp(stats.querySelector('[data-stat="acc"]'), avg * 100, { suffix: '%', digits: 1 });
    }
}

window.loadMlView = async function() {
    const host = document.getElementById('ml-models');
    if (!host) return;
    if (!mlState.models.length) host.innerHTML = '<div class="ml-skeleton"></div><div class="ml-skeleton"></div>';
    try {
        const data = await fetchJson('/api/v1/ml/models');
        mlState.models = data.models || [];
        mlState.enabled = data.enabled;
        mlState.minConfidence = data.min_confidence;
        renderMlModels();
    } catch (e) {
        host.innerHTML = `<div class="ml-empty"><h3>Could not load the models</h3><p class="ml-muted">${mlEsc(e.message)}</p></div>`;
    }
};

window.trainMlModel = async function(key) {
    const keys = key ? [key] : mlState.models.map(m => m.dataset_type);
    keys.forEach(k => mlState.training.add(k));
    const allBtn = document.getElementById('btn-ml-train-all');
    if (!key && allBtn) { allBtn.disabled = true; allBtn.innerHTML = '<span class="ml-spinner"></span> Training…'; }
    renderMlModels();
    try {
        const res = await fetchJson('/api/v1/ml/train', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(key ? { dataset_type: key } : { all: true })
        });
        const done = res.trained || [];
        const text = done.map(t => `${mlModelName(t.dataset_type)} v${t.version}${typeof t.accuracy === 'number' ? ` (${mlPct(t.accuracy)})` : ''}`).join(', ');
        showToast('success', done.length ? `Trained ${text}` : 'Nothing to train yet');
        (res.errors || []).forEach(err => showToast('error', `${mlModelName(err.dataset_type)}: ${err.error}`));
    } catch (e) {
        showToast('error', `Training failed: ${e.message}`);
    } finally {
        keys.forEach(k => mlState.training.delete(k));
        if (allBtn) { allBtn.disabled = false; allBtn.innerHTML = '<i class="fa-solid fa-graduation-cap"></i> Retrain all'; }
        await window.loadMlView();
    }
};

async function mlRollback(key, version) {
    try {
        const res = await fetchJson(`/api/v1/ml/models/${encodeURIComponent(key)}/rollback`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ version: Number(version) })
        });
        showToast('success', `${mlModelName(key)} now uses v${res.active_version}`);
        await window.loadMlView();
    } catch (e) {
        showToast('error', `Rollback failed: ${e.message}`);
    }
}

document.addEventListener('click', (e) => {
    const train = e.target.closest('[data-ml-train]');
    if (train) { window.trainMlModel(train.getAttribute('data-ml-train')); return; }
    const rollback = e.target.closest('[data-ml-rollback]');
    if (rollback) { mlRollback(rollback.getAttribute('data-ml-rollback'), rollback.getAttribute('data-version')); return; }
    if (e.target.closest('#btn-ml-train-all')) { window.trainMlModel(null); return; }
    if (e.target.closest('#btn-ml-refresh')) window.loadMlView();
});

// ---------------------------------------------------------------- Repairs tab of Run details

function mlConfidence(c, min) {
    const pct = Math.round((c || 0) * 100);
    const tone = c >= 0.9 ? 'good' : c >= (min ?? 0.7) ? 'ok' : 'low';
    return `<div class="ml-conf ${tone}" title="Confidence ${pct}%"><div class="ml-conf-bar"><div class="ml-conf-fill" style="--w:${pct}%"></div></div><span>${pct}%</span></div>`;
}

function mlCell(v) {
    if (v === null || v === undefined || v === '') return '<span class="ml-null">empty</span>';
    return mlEsc(v);
}

function renderRepairsPane(batchId, pane) {
    const data = mlState.repairs[batchId];
    if (!data) return;
    const f = mlState.filters[batchId] || (mlState.filters[batchId] = { view: 'all', method: '', q: '' });
    const s = data.summary || {};
    const methods = Object.keys(s.by_method || {}).length ? Object.keys(s.by_method) : [...new Set(data.entries.map(e => e.method))];
    const q = f.q.trim().toLowerCase();
    const rows = data.entries.filter(e =>
        (f.view === 'all' || (f.view === 'review' && e.needs_review && !e.undone) || (f.view === 'undone' && e.undone) || (f.view === 'active' && !e.undone)) &&
        (!f.method || e.method === f.method) &&
        (!q || [e.column, e.original, e.repaired, e.row_key, e.action].some(v => String(v ?? '').toLowerCase().includes(q))));
    const shown = rows.slice(0, 500);

    if (!data.total) {
        pane.innerHTML = `
            <div class="ml-empty compact">
                <div class="ml-empty-orb small" aria-hidden="true"><i class="fa-solid fa-circle-check"></i></div>
                <h3>No repairs in this run</h3>
                <p class="ml-muted">${s.model_version ? `Model ${mlEsc(mlModelName(s.model_key))} v${s.model_version} checked every row and found nothing to fix.` : 'The ML repair step did not run for this pipeline run.'}</p>
            </div>`;
        return;
    }
    pane.innerHTML = `
        <div class="ml-repair-head">
            <div class="ml-repair-stats">
                <div class="ml-stat"><strong data-c="${data.total}">0</strong><span>values repaired</span></div>
                <div class="ml-stat"><strong data-c="${s.rows_repaired || 0}">0</strong><span>rows repaired</span></div>
                <div class="ml-stat ${data.needs_review ? 'warn' : ''}"><strong data-c="${data.needs_review}">0</strong><span>need review</span></div>
                <div class="ml-stat"><strong>${mlPct(s.average_confidence, 0)}</strong><span>mean confidence</span></div>
                <div class="ml-stat"><strong>v${mlEsc(s.model_version ?? '—')}</strong><span>${mlEsc(mlModelName(s.model_key))} model</span></div>
            </div>
            <div class="ml-repair-actions">
                <a class="btn-refresh-table" href="${withAuthToken(`/api/v1/repairs/${encodeURIComponent(batchId)}.csv`)}" download><i class="fa-solid fa-file-csv"></i> CSV</a>
                <button class="btn-refresh-table danger" data-repair-undo-all="${mlEsc(batchId)}" ${data.active ? '' : 'disabled'}><i class="fa-solid fa-rotate-left"></i> Undo all</button>
            </div>
        </div>
        ${Object.keys(s.by_method || {}).length ? `<div class="ml-method-strip">${Object.entries(s.by_method).map(([m, n]) => `
            <span class="ml-method-pill m-${mlEsc(m)}" style="flex:${n}" title="${mlEsc(ML_METHOD_LABELS[m] || m)}: ${n}"><i class="fa-solid ${ML_METHOD_ICONS[m] || 'fa-wrench'}"></i> ${mlEsc(ML_METHOD_LABELS[m] || m)} <b>${n}</b></span>`).join('')}</div>` : ''}
        <div class="ml-repair-filters">
            <div class="segmented" role="tablist">
                ${[['all', 'All'], ['active', 'Active'], ['review', 'Needs review'], ['undone', 'Undone']].map(([k, l]) =>
                    `<button class="segmented-btn ${f.view === k ? 'active' : ''}" data-repair-view="${k}">${l}</button>`).join('')}
            </div>
            <select class="ml-select" data-repair-method>
                <option value="">Every method</option>
                ${methods.map(m => `<option value="${mlEsc(m)}" ${f.method === m ? 'selected' : ''}>${mlEsc(ML_METHOD_LABELS[m] || m)}</option>`).join('')}
            </select>
            <input class="ml-search" type="search" placeholder="Search column, value or key…" value="${mlEsc(f.q)}" data-repair-search>
        </div>
        <div class="ml-repair-table-wrap">
            <table class="ml-repair-table">
                <thead><tr><th>Row</th><th>Column</th><th>Original → Repaired</th><th>Method</th><th>Confidence</th><th></th></tr></thead>
                <tbody>
                    ${shown.map((e, i) => `
                        <tr class="${e.undone ? 'is-undone' : ''} ${e.needs_review && !e.undone ? 'is-review' : ''}" style="--i:${Math.min(i, 30)}">
                            <td><span class="ml-row-num">${e.row ?? '—'}</span>${e.row_key ? `<small class="ml-muted">${mlEsc(e.row_key)}</small>` : ''}</td>
                            <td><code>${mlEsc(e.column)}</code></td>
                            <td class="ml-diff">
                                <span class="ml-orig">${mlCell(e.original)}</span>
                                <i class="fa-solid fa-arrow-right-long ml-diff-arrow"></i>
                                <span class="ml-new">${mlCell(e.repaired)}</span>
                                ${e.action ? `<small class="ml-action">${mlEsc(e.action)}</small>` : ''}
                            </td>
                            <td><span class="ml-method m-${mlEsc(e.method)}"><i class="fa-solid ${ML_METHOD_ICONS[e.method] || 'fa-wrench'}"></i> ${mlEsc(ML_METHOD_LABELS[e.method] || e.method)}</span>${e.stage === 'storage' ? '<small class="ml-muted">at storage</small>' : ''}</td>
                            <td>${mlConfidence(e.confidence, data.min_confidence)}${e.needs_review && !e.undone ? '<small class="ml-review-flag"><i class="fa-solid fa-user-check"></i> Human Review</small>' : ''}</td>
                            <td>${e.undone
                                ? `<span class="ml-chip">Undone${e.undone_by ? ` by ${mlEsc(e.undone_by)}` : ''}</span>`
                                : `<button class="ml-undo-btn" data-repair-undo="${e.id}" data-batch="${mlEsc(batchId)}" title="Restore the original value"><i class="fa-solid fa-rotate-left"></i> Undo</button>`}</td>
                        </tr>`).join('') || '<tr><td colspan="6" class="ml-muted" style="text-align:center;padding:18px">No repairs match these filters.</td></tr>'}
                </tbody>
            </table>
        </div>
        ${rows.length > shown.length ? `<p class="ml-muted">Showing ${shown.length} of ${rows.length}. Download the CSV for every repair.</p>` : ''}`;
    pane.querySelectorAll('[data-c]').forEach(el => mlCountUp(el, Number(el.getAttribute('data-c')), { duration: 700 }));
    requestAnimationFrame(() => pane.querySelectorAll('.ml-method-strip, .ml-repair-table').forEach(el => el.classList.add('is-in')));
}

window.loadRepairsPane = async function(batchId, pane, force = false) {
    if (!batchId || !pane) return;
    if (mlState.repairs[batchId] && !force) { renderRepairsPane(batchId, pane); return; }
    pane.innerHTML = '<div class="ml-skeleton short"></div><div class="ml-skeleton"></div>';
    try {
        mlState.repairs[batchId] = await fetchJson(`/api/v1/repairs/${encodeURIComponent(batchId)}`);
        renderRepairsPane(batchId, pane);
    } catch (e) {
        pane.innerHTML = `<div class="ml-empty compact"><h3>Could not load the repairs</h3><p class="ml-muted">${mlEsc(e.message)}</p></div>`;
    }
};

async function mlUndo(batchId, ids, button) {
    const pane = button && button.closest('[data-sheet-pane="repairs"]');
    if (button) { button.disabled = true; button.innerHTML = '<span class="ml-spinner"></span>'; }
    try {
        const res = await fetchJson(`/api/v1/repairs/${encodeURIComponent(batchId)}/undo`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(ids ? { ids } : {})
        });
        showToast('success', `Restored ${plural(res.undone, 'original value')}`);
        const row = button && button.closest('tr');
        if (row && ids && ids.length === 1 && !mlReducedMotion() && row.animate) {
            await row.animate([{ background: 'var(--color-orange-soft)' }, { background: 'transparent' }], { duration: 500 }).finished.catch(() => {});
        }
        if (pane) await window.loadRepairsPane(batchId, pane, true);
    } catch (e) {
        showToast('error', `Undo failed: ${e.message}`);
        if (button) { button.disabled = false; button.innerHTML = '<i class="fa-solid fa-rotate-left"></i> Undo'; }
    }
}

document.addEventListener('click', (e) => {
    const one = e.target.closest('[data-repair-undo]');
    if (one) { mlUndo(one.getAttribute('data-batch'), [Number(one.getAttribute('data-repair-undo'))], one); return; }
    const all = e.target.closest('[data-repair-undo-all]');
    if (all) {
        const batchId = all.getAttribute('data-repair-undo-all');
        const data = mlState.repairs[batchId];
        if (all.dataset.confirm !== 'yes') {
            // two-step confirmation without a browser dialog
            all.dataset.confirm = 'yes';
            all.innerHTML = `<i class="fa-solid fa-triangle-exclamation"></i> Undo ${data ? data.active : ''}? Click again`;
            setTimeout(() => { if (all.isConnected) { all.dataset.confirm = ''; all.innerHTML = '<i class="fa-solid fa-rotate-left"></i> Undo all'; } }, 4000);
            return;
        }
        mlUndo(batchId, null, all);
        return;
    }
    const view = e.target.closest('[data-repair-view]');
    if (view) {
        const pane = view.closest('[data-sheet-pane="repairs"]');
        const batchId = pane && pane.dataset.batch;
        if (batchId) { mlState.filters[batchId].view = view.getAttribute('data-repair-view'); renderRepairsPane(batchId, pane); }
    }
});

document.addEventListener('change', (e) => {
    const sel = e.target.closest('[data-repair-method]');
    if (!sel) return;
    const pane = sel.closest('[data-sheet-pane="repairs"]');
    if (pane) { mlState.filters[pane.dataset.batch].method = sel.value; renderRepairsPane(pane.dataset.batch, pane); }
});

let mlSearchTimer = null;
document.addEventListener('input', (e) => {
    const input = e.target.closest('[data-repair-search]');
    if (!input) return;
    const pane = input.closest('[data-sheet-pane="repairs"]');
    clearTimeout(mlSearchTimer);
    mlSearchTimer = setTimeout(() => {
        if (!pane) return;
        mlState.filters[pane.dataset.batch].q = input.value;
        renderRepairsPane(pane.dataset.batch, pane);
        const again = pane.querySelector('[data-repair-search]');
        if (again) { again.focus(); again.setSelectionRange(again.value.length, again.value.length); }
    }, 200);
});
