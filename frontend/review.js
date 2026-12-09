// Human Review: only the files whose problems change what the data says (the Review Agent sends a
// file here when it finds a critical or high problem). The page lists those files and offers two
// things: accept the AI's hints (the fixes are applied and the file is processed and cleaned), or fix the
// data by hand and process it. Several files can be ticked and handled together.

const reviewState = {
    items: [],
    selected: new Set(), // batch ids ticked for a bulk action
    search: '',
    busy: false,
    highlight: null // batch id to scroll to after loading
};

const REVIEW_SEVERITY_LABELS = { critical: 'Critical', high: 'High', medium: 'Medium' };

function reviewKindPill(item) {
    if (item.status === 'resolved') return '<span class="review-pill resolved"><i class="fa-solid fa-circle-check"></i> Resolved</span>';
    if (item.status === 'dismissed') return '<span class="review-pill dismissed"><i class="fa-solid fa-eye-slash"></i> Dismissed</span>';
    return item.kind === 'not_processed'
        ? '<span class="review-pill critical"><i class="fa-solid fa-circle-xmark"></i> Not processed</span>'
        : '<span class="review-pill high"><i class="fa-solid fa-user-pen"></i> Needs decision</span>';
}

// The problems that made the file crucial, or every problem when none is critical or high; problems
// already accepted for an earlier upload of the file are left to the process log
function crucialIssues(item) {
    const crucial = item.issues.filter(i => (i.severity === 'critical' || i.severity === 'high') && !i.accepted_before);
    return crucial.length ? crucial : item.issues;
}

function reviewCardHtml(item) {
    const id = escapeHtml(item.batch_id);
    const running = item.run_status === 'Running';
    const issues = crucialIssues(item);
    const hints = item.hints || [];
    const fixable = item.issues.filter(i => (i.fixes || []).length).length;
    return `
        <article class="review-card kind-${escapeHtml(item.kind)} ${reviewState.highlight === item.batch_id ? 'is-highlighted' : ''} ${reviewState.selected.has(item.batch_id) ? 'is-selected' : ''}" data-review-card="${id}">
            <header class="review-card-head">
                <div class="review-card-title">
                    <div class="review-card-name">
                        <input type="checkbox" class="review-select" data-review-select="${id}" ${reviewState.selected.has(item.batch_id) ? 'checked' : ''} ${running ? 'disabled' : ''} aria-label="Select ${escapeHtml(item.filename || item.batch_id)}">
                        ${reviewKindPill(item)}
                        <strong class="run-name">${escapeHtml(item.filename || item.batch_id)}</strong>
                    </div>
                    <div class="review-card-meta text-secondary">
                        <span>${plural(issues.length, 'crucial problem')}${hints.length ? ` &middot; ${plural(hints.length, 'AI hint')}` : (fixable ? ` &middot; ${fixable} with AI fixes` : '')}</span>
                        <span title="${fmtDateTime(item.flagged_at)}">Flagged ${fmtShortDateTime(item.flagged_at)}</span>
                        ${item.edits.length ? `<span><i class="fa-solid fa-pen-to-square"></i> Fixed ${item.edits.length === 1 ? 'once' : `${item.edits.length} times`}</span>` : ''}
                    </div>
                </div>
                <div class="review-card-actions">
                    ${running ? '<span class="review-pill high"><i class="fa-solid fa-spinner fa-spin"></i> Processing</span>' : `
                        ${item.editable ? `<button class="btn-refresh review-fix-btn" onclick="openDataEditor('${id}')" title="Look at the data and choose the fixes yourself"><i class="fa-solid fa-wand-magic-sparkles"></i> Fix data</button>` : ''}
                        ${item.editable && item.raw_file && hints.length ? `<button class="btn-primary-glow review-accept-btn" onclick="acceptHintsAndProcess(['${id}'])" title="Apply the AI's hints, then run the pipeline so the file is cleaned"><i class="fa-solid fa-lightbulb"></i> Accept hints &amp; process</button>` : ''}
                        ${item.raw_file ? `<button class="${hints.length && item.editable ? 'btn-refresh' : 'btn-primary-glow'} review-process-btn" onclick="processReviewItem('${id}')" title="Run the pipeline on this file as it is and close its review"><i class="fa-solid fa-play"></i> Process file</button>` : ''}`}
                </div>
            </header>
            <ul class="review-crucial">${issues.map(i => `<li><span class="sev-tag ${escapeHtml(i.severity)}">${REVIEW_SEVERITY_LABELS[i.severity] || escapeHtml(i.severity)}</span> ${escapeHtml(i.title)}</li>`).join('')}</ul>
            ${hints.length ? `<ul class="review-hints">${hints.map(h => `<li title="${escapeHtml(h.issue || '')}"><i class="fa-solid fa-lightbulb"></i> ${escapeHtml(h.label)}</li>`).join('')}</ul>` : ''}
        </article>`;
}

function filteredReviewItems() {
    const q = reviewState.search.trim().toLowerCase();
    return q ? reviewState.items.filter(i => (i.filename || i.batch_id).toLowerCase().includes(q)
        || i.issues.some(x => (x.title || '').toLowerCase().includes(q))) : reviewState.items;
}

// Select all, search, and the bulk actions for the ticked files
function renderReviewToolbar() {
    const bar = document.getElementById('review-toolbar');
    if (!bar) return;
    const ids = new Set(reviewState.items.map(i => i.batch_id));
    for (const id of [...reviewState.selected]) if (!ids.has(id)) reviewState.selected.delete(id);
    bar.hidden = !reviewState.items.length;
    const shown = filteredReviewItems().filter(i => i.run_status !== 'Running');
    const n = reviewState.selected.size;
    const all = bar.querySelector('#review-select-all');
    all.checked = shown.length > 0 && shown.every(i => reviewState.selected.has(i.batch_id));
    all.indeterminate = n > 0 && !all.checked;
    bar.querySelector('#review-selected-count').textContent = n ? `${n} selected` : `${plural(reviewState.items.length, 'file')}`;
    for (const btn of bar.querySelectorAll('[data-bulk]')) btn.disabled = !n || reviewState.busy;
}

function renderReviewList() {
    const list = document.getElementById('review-list');
    if (!list) return;
    renderReviewToolbar();
    if (!reviewState.items.length) {
        list.innerHTML = '<div class="dash-panel sheet-empty"><i class="fa-solid fa-circle-check"></i><p>No crucial files right now. Every processed file is fine as it is.</p></div>';
        return;
    }
    const items = filteredReviewItems();
    list.innerHTML = items.length ? items.map(reviewCardHtml).join('')
        : '<p class="text-secondary">No file matches your search.</p>';
    if (reviewState.highlight) {
        list.querySelector(`[data-review-card="${CSS.escape(reviewState.highlight)}"]`)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        reviewState.highlight = null;
    }
}

function updateReviewBadges(counts, items) {
    // Sidebar: review items that arrived since the page was last opened; the dashboard panel keeps the full count
    if (items) window.setNavBadge('nav-review', items.map(i => i.batch_id), { critical: counts.not_processed > 0 });
    for (const id of ['dash-review-count']) {
        const el = document.getElementById(id);
        if (!el) continue;
        el.hidden = !counts.open;
        el.textContent = counts.open > 99 ? '99+' : counts.open;
        el.classList.toggle('critical', counts.not_processed > 0);
        el.title = `${plural(counts.open, 'file')} waiting for review`;
    }
}

window.loadReviewView = async function() {
    const list = document.getElementById('review-list');
    try {
        const data = await fetchJson('/api/v1/review?status=open');
        reviewState.items = data.items;
        updateReviewBadges(data.counts, data.items);
        renderReviewList();
    } catch (e) {
        if (list) list.innerHTML = `<p class="text-red">Failed to load the review queue: ${escapeHtml(e.message)}</p>`;
    }
};

// Dashboard panel: the most urgent open items, plus the sidebar badge
window.loadDashboardReview = async function() {
    if (!getAuthToken()) return;
    let data;
    try {
        data = await fetchJson('/api/v1/review?status=open');
    } catch (e) {
        return;
    }
    updateReviewBadges(data.counts, data.items);
    const list = document.getElementById('dash-review-list');
    if (!list) return;
    if (!data.items.length) {
        list.innerHTML = '<div class="review-mini-empty"><i class="fa-solid fa-circle-check"></i> All clear: no file needs a human decision.</div>';
        return;
    }
    const rank = { critical: 0, high: 1, medium: 2 };
    const top = [...data.items].sort((a, b) => (rank[a.severity] ?? 9) - (rank[b.severity] ?? 9)).slice(0, 5);
    list.innerHTML = top.map(item => `
        <button class="review-mini-row" onclick="openReviewFor('${escapeHtml(item.batch_id)}')">
            ${reviewKindPill(item)}
            <span class="review-mini-name">${escapeHtml(item.filename || item.batch_id)}</span>
            <span class="review-mini-issue text-secondary">${escapeHtml(item.issues[0]?.title || '')}${item.issue_count > 1 ? ` <strong>+${item.issue_count - 1} more</strong>` : ''}</span>
            <i class="fa-solid fa-chevron-right"></i>
        </button>`).join('') +
        (data.items.length > top.length ? `<button class="link-btn review-mini-more" data-quick-review>View all ${data.items.length} files</button>` : '');
    list.querySelector('[data-quick-review]')?.addEventListener('click', () => window.activateView('review-view'));
};

window.openReviewFor = function(batchId) {
    window.closeSheet && window.closeSheet();
    reviewState.highlight = batchId;
    window.activateView('review-view');
};

// Runs the pipeline on the file as the reviewer approved it; the run closes its review unless it fails
window.processReviewItem = function(batchId) {
    const item = reviewState.items.find(i => i.batch_id === batchId) || (editorState.item?.batch_id === batchId ? editorState.item : null);
    if (!item || !item.raw_file) return;
    enqueueJob({ kind: 'rerun', rawFile: item.raw_file, batchId: item.batch_id, label: item.filename, reviewed: true, focusOnStart: true });
    showToast('info', `Processing ${item.filename}. It leaves Human Review when the run finishes.`);
    window.activateView('pipeline-monitor-page');
};

// Accepts the AI's hints for each file (the fixes are applied to the uploaded file) and processes it,
// so the pipeline cleans the fixed file; each run closes its review when it finishes
window.acceptHintsAndProcess = async function(batchIds) {
    if (reviewState.busy) return;
    const items = batchIds.map(id => reviewState.items.find(i => i.batch_id === id)
        || (editorState.item?.batch_id === id ? editorState.item : null)).filter(i => i && i.raw_file && i.run_status !== 'Running');
    if (!items.length) return;
    reviewState.busy = true;
    renderReviewToolbar();
    let queued = 0;
    const failed = [];
    for (const item of items) {
        try {
            if ((item.hints || []).length && item.editable) {
                const res = await fetchJson(`/api/v1/review/${encodeURIComponent(item.batch_id)}/accept-hints`, { method: 'POST' });
                if (res.skipped.length) showToast('info', `${item.filename}: ${plural(res.skipped.length, 'hint')} no longer applied.`);
            }
            enqueueJob({ kind: 'rerun', rawFile: item.raw_file, batchId: item.batch_id, label: item.filename, reviewed: true, focusOnStart: items.length === 1 });
            item.run_status = 'Running';
            reviewState.selected.delete(item.batch_id);
            queued++;
        } catch (e) {
            failed.push(`${item.filename}: ${e.message}`);
        }
    }
    reviewState.busy = false;
    renderReviewList();
    if (failed.length) showToast('error', failed.join(' '));
    if (queued) {
        showToast('success', queued === 1
            ? `Hints accepted. Processing ${items[0].filename}; it leaves Human Review when the run finishes.`
            : `Hints accepted for ${queued} files. They are being processed and leave Human Review when their runs finish.`);
        window.activateView('pipeline-monitor-page');
    }
};

// Processes the ticked files as they are, without applying the hints
function processSelectedReviewItems() {
    const items = reviewState.items.filter(i => reviewState.selected.has(i.batch_id) && i.raw_file && i.run_status !== 'Running');
    if (!items.length) return;
    for (const item of items) {
        enqueueJob({ kind: 'rerun', rawFile: item.raw_file, batchId: item.batch_id, label: item.filename, reviewed: true });
        reviewState.selected.delete(item.batch_id);
    }
    showToast('info', `Processing ${plural(items.length, 'file')}. Each leaves Human Review when its run finishes.`);
    window.activateView('pipeline-monitor-page');
}

// Accepts the ticked files' data as it is: they leave the queue without being processed again
async function dismissSelectedReviewItems() {
    const ids = [...reviewState.selected];
    if (!ids.length || !confirmAction(`Accept ${plural(ids.length, 'file')} as ${ids.length === 1 ? 'it is' : 'they are'} and remove ${ids.length === 1 ? 'it' : 'them'} from Human Review?`)) return;
    reviewState.busy = true;
    renderReviewToolbar();
    const results = await Promise.allSettled(ids.map(id => fetchJson(`/api/v1/review/${encodeURIComponent(id)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'dismiss' })
    })));
    reviewState.busy = false;
    reviewState.selected.clear();
    const failed = results.filter(r => r.status === 'rejected').length;
    showToast(failed ? 'error' : 'success', failed ? `${plural(failed, 'file')} could not be dismissed.` : `${plural(ids.length, 'file')} accepted as ${ids.length === 1 ? 'it is' : 'they are'}.`);
    window.loadReviewView();
}

document.addEventListener('DOMContentLoaded', () => {
    const list = document.getElementById('review-list');
    list?.addEventListener('change', (e) => {
        const box = e.target.closest('[data-review-select]');
        if (!box) return;
        const id = box.dataset.reviewSelect;
        if (box.checked) reviewState.selected.add(id); else reviewState.selected.delete(id);
        box.closest('.review-card')?.classList.toggle('is-selected', box.checked);
        renderReviewToolbar();
    });
    const bar = document.getElementById('review-toolbar');
    if (bar) {
        bar.querySelector('#review-select-all').addEventListener('change', (e) => {
            for (const item of filteredReviewItems()) {
                if (item.run_status === 'Running') continue;
                if (e.target.checked) reviewState.selected.add(item.batch_id); else reviewState.selected.delete(item.batch_id);
            }
            renderReviewList();
        });
        bar.querySelector('#review-search').addEventListener('input', (e) => {
            reviewState.search = e.target.value;
            renderReviewList();
        });
        bar.querySelector('[data-bulk="accept"]').addEventListener('click', () => window.acceptHintsAndProcess([...reviewState.selected]));
        bar.querySelector('[data-bulk="process"]').addEventListener('click', processSelectedReviewItems);
        bar.querySelector('[data-bulk="dismiss"]').addEventListener('click', dismissSelectedReviewItems);
    }

    window.addEventListener('controlai_login_success', () => window.loadDashboardReview());
    window.loadDashboardReview();
    setInterval(() => window.loadDashboardReview(), 60000);
});
