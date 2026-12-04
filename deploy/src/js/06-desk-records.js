function showDeskNotice(message) {
  if (deskNotice.textContent !== message) deskNotice.textContent = message;
  deskNotice.hidden = !message;
}

let frontierKeys = null;

function renderDesk(desk) {
  renderRankings(desk?.rankings, desk?.agent_rankings);
  document.getElementById('frontier-events')?.classList.remove('is-loading');
  if (!desk) {
    showDeskNotice(lastDesk === null ? strings.deskUnavailable : strings.stale);
    if (lastDesk === null) {
      deskActivity.replaceChildren();
    }
    return;
  }
  showDeskNotice('');
  const snapshot = JSON.stringify(desk);
  if (lastDesk === snapshot) return;
  lastDesk = snapshot;
  setLive(document.getElementById('desk-active'), desk.active.toLocaleString(locale));
  setLive(document.getElementById('live-hero'), desk.active.toLocaleString(locale));
  setLive(document.getElementById('hero-sessions'), desk.sessions.toLocaleString(locale));
  document.documentElement.classList.toggle('is-live', desk.active > 0);
  const frontier = document.getElementById('frontier-events');
  const seenFrontier = frontierKeys;
  frontierKeys = new Set();
  frontier.replaceChildren(...desk.activities.slice(0, 2).map(activity => {
    const item = element('div', undefined, 'frontier-entry');
    const key = activity.at + '/' + activity.kind + '/' + activity.lemma_id;
    frontierKeys.add(key);
    if (seenFrontier && !seenFrontier.has(key) && motionOK()) item.classList.add('is-new');
    item.append(element('small', eventTime.format(new Date(activity.at * 1000))),
      element('strong', strings.activities[activity.kind] || strings.event),
      element('code', activity.lemma_id));
    return item;
  }));
  if (!desk.activities.length) frontier.textContent = strings.noActivity;
  setLive(document.getElementById('desk-sessions'), desk.sessions.toLocaleString(locale));
  activityItems = desk.activities;
  renderActivityPage();
}

function bindPageInput(input, getCurrent, getTotal, onJump) {
  if (!input) return;
  const commit = () => {
    const raw = input.value.trim();
    const total = Math.max(1, getTotal());
    const parsed = Number.parseInt(raw, 10);
    if (!Number.isFinite(parsed) || !/^[0-9]+$/.test(raw)) {
      input.value = String(getCurrent());
      return;
    }
    const target = Math.max(1, Math.min(total, parsed));
    input.value = String(target);
    if (target !== getCurrent()) onJump(target);
  };
  input.addEventListener('focus', () => input.select());
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      commit();
      input.blur();
    } else if (event.key === 'Escape') {
      input.value = String(getCurrent());
      input.blur();
    }
  });
  input.addEventListener('blur', commit);
}

const activityPageSize = 9;
const activityFirst = document.getElementById('activity-first');
const activityPrev = document.getElementById('activity-prev');
const activityNext = document.getElementById('activity-next');
const activityLast = document.getElementById('activity-last');
const activityInput = document.getElementById('activity-input');
const activityTotal = document.getElementById('activity-total');
const activityPageLabel = document.getElementById('activity-page');
let activityItems = [];
let activityPage = 0;

function activityTotalPages() {
  return Math.max(1, Math.ceil(activityItems.length / activityPageSize));
}

function renderActivityPage() {
  const totalPages = activityTotalPages();
  if (activityPage >= totalPages) activityPage = totalPages - 1;
  const start = activityPage * activityPageSize;
  const slice = activityItems.slice(start, start + activityPageSize);
  deskActivity.replaceChildren(...(slice.length
    ? slice.map(renderActivity) : [element('li', strings.noActivity, 'empty-state')]));
  const current = activityPage + 1;
  if (activityFirst) activityFirst.disabled = current <= 1;
  if (activityPrev) activityPrev.disabled = current <= 1;
  if (activityNext) activityNext.disabled = current >= totalPages;
  if (activityLast) activityLast.disabled = current >= totalPages;
  if (activityInput) {
    activityInput.value = String(current);
    activityInput.disabled = totalPages <= 1;
  }
  if (activityTotal) activityTotal.textContent = String(totalPages);
  if (activityPageLabel) {
    activityPageLabel.textContent = lang === 'zh'
      ? '第 ' + current + ' / ' + totalPages + ' 页'
      : 'Page ' + current + ' of ' + totalPages;
  }
}

function goActivityPage(targetPage) {
  const totalPages = activityTotalPages();
  const clamped = Math.max(1, Math.min(totalPages, targetPage));
  activityPage = clamped - 1;
  renderActivityPage();
}

if (activityFirst) activityFirst.addEventListener('click', () => goActivityPage(1));
if (activityPrev) activityPrev.addEventListener('click', () => goActivityPage(activityPage));
if (activityNext) activityNext.addEventListener('click', () => goActivityPage(activityPage + 2));
if (activityLast) activityLast.addEventListener('click', () => goActivityPage(activityTotalPages()));
bindPageInput(activityInput, () => activityPage + 1, activityTotalPages, goActivityPage);

function renderResults(results) {
  const snapshot = JSON.stringify(results);
  if (lastResults === snapshot) return;
  lastResults = snapshot;
  const expanded = new Set(Array.from(
    verificationLog.querySelectorAll('details[open]'), details => details.parentElement.dataset.run
  ));
  const entries = results.map(run => {
    const entry = renderLogEntry(run);
    if (expanded.has(entry.dataset.run)) {
      const manifest = entry.querySelector('details');
      if (manifest) manifest.open = true;
    }
    return entry;
  });
  verificationLog.replaceChildren(...(entries.length ? entries : [element('p', strings.noRecords, 'empty-state')]));
}

// Display 5 records per UI page so the right card naturally matches the left card's height.
const recordPageSize = 5;
const recordFirst = document.getElementById('record-first');
const recordPrev = document.getElementById('record-prev');
const recordNext = document.getElementById('record-next');
const recordLast = document.getElementById('record-last');
const recordInput = document.getElementById('record-input');
const recordTotal = document.getElementById('record-total');
const recordRetry = document.getElementById('record-retry');
const recordStatus = document.getElementById('record-status');
const recordPage = document.getElementById('record-page');
let currentRecordPage = 1;
let totalRecordPages = 1;
let recordLoaded = false;
let recordPending = false;
let recordVisible = false;
let retryRecordPage = 1;
let latestRecordKey = '';
let displayedHead = null;

function syncRecordControls() {
  const locked = recordPending || !recordLoaded;
  if (recordFirst) recordFirst.disabled = locked || currentRecordPage <= 1;
  if (recordPrev) recordPrev.disabled = locked || currentRecordPage <= 1;
  if (recordNext) recordNext.disabled = locked || currentRecordPage >= totalRecordPages;
  if (recordLast) recordLast.disabled = locked || currentRecordPage >= totalRecordPages;
  if (recordInput) {
    recordInput.value = String(currentRecordPage);
    recordInput.disabled = locked || totalRecordPages <= 1;
  }
  if (recordTotal) recordTotal.textContent = String(totalRecordPages);
}

async function loadRecordPage(targetPage) {
  if (recordPending) return;
  const pageNum = Math.max(1, Math.floor(targetPage) || 1);
  const requestedHead = latestRecordKey;
  recordPending = true;
  syncRecordControls();
  if (recordRetry) recordRetry.hidden = true;
  if (recordStatus) recordStatus.hidden = true;
  try {
    const response = await fetch('api/records?view=summary&page=' + encodeURIComponent(String(pageNum)) + '&limit=' + recordPageSize,
      {signal: AbortSignal.timeout(15000)});
    if (!response.ok) throw new Error('Records unavailable');
    const data = await response.json();
    const results = Array.isArray(data.results) ? data.results : [];
    const total = Number.isInteger(data.total) ? data.total : results.length;
    totalRecordPages = Number.isInteger(data.pages) && data.pages > 0
      ? data.pages : Math.max(1, Math.ceil(total / recordPageSize));
    currentRecordPage = Number.isInteger(data.page) && data.page > 0
      ? Math.min(data.page, totalRecordPages) : Math.min(pageNum, totalRecordPages);
    recordLoaded = true;
    if (currentRecordPage === 1) displayedHead = requestedHead;
    renderResults(results);
    if (recordPage) {
      recordPage.textContent = lang === 'zh'
        ? '第 ' + currentRecordPage + ' / ' + totalRecordPages + ' 页'
        : 'Page ' + currentRecordPage + ' of ' + totalRecordPages;
    }
  } catch {
    retryRecordPage = pageNum;
    if (recordRetry) recordRetry.hidden = false;
    if (recordStatus) {
      recordStatus.textContent = strings.failure;
      recordStatus.hidden = false;
    }
  } finally {
    recordPending = false;
    syncRecordControls();
  }
}

if (recordFirst) recordFirst.addEventListener('click', () => loadRecordPage(1));
if (recordPrev) recordPrev.addEventListener('click', () => loadRecordPage(currentRecordPage - 1));
if (recordNext) recordNext.addEventListener('click', () => loadRecordPage(currentRecordPage + 1));
if (recordLast) recordLast.addEventListener('click', () => loadRecordPage(totalRecordPages));
if (recordRetry) recordRetry.addEventListener('click', () => loadRecordPage(retryRecordPage));
bindPageInput(recordInput, () => currentRecordPage, () => totalRecordPages, loadRecordPage);
new IntersectionObserver(([entry]) => {
  recordVisible = entry.isIntersecting;
  if (recordVisible && (!recordLoaded || (currentRecordPage === 1 && displayedHead !== latestRecordKey))) {
    loadRecordPage(1);
  }
}, {rootMargin: '200px'}).observe(verificationLog);

let lemmaSearchTimer;
const lemmaDisclosure = lemmaSearch.closest('details');
lemmaDisclosure?.addEventListener('toggle', () => {
  if (lemmaDisclosure.open && !lemmaListRequested) setPage(1);
});
lemmaSearch.addEventListener('focus', () => { if (!lemmaListRequested) setPage(1); });
lemmaSearch.addEventListener('input', () => {
  clearTimeout(lemmaSearchTimer);
  lemmaSearchTimer = setTimeout(() => setPage(1), 250);
});
lemmaState.addEventListener('change', () => setPage(1));

document.addEventListener('keydown', event => {
  if (event.key !== '/' || event.altKey || event.ctrlKey || event.metaKey ||
      lemmaDialog.open || lemmaSearch.disabled || event.target.closest('input, textarea, select, [contenteditable]')) return;
  event.preventDefault();
  lemmaSearch.focus();
});

const stageNews = document.getElementById('stage-news-dialog');
if (!topic && stageNews && typeof stageNews.showModal === 'function') {
  const seenKey = 'goldbach.stage-news.zhihu-hot-2026-12-03-top1';
  let seen = false;
  try { seen = localStorage.getItem(seenKey) === '1'; } catch {}
  stageNews.addEventListener('close', () => {
    try { localStorage.setItem(seenKey, '1'); } catch {}
  });
  stageNews.querySelector('a[href="#stage-results-news"]')?.addEventListener('click', () => {
    stageNews.close();
    document.getElementById('stage-results-news')?.focus({preventScroll: true});
  });
  stageNews.querySelector('[data-news-video], [data-news-link]')?.addEventListener('click', () => stageNews.close());
  const hasDeepLink = location.hash || new URLSearchParams(location.search).has('lemma');
  if (!seen && !hasDeepLink) stageNews.showModal();
}

const exponentPanel = document.getElementById('lpf-record');
const researchNews = document.getElementById('lpf-news');
if (researchNews && typeof researchNews.showModal === 'function') {
  const opener = document.getElementById('lpf-news-open');
  const seenKey = 'quadratic-primes.news.coe-2026-s41cw';
  opener.addEventListener('click', event => {
    event.preventDefault();
    researchNews.showModal();
  });
  researchNews.addEventListener('close', () => {
    try { localStorage.setItem(seenKey, '1'); } catch {}
    opener.focus({preventScroll: true});
  });
  let seen = false;
  try { seen = localStorage.getItem(seenKey) === '1'; } catch {}
  if (!seen) researchNews.showModal();
}

function renderExponent(record) {
  if (!exponentPanel) return;
  const current = document.getElementById('lpf-current');
  const notice = document.getElementById('lpf-notice');
  if (!record?.current) {
    notice.textContent = current.textContent === '—' ? strings.failure : strings.stale;
    return;
  }
  const zh = lang === 'zh';
  current.textContent = record.current.exponent;
  document.getElementById('lpf-target').textContent = record.target;
  document.getElementById('lpf-kind').textContent = record.current.kind === 'external_certificate'
    ? (zh ? '外部有限证书参数 · 无条件解析转移待核验' : 'External finite certificate · unconditional analytic transfer pending')
    : (zh ? '本站已核验的无条件大素因子界' : 'Unconditional large-prime-factor bound verified here');
  const verified = document.getElementById('lpf-verified');
  if (record.verified) {
    const label = (zh ? '本站 Lean 已通过 · α = ' : 'Site Lean proof · α = ') + record.verified.exponent;
    verified.replaceChildren(anchor(label + ' ↗', record.verified.source_url));
  } else {
    verified.textContent = zh ? '本站暂未通过无条件指数证明。' : 'No unconditional exponent proof has passed here yet.';
  }
  notice.textContent = '';
}

