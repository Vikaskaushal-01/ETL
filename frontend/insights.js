// Dashboard insights and run management: trend chart ranges, system status, dataset preview,
// run comparison, history export and run deletion. All data comes from the API.

const insightState = {
    chartRange: 'recent', // 'recent' | '14' | '30'
    systemLoading: false
};

// ---------- Dialog ----------

window.openSheet = function(title, subtitle, bodyHtml, wide = false) {
    const overlay = document.getElementById('sheet-overlay');
    if (!overlay) return;
    document.getElementById('sheet-title').textContent = title;
    document.getElementById('sheet-subtitle').textContent = subtitle || '';
    document.getElementById('sheet-body').innerHTML = bodyHtml;
    overlay.querySelector('.sheet').classList.toggle('wide', wide);
    overlay.hidden = false;
    document.getElementById('btn-sheet-close')?.focus();
};

window.closeSheet = function() {
    const overlay = document.getElementById('sheet-overlay');
    if (overlay && !overlay.hidden) overlay.hidden = true;
};

function setSheetBody(html) {
    const body = document.getElementById('sheet-body');
    if (body) body.innerHTML = html;
}

function sheetLoading(text) {
    return `<div class="sheet-loading"><div class="spinner"></div><span>${escapeHtml(text)}</span></div>`;
}

function fmtNumber(value, digits = 2) {
    if (value == null) return '-';
    if (typeof value !== 'number') return escapeHtml(value);
    return Number.isInteger(value) ? value.toLocaleString() : value.toLocaleString(undefined, { maximumFractionDigits: digits });
}

// ---------- Dataset preview & column profile ----------

window.previewRun = async function(batchId) {
    window.openSheet('Dataset preview', batchId, sheetLoading('Reading and profiling the dataset...'), true);
    let data;
    try {
        data = await fetchJson(`/api/v1/history/${encodeURIComponent(batchId)}/preview?rows=50`);
    } catch (e) {
        setSheetBody(`<p class="sheet-error"><i class="fa-solid fa-circle-exclamation"></i> ${escapeHtml(e.message)}</p>`);
        return;
    }
    document.getElementById('sheet-title').textContent = data.filename || 'Dataset preview';
    document.getElementById('sheet-subtitle').textContent =
        `${data.source === 'cleaned' ? 'Cleaned dataset' : 'Raw upload (not cleaned yet)'} · ${batchId}`;

    const nullColumns = data.columns.filter(c => c.null_pct > 0).length;
    const chips = `
        <div class="stat-chips">
            <div class="stat-chip"><span>Rows</span><strong>${fmtNumber(data.total_rows)}</strong></div>
            <div class="stat-chip"><span>Columns</span><strong>${data.columns.length}</strong></div>
            <div class="stat-chip"><span>Columns with nulls</span><strong class="${nullColumns ? 'text-orange' : 'text-green'}">${nullColumns}</strong></div>
            <div class="stat-chip"><span>Profiled</span><strong>${fmtNumber(data.profiled_rows)} rows</strong></div>
        </div>`;

    const profileRows = data.columns.map(c => {
        const detail = c.min != null
            ? `${fmtNumber(c.min)} &ndash; ${fmtNumber(c.max)} <span class="text-secondary">(mean ${fmtNumber(c.mean)})</span>`
            : c.top ? `<span class="text-secondary">most common</span> ${escapeHtml(String(c.top.value).slice(0, 40))} <span class="text-secondary">&times;${c.top.count}</span>` : '-';
        const tone = c.null_pct >= 20 ? 'bad' : c.null_pct > 0 ? 'warn' : 'good';
        return `
            <tr>
                <td><strong>${escapeHtml(c.name)}</strong></td>
                <td><code>${escapeHtml(c.dtype)}</code></td>
                <td>
                    <div class="null-meter ${tone}"><span style="width:${Math.max(c.null_pct, c.null_pct ? 3 : 0)}%"></span></div>
                    <span class="cell-sub">${c.null_pct}%</span>
                </td>
                <td>${fmtNumber(c.unique)}</td>
                <td>${detail}</td>
            </tr>`;
    }).join('');

    const cols = data.rows.length ? Object.keys(data.rows[0]) : [];
    const sampleTable = cols.length ? `
        <div class="table-scroll sheet-table">
            <table class="data-table compact">
                <thead><tr>${cols.map(c => `<th>${escapeHtml(c)}</th>`).join('')}</tr></thead>
                <tbody>${data.rows.map(r => `<tr>${cols.map(c => `<td>${r[c] == null ? '<span class="null-cell">null</span>' : escapeHtml(r[c])}</td>`).join('')}</tr>`).join('')}</tbody>
            </table>
        </div>` : '<p class="text-secondary">The dataset has no rows.</p>';

    setSheetBody(`
        ${chips}
        <div class="segmented sheet-tabs" role="tablist">
            <button class="segmented-btn active" data-sheet-tab="profile" role="tab">Column profile</button>
            <button class="segmented-btn" data-sheet-tab="rows" role="tab">First ${data.rows.length} rows</button>
        </div>
        <div data-sheet-pane="profile">
            <div class="table-scroll sheet-table">
                <table class="data-table compact">
                    <thead><tr><th>Column</th><th>Type</th><th>Nulls</th><th>Distinct</th><th>Range / top value</th></tr></thead>
                    <tbody>${profileRows}</tbody>
                </table>
            </div>
        </div>
        <div data-sheet-pane="rows" hidden>${sampleTable}</div>`);
};

// ---------- Compare runs ----------

async function comparableRuns() {
    const history = await fetchJson('/api/v1/history');
    viewState.history = history;
    return history.filter(r => r.status !== 'Not Run' && r.status !== 'Running');
}

window.openCompareRuns = async function(preselected = []) {
    window.openSheet('Compare runs', 'Pick two runs to see their metrics and columns side by side', sheetLoading('Loading your runs...'), true);
    let runs;
    try {
        runs = await comparableRuns();
    } catch (e) {
        setSheetBody(`<p class="sheet-error">${escapeHtml(e.message)}</p>`);
        return;
    }
    if (runs.length < 2) {
        setSheetBody('<div class="sheet-empty"><i class="fa-solid fa-code-compare"></i><p>You need at least two finished runs to compare.</p></div>');
        return;
    }
    const [a, b] = preselected.length === 2 ? preselected : [runs[1].batch_id, runs[0].batch_id];
    const options = (selected) => runs.map(r =>
        `<option value="${escapeHtml(r.batch_id)}" ${r.batch_id === selected ? 'selected' : ''}>${escapeHtml(r.filename || r.batch_id)} · ${fmtDateTime(r.started_at || r.uploaded_at)}</option>`
    ).join('');
    setSheetBody(`
        <div class="compare-pickers">
            <label><span class="compare-tag a">A</span><select class="page-select" id="compare-a">${options(a)}</select></label>
            <button class="btn-icon" id="btn-compare-swap" title="Swap A and B"><i class="fa-solid fa-right-left"></i></button>
            <label><span class="compare-tag b">B</span><select class="page-select" id="compare-b">${options(b)}</select></label>
        </div>
        <div id="compare-result"></div>`);
    const run = () => renderComparison(document.getElementById('compare-a').value, document.getElementById('compare-b').value);
    document.getElementById('compare-a').addEventListener('change', run);
    document.getElementById('compare-b').addEventListener('change', run);
    document.getElementById('btn-compare-swap').addEventListener('click', () => {
        const selA = document.getElementById('compare-a');
        const selB = document.getElementById('compare-b');
        [selA.value, selB.value] = [selB.value, selA.value];
        run();
    });
    run();
};

async function renderComparison(a, b) {
    const target = document.getElementById('compare-result');
    if (!target) return;
    if (a === b) {
        target.innerHTML = '<p class="text-secondary sheet-note">Pick two different runs.</p>';
        return;
    }
    target.innerHTML = sheetLoading('Comparing...');
    let data;
    try {
        data = await fetchJson(`/api/v1/history/compare?a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`);
    } catch (e) {
        target.innerHTML = `<p class="sheet-error">${escapeHtml(e.message)}</p>`;
        return;
    }
    const rows = data.metrics.map(m => {
        const delta = m.delta == null || m.delta === 0 ? '<span class="text-secondary">&ndash;</span>'
            : `<span class="delta ${m.better === 'b' ? 'up' : m.better === 'a' ? 'down' : ''}">${m.delta > 0 ? '+' : ''}${fmtNumber(m.delta)}</span>`;
        return `
            <tr>
                <td>${escapeHtml(m.label)}</td>
                <td class="${m.better === 'a' ? 'is-better' : ''}">${fmtNumber(m.a)}</td>
                <td class="${m.better === 'b' ? 'is-better' : ''}">${fmtNumber(m.b)}</td>
                <td>${delta}</td>
            </tr>`;
    }).join('');
    const chips = (cols, cls) => cols.length
        ? cols.map(c => `<span class="col-chip ${cls}">${escapeHtml(c)}</span>`).join('')
        : '<span class="text-secondary">none</span>';
    target.innerHTML = `
        <table class="data-table compact compare-table">
            <thead><tr><th>Metric</th><th><span class="compare-tag a">A</span> ${statusBadge(data.a.status)}</th><th><span class="compare-tag b">B</span> ${statusBadge(data.b.status)}</th><th>B &minus; A</th></tr></thead>
            <tbody>${rows}</tbody>
        </table>
        <div class="compare-schema">
            <h4>Columns</h4>
            <div><span class="schema-label">Only in A</span>${chips(data.schema.only_in_a, 'a')}</div>
            <div><span class="schema-label">Only in B</span>${chips(data.schema.only_in_b, 'b')}</div>
            <div><span class="schema-label">Shared</span><span class="text-secondary">${plural(data.schema.shared.length, 'column')}</span></div>
        </div>`;
}

// ---------- Export & delete ----------

window.exportHistory = function() {
    const link = document.createElement('a');
    link.href = withAuthToken('/api/v1/history/export');
    link.download = 'pipeline_run_history.csv';
    document.body.appendChild(link);
    link.click();
    link.remove();
    showToast('success', 'Run history exported as CSV.');
};

window.deleteRun = async function(batchId) {
    const run = (viewState.history || []).find(r => r.batch_id === batchId);
    const name = run?.filename || batchId;
    if (!confirmAction(`Delete the run of "${name}" (${batchId})?\n\nIts logs, reports and staging rows are removed. This cannot be undone.`)) return;
    try {
        const res = await fetchJson(`/api/v1/history/${encodeURIComponent(batchId)}`, { method: 'DELETE' });
        showToast('success', `Deleted ${name} (${res.files_removed} file${res.files_removed === 1 ? '' : 's'} removed).`);
    } catch (e) {
        showToast('error', e.message);
        return;
    }
    viewState.historySelected?.delete(batchId);
    loadDashboardStats();
    if (document.getElementById('history-view')?.classList.contains('active')) window.loadHistoryView();
    else viewState.history = (viewState.history || []).filter(r => r.batch_id !== batchId);
};

// ---------- System status ----------

function fmtUptime(seconds) {
    const d = Math.floor(seconds / 86400), h = Math.floor(seconds % 86400 / 3600), m = Math.floor(seconds % 3600 / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}

window.loadSystemStatus = async function(manual = false) {
    const target = document.getElementById('dash-system-status');
    const btn = document.getElementById('btn-system-check');
    if (!target || insightState.systemLoading) return;
    insightState.systemLoading = true;
    btn?.classList.add('is-loading');
    try {
        const s = await fetchJson('/api/v1/dashboard/system');
        const engine = s.llm.active_engine;
        const engineLabel = engine === 'gemini' ? `Gemini${s.llm.models[0] ? ` · ${s.llm.models[0]}` : ''}`
            : engine === 'ollama' ? 'Ollama (local)' : 'Offline engine';
        const items = [
            { icon: 'fa-database', label: 'Database', tone: s.database.connected ? 'ok' : 'bad',
              value: s.database.connected ? `${s.database.dialect} · ${s.database.latency_ms} ms` : 'Unreachable' },
            { icon: 'fa-robot', label: 'AI engine', tone: engine === 'offline' ? 'warn' : 'ok', value: engineLabel,
              title: engine === 'offline' ? 'No LLM configured or reachable: reports and chat use the built-in rule engine.' : '' },
            { icon: 'fa-server', label: 'API', tone: 'ok', value: `v${s.version} · up ${fmtUptime(s.uptime_seconds)}` },
            { icon: 'fa-folder-open', label: 'Workspace', tone: 'ok', value: `${s.workspace.files} files · ${fmtBytes(s.workspace.bytes)}` }
        ];
        target.innerHTML = items.map(i => `
            <div class="system-row" title="${escapeHtml(i.title || '')}">
                <span class="system-dot ${i.tone}"></span>
                <i class="fa-solid ${i.icon}"></i>
                <span class="system-label">${i.label}</span>
                <span class="system-value">${escapeHtml(i.value)}</span>
            </div>`).join('') +
            `<div class="system-checked">Checked ${new Date().toLocaleTimeString()}</div>`;
        if (manual) showToast(s.database.connected ? 'success' : 'error', s.database.connected ? 'All systems reachable.' : 'The database is not reachable.');
    } catch (e) {
        target.innerHTML = `<p class="sheet-error">${escapeHtml(e.message)}</p>`;
    } finally {
        insightState.systemLoading = false;
        btn?.classList.remove('is-loading');
    }
};

// ---------- Chart range: last runs or daily trend ----------

window.renderDashboardChart = async function() {
    const title = document.getElementById('dash-chart-title');
    const foot = document.getElementById('dash-chart-foot');
    if (insightState.chartRange === 'recent') {
        if (title) title.textContent = 'Execution Duration Trend';
        renderCharts(state.recentRuns || []);
        const runs = state.recentRuns || [];
        const failed = runs.filter(r => r.status === 'Failed').length;
        if (foot) foot.innerHTML = runs.length ? `Last ${runs.length} runs${failed ? ` · <span class="text-red">${failed} failed</span>` : ' · none failed'}` : '';
        return;
    }
    const days = insightState.chartRange;
    if (title) title.textContent = `Daily Activity · ${days} days`;
    let data;
    try {
        data = await fetchJson(`/api/v1/dashboard/trends?days=${days}`);
    } catch (e) {
        if (foot) foot.innerHTML = `<span class="text-red">${escapeHtml(e.message)}</span>`;
        return;
    }
    if (insightState.chartRange !== days) return; // the range changed while loading
    renderTrendChart(data);
    const t = data.totals;
    if (foot) {
        foot.innerHTML = t.runs
            ? `${t.runs} runs · <span class="text-green">${t.succeeded} succeeded</span> · <span class="${t.failed ? 'text-red' : ''}">${t.failed} failed</span>` +
              (t.busiest_day ? ` · busiest ${new Date(t.busiest_day + 'T00:00:00').toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}` : '')
            : 'No runs in this period.';
    }
};

function renderTrendChart(data) {
    const canvas = document.getElementById('executionHistoryChart');
    if (!canvas || typeof Chart === 'undefined') return;
    if (state.historyChart) state.historyChart.destroy();
    const css = getComputedStyle(document.documentElement);
    const green = css.getPropertyValue('--color-green').trim() || '#16a34a';
    const red = css.getPropertyValue('--color-red').trim() || '#dc2626';
    const accent = css.getPropertyValue('--color-blue').trim() || '#4f46e5';
    const muted = css.getPropertyValue('--text-muted').trim() || '#8a8f9a';
    const secondary = css.getPropertyValue('--text-secondary').trim() || '#565b66';
    const gridColor = css.getPropertyValue('--chart-grid').trim() || 'rgba(15, 23, 42, 0.06)';
    const tickFont = { family: 'Plus Jakarta Sans', size: 10 };
    const labels = data.series.map(d => new Date(d.date + 'T00:00:00').toLocaleDateString(undefined, { month: 'short', day: 'numeric' }));

    state.historyChart = new Chart(canvas.getContext('2d'), {
        data: {
            labels,
            datasets: [
                { type: 'bar', label: 'Succeeded', data: data.series.map(d => d.succeeded), backgroundColor: `${green}cc`, borderRadius: 4, stack: 'runs', maxBarThickness: 18, yAxisID: 'y' },
                { type: 'bar', label: 'Failed', data: data.series.map(d => d.failed), backgroundColor: `${red}cc`, borderRadius: 4, stack: 'runs', maxBarThickness: 18, yAxisID: 'y' },
                { type: 'line', label: 'Avg quality %', data: data.series.map(d => d.avg_quality), borderColor: accent, backgroundColor: accent,
                  borderWidth: 2, tension: 0.35, pointRadius: 2.5, spanGaps: true, yAxisID: 'q' }
            ]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: {
                legend: { position: 'bottom', labels: { boxWidth: 10, boxHeight: 10, font: tickFont, color: secondary } },
                tooltip: { backgroundColor: '#12141a', padding: 10, cornerRadius: 8, titleFont: { ...tickFont, size: 11, weight: '700' }, bodyFont: { ...tickFont, size: 11 } }
            },
            scales: {
                x: { stacked: true, grid: { display: false }, ticks: { color: muted, font: tickFont, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
                y: { stacked: true, beginAtZero: true, border: { display: false }, grid: { color: gridColor },
                     ticks: { color: muted, font: tickFont, precision: 0 }, title: { display: true, text: 'Runs', color: muted, font: tickFont } },
                q: { position: 'right', min: 0, max: 100, border: { display: false }, grid: { display: false },
                     ticks: { color: muted, font: tickFont, callback: (v) => `${v}%` } }
            }
        }
    });
}

window.refreshDashboard = function() {
    loadDashboardStats();
    window.loadSystemStatus();
};

// ---------- Run details: everything the run recorded ----------

function listHtml(items, empty) {
    return items && items.length
        ? `<ul class="detail-list">${items.map(i => `<li>${escapeHtml(i)}</li>`).join('')}</ul>`
        : `<p class="text-secondary sheet-note">${empty}</p>`;
}

window.openRunDetails = async function(batchId, initialTab) {
    window.openSheet('Run details', batchId, sheetLoading('Loading the run...'), true);
    let d;
    try {
        d = await fetchJson(`/api/v1/history/${encodeURIComponent(batchId)}/details`);
    } catch (e) {
        setSheetBody(`<p class="sheet-error"><i class="fa-solid fa-circle-exclamation"></i> ${escapeHtml(e.message)}</p>`);
        return;
    }
    const run = d.run;
    document.getElementById('sheet-title').textContent = run.filename || batchId;
    document.getElementById('sheet-subtitle').textContent =
        `${batchId}${run.started_at ? ' · started ' + fmtDateTime(run.started_at) : ''}${d.dataset_type && d.dataset_type !== 'dataset' ? ' · ' + d.dataset_type + ' data' : ''}`;

    const qBefore = run.quality_before, qAfter = run.quality_after ?? d.quality_score;
    const chips = `
        <div class="stat-chips">
            <div class="stat-chip"><span>Status</span><strong>${statusBadge(run.status)}</strong></div>
            <div class="stat-chip"><span>Rows in</span><strong>${fmtNumber(run.rows)}</strong></div>
            <div class="stat-chip"><span>Loaded</span><strong class="text-green">${fmtNumber(run.rows_loaded)}</strong></div>
            <div class="stat-chip"><span>Rejected</span><strong class="${d.rejected.count ? 'text-red' : ''}">${fmtNumber(d.rejected.count)}</strong></div>
            <div class="stat-chip"><span>Quality</span><strong>${qBefore != null ? `${fmtNumber(qBefore)}% &rarr; ` : ''}${qAfter != null ? fmtNumber(qAfter) + '%' : '-'}</strong></div>
            <div class="stat-chip"><span>Runtime</span><strong>${run.execution_time != null ? run.execution_time.toFixed(1) + 's' : '-'}</strong></div>
        </div>`;

    const review = run.review && run.review.status === 'open' ? `
        <button class="review-banner ${run.review.kind === 'not_processed' ? 'critical' : ''}" onclick="openReviewFor('${batchId}')">
            <i class="fa-solid fa-user-shield"></i>
            <span><strong>${run.review.kind === 'not_processed' ? 'This file was not processed' : 'This run needs a human decision'}</strong>
            ${plural(run.review.issues, 'problem')} found by the Review Agent. Open ${run.review.issues === 1 ? 'it' : 'them'} in Human Review.</span>
            <i class="fa-solid fa-chevron-right"></i>
        </button>` : '';
    const actions = `${review}
        <div class="detail-actions">
            ${run.reports && run.reports.pdf ? `<button class="btn-refresh-table" onclick="downloadReport('${batchId}', 'pdf')"><i class="fa-solid fa-file-pdf"></i> PDF report</button>` : ''}
            ${run.reports && run.reports.docx ? `<button class="btn-refresh-table" onclick="downloadReport('${batchId}', 'docx')"><i class="fa-solid fa-file-word"></i> Word report</button>` : ''}
            ${run.clean_file ? `<button class="btn-refresh-table" onclick="downloadNodeData(${jsArg(run.clean_file)})"><i class="fa-solid fa-broom"></i> Cleaned data</button>` : ''}
            ${run.clean_file || run.raw_file ? `<button class="btn-refresh-table" onclick="previewRun('${batchId}')"><i class="fa-solid fa-table"></i> Preview data</button>` : ''}
            <button class="btn-refresh-table" onclick="closeSheet(); openRunLog('${batchId}')"><i class="fa-solid fa-terminal"></i> Process log</button>
            <button class="btn-refresh-table" onclick="closeSheet(); selectBatchDetail('${batchId}')"><i class="fa-solid fa-diagram-project"></i> Open in pipeline</button>
        </div>`;

    if (!d.has_report) {
        const why = run.status === 'Running'
            ? 'The run is still in progress; details appear when its report is written.'
            : 'This run did not reach the reporting stage, so there are no details beyond the status above.';
        // A run stopped by a data contract still shows which rules it broke
        const contractBlock = d.contracts && d.contracts.results && d.contracts.results.length
            ? `<section class="detail-watch"><h4><i class="fa-solid fa-file-signature"></i> Data contract</h4>${contractResultsHtml(d.contracts)}</section>` : '';
        setSheetBody(`${chips}${run.error ? `<p class="sheet-error detail-error"><i class="fa-solid fa-circle-exclamation"></i> ${escapeHtml(run.error)}</p>` : ''}
            ${contractBlock || `<div class="sheet-empty"><i class="fa-solid fa-hourglass-half"></i><p>${why}</p></div>`}${actions}`);
        return;
    }

    // Overview: summary, missing values before cleaning, insights, recommendations, storage decision
    const missing = Object.entries(d.missing_values || {}).filter(([, n]) => n > 0).sort((a, b) => b[1] - a[1]);
    const maxMissing = Math.max(1, ...missing.map(([, n]) => n));
    const missingHtml = missing.length ? missing.map(([col, n]) => `
        <div class="bar-row">
            <span class="bar-label" title="${escapeHtml(col)}">${escapeHtml(col)}</span>
            <span class="bar-track"><span class="bar-fill" style="width:${(n / maxMissing) * 100}%"></span></span>
            <span class="bar-value">${fmtNumber(n)}</span>
        </div>`).join('') : '<p class="text-secondary sheet-note">No missing values in the source file.</p>';
    const watchIcons = { 'Sensitive data': 'fa-user-lock', 'Schema drift': 'fa-table-columns', 'Volume': 'fa-chart-column' };
    const watch = (d.observations || []).length ? `
        <section class="detail-watch">
            <h4><i class="fa-solid fa-binoculars"></i> What arrived</h4>
            <ul class="watch-list">${d.observations.map(o => `
                <li class="watch-item sev-${escapeHtml(o.severity)}">
                    <i class="fa-solid ${watchIcons[o.category] || 'fa-circle-info'}" title="${escapeHtml(o.category)}"></i>
                    <div><strong>${escapeHtml(o.title)}</strong><span class="text-secondary">${escapeHtml(o.problem)}</span></div>
                    <span class="sev-tag ${escapeHtml(o.severity)}">${escapeHtml(o.severity)}</span>
                </li>`).join('')}
            </ul>
        </section>` : '';
    const overview = `
        ${d.summary ? `<p class="detail-summary">${escapeHtml(d.summary)}</p>` : ''}
        ${anomaliesHtml(d.observability)}
        ${watch}
        <div class="detail-grid">
            <section>
                <h4><i class="fa-solid fa-droplet-slash"></i> Missing values in the source</h4>
                ${missingHtml}
                ${d.duplicate_rows ? `<p class="text-secondary sheet-note">${plural(d.duplicate_rows, 'duplicate row')} found.</p>` : ''}
            </section>
            <section>
                <h4><i class="fa-solid fa-lightbulb"></i> Insights</h4>
                ${listHtml(d.insights, 'No insights recorded.')}
                <h4><i class="fa-solid fa-list-check"></i> Recommendations</h4>
                ${listHtml(d.recommendations, 'No recommendations.')}
                ${d.storage.format ? `<h4><i class="fa-solid fa-database"></i> Stored as ${escapeHtml(d.storage.format)}</h4><p class="text-secondary detail-small">${escapeHtml(d.storage.reason || '')}</p>` : ''}
            </section>
        </div>`;

    const changes = d.transformations.length ? `
        <div class="table-scroll sheet-table">
            <table class="data-table compact wrap">
                <thead><tr><th>Column</th><th>Before</th><th>After</th><th>What was done</th></tr></thead>
                <tbody>${d.transformations.map(t => `
                    <tr><td><strong>${escapeHtml(t.column_name)}</strong></td><td class="text-secondary">${escapeHtml(t.old_value)}</td>
                        <td>${escapeHtml(t.new_value)}</td><td>${escapeHtml(t.reason)}</td></tr>`).join('')}
                </tbody>
            </table>
        </div>` : '<p class="text-secondary sheet-note">The data needed no changes.</p>';

    const sampleCols = [...new Set(d.rejected.sample.flatMap(r => Object.keys(r.record || {})))].slice(0, 8);
    const rejectedRows = d.rejected.sample.map(r => {
        const cells = sampleCols.map(c => {
            const v = (r.record || {})[c];
            return `<td>${v == null || v === '' ? '<span class="null-cell">empty</span>' : escapeHtml(v)}</td>`;
        }).join('');
        return `<tr><td>${r.row_number ?? '-'}</td><td class="text-red">${escapeHtml(r.reason)}</td>${cells}</tr>`;
    }).join('');
    const rejected = d.rejected.count ? `
        <div class="reason-chips">${d.rejected.reasons.map(r => `<span class="reason-chip"><strong>${fmtNumber(r.rows)}</strong> ${escapeHtml(r.reason)}</span>`).join('')}</div>
        <div class="detail-actions">
            <button class="btn-refresh-table" onclick="downloadRejectedRows('${batchId}')"><i class="fa-solid fa-file-csv"></i> Download all ${fmtNumber(d.rejected.count)} rejected rows</button>
            ${d.rejected.count > d.rejected.sample.length ? `<span class="text-secondary">Showing the first ${d.rejected.sample.length}</span>` : ''}
        </div>
        <div class="table-scroll sheet-table">
            <table class="data-table compact">
                <thead><tr><th>Row</th><th>Reason</th>${sampleCols.map(c => `<th>${escapeHtml(c)}</th>`).join('')}</tr></thead>
                <tbody>${rejectedRows}</tbody>
            </table>
        </div>` : '<div class="sheet-empty"><i class="fa-solid fa-circle-check"></i><p>Every row passed validation.</p></div>';

    const causes = d.root_causes.length ? d.root_causes.map(c => `
        <div class="cause-card">
            <div class="cause-head"><strong>${escapeHtml(c.issue)}</strong>${c.confidence != null ? `<span class="schedule-chip">${fmtNumber(c.confidence)}% confidence</span>` : ''}</div>
            <dl>
                <dt>Root cause</dt><dd>${escapeHtml(c.root_cause)}</dd>
                <dt>Business impact</dt><dd>${escapeHtml(c.business_impact)}</dd>
                <dt>Technical impact</dt><dd>${escapeHtml(c.technical_impact)}</dd>
                <dt>Recommendation</dt><dd>${escapeHtml(c.recommendation)}</dd>
            </dl>
        </div>`).join('') : '<div class="sheet-empty"><i class="fa-solid fa-circle-check"></i><p>No issues needed a root-cause analysis.</p></div>';

    const cs = (d.contracts && d.contracts.summary) || {};
    const contractIssues = (cs.warned || 0) + (cs.dropped || 0) + (cs.failed || 0);
    const repairCounts = (d.repairs && d.repairs.counts) || {};
    const cdcSummary = (d.cdc && d.cdc.summary) || {};
    const cdcChanged = (cdcSummary.inserted || 0) + (cdcSummary.updated || 0);
    const tab = (name, label, count) =>
        `<button class="segmented-btn ${name === 'overview' ? 'active' : ''}" data-sheet-tab="${name}" role="tab">${label}${count ? ` <span class="tab-count">${count}</span>` : ''}</button>`;
    setSheetBody(`
        ${chips}
        ${actions}
        <div class="segmented sheet-tabs" role="tablist">
            ${tab('overview', 'Overview')}${tab('changes', 'Changes', d.transformations.length)}${tab('rejected', 'Rejected rows', d.rejected.count)}${tab('causes', 'Root causes', d.root_causes.length)}${tab('repairs', 'Repairs', repairCounts.active)}${tab('contracts', 'Contracts', contractIssues)}${tab('cdc', 'Load diff', cdcChanged)}${tab('drift', 'Drift')}${tab('lineage', 'Lineage')}
        </div>
        <div data-sheet-pane="overview">${overview}</div>
        <div data-sheet-pane="changes" hidden>${changes}</div>
        <div data-sheet-pane="rejected" hidden>${rejected}</div>
        <div data-sheet-pane="causes" hidden>${causes}</div>
        <div data-sheet-pane="repairs" class="repairs-pane" data-batch="${escapeHtml(batchId)}" hidden></div>
        <div data-sheet-pane="contracts" hidden>${contractResultsHtml(d.contracts)}</div>
        <div data-sheet-pane="cdc" hidden>${window.cdcPaneHtml ? window.cdcPaneHtml(d.cdc) : ''}</div>
        <div data-sheet-pane="drift" class="drift-pane" data-batch="${escapeHtml(batchId)}" hidden></div>
        <div data-sheet-pane="lineage" class="lineage-pane" data-batch="${escapeHtml(batchId)}" hidden></div>`);
    if (initialTab) document.querySelector(`#sheet-body [data-sheet-tab="${initialTab}"]`)?.click();
};

window.downloadRejectedRows = function(batchId) {
    const link = document.createElement('a');
    link.href = withAuthToken(`/api/v1/history/${encodeURIComponent(batchId)}/rejected.csv`);
    link.download = `${batchId}_rejected_rows.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
};

// ---------- Keyboard shortcuts ----------

window.openShortcuts = function() {
    const rows = [
        ['Ctrl + K', null, 'Search pages, actions and runs'],
        ['?', null, 'Show this list'],
        ['G', 'D', 'Go to Dashboard'],
        ['G', 'P', 'Go to Pipeline'],
        ['G', 'H', 'Go to History'],
        ['G', 'S', 'Go to Schedules'],
        ['G', 'R', 'Go to Human Review'],
        ['G', 'Q', 'Go to Data Quality'],
        ['G', 'M', 'Go to ML Models'],
        ['N', null, 'New pipeline run (pick files)'],
        ['T', null, 'Toggle light / dark theme'],
        ['Esc', null, 'Close dialogs and panels']
    ];
    window.openSheet('Keyboard shortcuts', 'Available anywhere outside text fields', `
        <div class="shortcut-list">${rows.map(([a, b, label]) => `
            <div class="shortcut-row"><span>${label}</span><span><kbd>${a}</kbd>${b ? ` <span class="text-secondary">then</span> <kbd>${b}</kbd>` : ''}</span></div>`).join('')}
        </div>`);
};

// ---------- wiring ----------

document.addEventListener('DOMContentLoaded', () => {
    const overlay = document.getElementById('sheet-overlay');
    overlay?.addEventListener('mousedown', (e) => { if (e.target === overlay) window.closeSheet(); });
    document.getElementById('btn-sheet-close')?.addEventListener('click', () => window.closeSheet());

    // Tabs inside the dialog (preview: profile / rows)
    document.getElementById('sheet-body')?.addEventListener('click', (e) => {
        const tab = e.target.closest('[data-sheet-tab]');
        if (!tab) return;
        const name = tab.getAttribute('data-sheet-tab');
        tab.parentElement.querySelectorAll('[data-sheet-tab]').forEach(t => t.classList.toggle('active', t === tab));
        document.querySelectorAll('#sheet-body [data-sheet-pane]').forEach(p => { p.hidden = p.getAttribute('data-sheet-pane') !== name; });
        if (name === 'lineage') {
            const pane = document.querySelector('#sheet-body [data-sheet-pane="lineage"]');
            if (pane && window.loadLineagePane) window.loadLineagePane(pane.dataset.batch, pane);
        }
        if (name === 'drift') {
            const pane = document.querySelector('#sheet-body [data-sheet-pane="drift"]');
            if (pane && window.loadDriftPane) window.loadDriftPane(pane.dataset.batch, pane);
        }
        if (name === 'repairs') {
            const pane = document.querySelector('#sheet-body [data-sheet-pane="repairs"]');
            if (pane && window.loadRepairsPane) window.loadRepairsPane(pane.dataset.batch, pane);
        }
    });

    document.querySelectorAll('[data-chart-range]').forEach(btn => {
        btn.addEventListener('click', () => {
            insightState.chartRange = btn.getAttribute('data-chart-range');
            document.querySelectorAll('[data-chart-range]').forEach(b => {
                b.classList.toggle('active', b === btn);
                b.setAttribute('aria-selected', b === btn ? 'true' : 'false');
            });
            window.renderDashboardChart();
        });
    });

    document.getElementById('btn-system-check')?.addEventListener('click', () => window.loadSystemStatus(true));
});
