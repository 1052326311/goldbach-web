const lemmaRows = document.getElementById('lemma-rows');
const lemmaSearch = document.getElementById('lemma-search');
const lemmaState = document.getElementById('lemma-state');
const verificationLog = document.getElementById('verification-log');
const deskNotice = document.getElementById('desk-notice');
const deskActivity = document.getElementById('desk-activity');
const rankingsList = document.getElementById('rankings-list');
const rankingsModes = Array.from(document.querySelectorAll('[data-ranking-mode]'));
const rankingsAnnouncement = document.getElementById('rankings-announcement');
const RANKINGS_BATCH = 12;
let rankingsData = null;
let rankingsSnapshot = null;
let rankingMode = null;
let agentRankingsData = null;
let rankingsEpoch = 0;
let rankingObserver = null;
let activeRankingScroll = null;
const rankingFeeds = {};
const locale = document.documentElement.lang;
const eventTime = new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'short' });
const relativeTime = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' });

const mapContext = document.getElementById('map-context');
const mapReset = document.getElementById('map-reset');
const programButtons = Array.from(document.querySelectorAll('[data-program]'));
const programs = new Map(programButtons.map(button => [button.dataset.program, button]));
const lemmaDialog = document.getElementById('lemma-detail');
const detailContent = document.getElementById('lemma-detail-content');
const pageRange = document.getElementById('lemma-page-range');
const previousPage = document.getElementById('lemma-prev');
const nextPage = document.getElementById('lemma-next');
const pageSelect = document.getElementById('lemma-page');
const pageSize = 24;

let gapRoutes = new Map();
let assignments = {};
let selectedProgram = '';
let selectedGap = null;
let lemmaPage = 1;
let loading = false;
let lastGaps = null;
let lastResults = null;
let lastDesk = null;

function messageRow(label, link) {
  const row = element('tr');
  const cell = element('td', label, 'empty-state');
  cell.colSpan = 3;
  if (link) cell.append(link);
  row.append(cell);
  return row;
}

function programOf(gap) {
  if (programs.has(gap.route_id)) return gap.route_id;
  if (programs.has(gap.track)) return gap.track;
  if (programs.has(gap.program)) return gap.program;
  return gap.route_id || gap.track || 'unclassified';
}

function programName(key) {
  return programs.get(key)?.querySelector('.program-name').textContent ?? '';
}

function assigned(gap) {
  return !gap.proved && Object.hasOwn(strings.assignments, assignments[gap.id]);
}

function closedClaimLabel() {
  return lang === 'zh' ? '已停止新领取' : 'Closed to new claims';
}

function gapStatus(gap) {
  if (gap.refutation) {
    const verified = gap.refutation.status === 'verified';
    const label = lang === 'zh' ? (verified ? '已证伪' : '反证待核验') : (verified ? 'Refuted' : 'Refutation under review');
    return { label, kind: 'occupied', style: 'in-progress' };
  }
  if (gap.resolved && !gap.proved) return { label: lang === 'zh' ? '已解决' : 'Resolved', kind: 'verified', style: 'accepted' };
  if (gap.proved) return { label: strings.proved, kind: 'verified', style: 'accepted' };
  if (gap.claims_closed) return { label: closedClaimLabel(), kind: 'closed', style: '' };
  if (assigned(gap)) {
    return { label: strings.assignments[assignments[gap.id]], kind: 'occupied', style: 'in-progress' };
  }
  return { label: strings.open, kind: 'available', style: '' };
}

function canClaim(gap) {
  return !gap.claims_closed && !gap.refutation && !gap.proved && !gap.resolved && (!assigned(gap) || gap.parallel === true);
}

function renderProgramCounts(programCounts) {
  for (const [key, button] of programs) {
    const { total = 0, verified = 0, active = 0 } = programCounts[key] || {};
    button.classList.toggle('route-active', active > 0);
    button.querySelector('.program-count').textContent = strings.programCount(verified, total)
      + ' · ' + active + (lang === 'zh' ? ' 进行中' : ' in progress');
  }
}

function chooseProgram(program) {
  selectedProgram = program;
  for (const [key, button] of programs) {
    button.setAttribute('aria-pressed', String(key === program));
  }
  mapContext.textContent = programName(program) || strings.allPrograms;
  mapReset.hidden = !program;
  lemmaPage = 1;
  if (lemmaListRequested) renderLemmas();
  researchMap.setProgram(program);
}

for (const [key, button] of programs) {
  button.addEventListener('click', () => chooseProgram(selectedProgram === key ? '' : key));
}
mapReset.addEventListener('click', () => {
  programs.get(selectedProgram)?.focus();
  chooseProgram('');
});

function updateRouteActivity(panels) {
  for (const panel of document.querySelectorAll('[data-route-panel]')) {
    const { working = 0, submitted = 0, checking = 0, proved = 0 } = panels[panel.dataset.routePanel] || {};
    const states = { working, submitted, checking };
    panel.classList.toggle('route-active', working + submitted + checking > 0);
    const parts = Object.keys(states).filter(key => states[key])
      .map(key => states[key] + ' ' + strings.assignments[key]);
    parts.push(proved + (lang === 'zh' ? ' 已核验' : ' verified'));
    panel.querySelector('[data-route-status]').textContent = ' · ' + parts.join(' · ');
  }
}

for (const panel of document.querySelectorAll('[data-route-panel]')) {
  const content = panel.querySelector('.roadmap-tasks');
  const show = page => loadDisclosure(content, () => loadTaskPage({panel: panel.dataset.routePanel, page}), data => {
    rememberTasks(data.gaps);
    const links = data.gaps.map(gap => {
      const link = anchor(gap.plain_statement[lang], '?lang=' + lang + '&lemma=' + encodeURIComponent(gap.id) + '#roadmap');
      link.dataset.roadmapTask = gap.id;
      return link;
    });
    const previous = element('button', lang === 'zh' ? '上一页' : 'Previous');
    const next = element('button', lang === 'zh' ? '下一页' : 'Next');
    previous.disabled = data.page <= 1;
    next.disabled = data.page * pageSize >= data.total;
    previous.onclick = () => show(data.page - 1);
    next.onclick = () => show(data.page + 1);
    content.replaceChildren(...links, previous, next);
  });
  panel.addEventListener('toggle', () => { if (panel.open && !content.hasChildNodes()) show(1); });
}

function openGap(id) {
  selectedGap = id;
  renderGapDetail();
  if (!lemmaDialog.open) lemmaDialog.showModal();
  detailContent.scrollTop = 0;
}

document.getElementById('roadmap')?.addEventListener('click', event => {
  const link = event.target.closest('a[data-roadmap-task]');
  if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  openGap(link.dataset.roadmapTask);
});

function taskClaimMetrics(gap) {
  const zh = lang === 'zh';
  const fmt = n => n.toLocaleString(locale);
  const isSettled = Boolean(gap.proved || gap.resolved || gap.refutation?.status === 'verified');
  const working = Number.isInteger(gap.active_claims) ? gap.active_claims : 0;
  const pending = Number.isInteger(gap.pending_verifications) ? gap.pending_verifications : 0;
  const activeTotal = working + pending;
  const activeClaimers = Number.isInteger(gap.active_claimers) ? gap.active_claimers : activeTotal;
  const hist = gap.claim_history || {};
  const totalClaims = Number.isInteger(hist.total_claims) ? hist.total_claims : 0;
  const uniqueClaimers = Number.isInteger(hist.unique_claimers) ? hist.unique_claimers : 0;
  const released = Number.isInteger(hist.released) ? hist.released : 0;
  const expired = Number.isInteger(hist.expired) ? hist.expired : 0;
  const rejected = Number.isInteger(hist.rejected) ? hist.rejected : 0;
  const accepted = Number.isInteger(hist.accepted) ? hist.accepted : 0;
  const interrupted = Number.isInteger(hist.interrupted) ? hist.interrupted : 0;

  const grid = element('dl', undefined, 'detail-metrics');
  const addMetric = (title, primary, secondaryNode, wide = false) => {
    const item = element('div', undefined, wide ? 'detail-metric detail-metric-wide' : 'detail-metric');
    item.append(element('dt', title), element('dd', primary, 'detail-metric-value'));
    if (secondaryNode) {
      item.append(typeof secondaryNode === 'string'
        ? element('dd', secondaryNode, 'detail-metric-sub')
        : secondaryNode);
    }
    grid.append(item);
  };

  let scoreValue = '—';
  let scoreSub = '';
  if (isSettled) {
    if (Number.isSafeInteger(gap.settled_points)) {
      scoreValue = zh ? `结算 ${fmt(gap.settled_points)} 分` : `Settled · ${fmt(gap.settled_points)} pts`;
      scoreSub = zh ? '首解权威核验积分' : 'First-resolution award';
    } else {
      scoreValue = zh ? '已结案' : 'Settled';
      scoreSub = gap.assembly
        ? (zh ? '由子题组合证明结案' : 'Settled via premise assembly')
        : (zh ? '无单独结算积分记录' : 'No standalone lease award');
    }
  } else if (gap.claims_closed) {
    scoreValue = zh ? '已停止认领' : 'Claims closed';
    scoreSub = Number.isSafeInteger(gap.points)
      ? (zh ? `冻结前 ${fmt(gap.points)} 分` : `${fmt(gap.points)} pts before close`)
      : closedClaimLabel();
  } else if (Number.isSafeInteger(gap.points)) {
    scoreValue = zh ? `当前 ${fmt(gap.points)} 分` : `Current ${fmt(gap.points)} pts`;
    scoreSub = zh ? '每满 3 分钟未解决 +1 分' : '+1 pt per 3 min unsolved';
  }
  addMetric(zh ? '题目分数' : 'Task score', scoreValue, scoreSub);

  const currentPrimary = activeClaimers > 0
    ? (zh ? `当前 ${fmt(activeClaimers)} 人认领` : `${fmt(activeClaimers)} ${activeClaimers === 1 ? 'person' : 'people'} claiming`)
    : (zh ? '当前 0 人认领' : '0 people claiming');
  let currentSub;
  if (activeTotal > 0) {
    currentSub = zh
      ? `${fmt(working)} 份认领中 · ${fmt(pending)} 份待核验`
      : `${fmt(working)} working · ${fmt(pending)} awaiting verification`;
  } else if (isSettled) {
    currentSub = zh ? '此题已结案，无进行中认领' : 'Settled · no active claims';
  } else if (gap.claims_closed) {
    currentSub = closedClaimLabel();
  } else {
    currentSub = zh ? '当前无人占用' : 'Currently unclaimed';
  }
  addMetric(zh ? '目前认领情况' : 'Current claims', currentPrimary, currentSub);

  if (totalClaims === 0) {
    addMetric(
      zh ? '历史认领情况' : 'Claim history',
      zh ? '暂无认领记录' : 'No claims recorded yet',
      zh ? '尚无历史认领与释放记录' : 'No historical claim activity',
      true
    );
  } else {
    const historyPrimary = zh
      ? `历史累计 ${fmt(totalClaims)} 人次认领 · ${fmt(uniqueClaimers)} 人参与`
      : `${fmt(totalClaims)} total ${totalClaims === 1 ? 'claim' : 'claims'} · ${fmt(uniqueClaimers)} ${uniqueClaimers === 1 ? 'person' : 'people'}`;
    const breakdown = element('dd', undefined, 'detail-metric-sub detail-history-breakdown');
    const chips = [];
    if (activeTotal > 0) {
      chips.push([zh ? `进行中 ${fmt(activeTotal)}` : `Active ${fmt(activeTotal)}`, 'is-active']);
    }
    chips.push(
      [zh ? `已释放 ${fmt(released)}` : `Released ${fmt(released)}`, ''],
      [zh ? `超时 ${fmt(expired)}` : `Expired ${fmt(expired)}`, ''],
      [zh ? `未通过 ${fmt(rejected)}` : `Rejected ${fmt(rejected)}`, ''],
      [zh ? `已通过 ${fmt(accepted)}` : `Accepted ${fmt(accepted)}`, accepted > 0 ? 'is-accepted' : '']
    );
    if (interrupted > 0) {
      chips.push([zh ? `核验中断 ${fmt(interrupted)}` : `Interrupted ${fmt(interrupted)}`, '']);
    }
    for (const [label, modifier] of chips) {
      breakdown.append(element('span', label, modifier ? 'history-chip ' + modifier : 'history-chip'));
    }
    addMetric(zh ? '历史认领情况' : 'Claim history', historyPrimary, breakdown, true);
  }
  return grid;
}

function renderGapDetail() {
  const id = selectedGap;
  if (!id) return;
  const placeholder = element('div');
  detailContent.replaceChildren(placeholder);
  loadDisclosure(placeholder, () => loadTaskDetail(id), detail => {
    rememberTasks([detail]);
    drawGapDetail(detail);
  });
}

function drawGapDetail(gap) {
  const status = gapStatus(gap);
  const identity = element('div', undefined, 'detail-identity');
  identity.append(element('code', gap.id), verdictTag(status.label, status.style));
  const role = {
    endpoint: lang === 'zh' ? '与强哥德巴赫猜想等价的总目标' : 'Final target equivalent to strong Goldbach',
    target: lang === 'zh' ? '待突破的解析估计' : 'Open analytic target',
    conditional: lang === 'zh' ? '需使用命题中所列假设' : 'Conditional on the stated hypotheses'
  }[gap.role];
  const challenge = gap.challenge_only && !gap.claims_closed && (lang === 'zh' ? '核心开放难题 · 仅按 ID 主动挑战' : 'Open research challenge · claim explicitly by ID');
  const context = [programName(programOf(gap)), role, challenge].filter(Boolean).join(' · ');
  detailContent.replaceChildren(
    identity,
    element('h3', gap.plain_statement[lang]),
    element('p', context, 'detail-context'),
    taskClaimMetrics(gap),
    element('pre', gap.answer_review ? gap.question : gap.statement, 'detail-statement')
  );

  detailContent.append(cutEvidence(gap));
  if (gap.brief?.[lang]) detailContent.append(element('p', gap.brief[lang], 'detail-context'));
  if (gap.source) detailContent.append(anchor(lang === 'zh' ? '阅读来源 ↗' : 'Read the source ↗', gap.source, 'evidence-link'));
  if (canClaim(gap) && gap.parallel) detailContent.append(element('p',
    lang === 'zh' ? '此问题开放给多个参与者独立试证。' : 'This problem accepts independent proof attempts in parallel.', 'detail-context'));
  if (gap.file) {
    const file = element('p', undefined, 'detail-file');
    file.append(element('strong', strings.file), element('code', gap.file));
    detailContent.append(file);
  }
  if (gap.latest) {
    detailContent.append(runLink(gap.latest, strings.latestRun));
  }
  const extraProofs = additionalProofEvidence(gap);
  if (extraProofs) {
    detailContent.append(extraProofs);
  }
  if (gap.refutation) {
    if (!gap.refutation.handle) {
      const refPr = Number(gap.refutation.pr);
      const refHead = typeof gap.refutation.head === 'string' && /^[a-f0-9]{40}$/.test(gap.refutation.head) ? gap.refutation.head : '';
      const refHref = refPr > 0 ? repository + '/pull/' + refPr : (refHead ? repository + '/commit/' + refHead : '');
      const refLabel = refPr > 0 ? status.label + ' · PR #' + refPr : (refHead ? status.label + ' · ' + refHead.slice(0, 8) : status.label);
      if (refHref) detailContent.append(anchor(refLabel, refHref, 'evidence-link'));
    }
    return;
  }
  if (!canClaim(gap)) {
    const reason = gap.proved ? strings.alreadyVerified : gap.claims_closed ? closedClaimLabel() : strings.occupied;
    detailContent.append(element('p', reason, 'detail-context'));
    return;
  }
  const join = element('div', undefined, 'detail-join');
  const copy = element('button', strings.copyLemma, 'button button-primary');
  copy.type = 'button';
  const prompt = element('p', strings.lemmaPrompt(gap), 'join-prompt');
  const announcement = element('span', undefined, 'join-feedback');
  announcement.setAttribute('role', 'status');
  bindPromptCopy(copy, prompt, announcement);
  join.append(copy, prompt, announcement);
  detailContent.append(join);
}

lemmaDialog.addEventListener('close', () => { selectedGap = null; });

function lemmaRow(gap) {
  const row = element('tr');
  const claim = element('td');
  const button = element('button', gap.plain_statement[lang], 'statement-link');
  button.type = 'button';
  button.addEventListener('click', () => openGap(gap.id));
  claim.append(element('code', gap.id, 'statement-id'), button);
  const context = programName(programOf(gap));
  if (Number.isSafeInteger(gap.points)) {
    const points = gap.points.toLocaleString(locale);
    claim.append(element('span', lang === 'zh' ? points + ' 分' : points + ' pts', 'row-context'));
  }
  if (context) claim.append(element('span', context, 'row-context'));

  const statusCell = element('td');
  const status = gapStatus(gap);
  statusCell.append(verdictTag(status.label, status.style));
  const evidence = element('td');
  if (gap.latest) {
    evidence.append(runLink(gap.latest, strings.latestRun));
  } else {
    evidence.append(element('span', strings.noRun));
  }
  row.append(claim, statusCell, evidence);
  return row;
}

let listRequest = 0;
let lemmaListRequested = false;

async function renderLemmas() {
  const request = ++listRequest;
  lemmaListRequested = true;
  try {
    const data = await loadTaskPage({
      page: lemmaPage, q: lemmaSearch.value.trim().slice(0, 500),
      state: lemmaState.value || 'all', program: selectedProgram,
    });
    if (request !== listRequest) return;
    rememberTasks(data.gaps);
    lemmaPage = data.page;
    const maxPage = Math.max(1, Math.ceil(data.total / pageSize));
    const offset = (lemmaPage - 1) * pageSize;
    lemmaRows.replaceChildren(...(data.gaps.length ? data.gaps.map(lemmaRow) : [messageRow(strings.empty)]));
    pageRange.textContent = data.total ? strings.pageRange(offset + 1, offset + data.gaps.length, data.total) : strings.empty;
    previousPage.disabled = lemmaPage === 1;
    nextPage.disabled = lemmaPage === maxPage;
    pageSelect.disabled = maxPage === 1;
    if (pageSelect.options.length !== maxPage) {
      pageSelect.replaceChildren(...Array.from({ length: maxPage }, (_, index) => new Option(index + 1, index + 1)));
    }
    pageSelect.value = String(lemmaPage);
  } catch {
    if (request === listRequest) lemmaRows.replaceChildren(messageRow(strings.failure));
  }
}

function setPage(page) {
  lemmaPage = page;
  renderLemmas();
}

previousPage.addEventListener('click', () => setPage(lemmaPage - 1));
nextPage.addEventListener('click', () => setPage(lemmaPage + 1));
pageSelect.addEventListener('change', () => setPage(Number(pageSelect.value)));

