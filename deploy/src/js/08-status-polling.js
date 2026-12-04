let cachedRevision;
let overviewTracks = [];
let lastOverviewAt = 0;
const OVERVIEW_MIN_INTERVAL = 30000;

async function loadStatus() {
  if (loading || document.hidden) return;
  loading = true;
  const request = new AbortController();
  const timeout = window.setTimeout(() => request.abort(), 30000);
  try {
    const params = new URLSearchParams({lang});
    if (cachedRevision) params.set('known_tracks', cachedRevision);
    const response = await fetch('api/overview?' + params, {signal: request.signal});
    if (!response.ok) throw new Error('Status request failed');
    const data = await response.json();
    lastOverviewAt = Date.now();
    const { counts, results, desk, lpf_record, catalogue_revision } = data;
    if (lastGaps !== null && cachedRevision !== catalogue_revision) {
      window.location.reload();
      return;
    }
    cachedRevision = catalogue_revision;
    const pageRevision = document.querySelector('meta[name="catalogue-revision"]')?.content;
    // The staging public data snapshot and the read-only Git mirror refresh separately.
    const independentSnapshot = document.querySelector('meta[name="goldbach-public-snapshot"]')?.content === 'independent';
    if (!independentSnapshot && pageRevision && catalogue_revision && pageRevision !== catalogue_revision) {
      window.location.reload();
      return;
    }
    renderExponent(lpf_record);
    setLive(document.getElementById('hero-available'), data.available.toLocaleString(locale));
    const latest = results[0];
    document.getElementById('news-verdict').textContent = latest
      ? latest.lemma_id + (latest.kind && latest.kind !== 'prove' ? ' · ' + latest.kind : '') + ' · ' + (latest.verdict === 'ACCEPTED' ? strings.accepted : strings.rejected)
      : strings.noRecords;
    updateRouteActivity(data.panel_counts);
    if (data.tracks) overviewTracks = data.tracks;
    researchMap.update(overviewTracks, data.route_counts, counts.published);
    renderProgramCounts(data.program_counts);
    if (lastGaps === null) {
      const requested = new URLSearchParams(window.location.search).get('lemma');
      if (requested) openGap(requested);
    }
    lastGaps = true;
    lemmaSearch.disabled = false;
    lemmaState.disabled = false;
    for (const name of ['accepted', 'open', 'published', 'attempts']) {
      setLive(document.getElementById('count-' + name), counts[name].toLocaleString(locale), counts[name]);
    }
    const proofProgress = document.getElementById('proof-progress');
    if (proofProgress) {
      proofProgress.max = Math.max(1, counts.published);
      proofProgress.value = counts.accepted;
      document.getElementById('proof-progress-caption').textContent =
        counts.accepted.toLocaleString(locale) + ' / ' + counts.published.toLocaleString(locale);
      proofProgress.closest('.target-progress')?.toggleAttribute('data-empty', counts.accepted === 0);
    }
    latestRecordKey = latest ? latest.run_id + '/' + latest.run_attempt : '';
    if (recordVisible && (!recordLoaded || (currentRecordPage === 1 && displayedHead !== latestRecordKey))) {
      loadRecordPage(1);
    }
    renderDesk(desk);
  } catch {
    renderExponent(null);
    if (lastGaps === null) {
      lemmaRows.replaceChildren(messageRow(strings.failure, anchor(strings.published, repository + '/blob/main/research/' + (topic ? 'problems.json' : 'gaps.json'))));
      lemmaSearch.disabled = true;
      lemmaState.disabled = true;
    }
    renderDesk(null);
  } finally {
    window.clearTimeout(timeout);
    loading = false;
  }
}

function bindPromptCopy(button, prompt, announcement, manualMessage = strings.copyManual) {
  const label = [...button.childNodes].map(node => node.cloneNode(true));
  let reset;
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(prompt.textContent);
      if (!button.dataset.state) button.style.minWidth = button.getBoundingClientRect().width + 'px';
      button.dataset.state = 'copied';
      button.textContent = strings.copied;
      announcement.textContent = strings.copied;
      window.clearTimeout(reset);
      reset = window.setTimeout(() => {
        button.replaceChildren(...label.map(node => node.cloneNode(true)));
        delete button.dataset.state;
        button.style.minWidth = '';
        announcement.textContent = '';
      }, 1900);
    } catch {
      const disclosure = prompt.closest('details');
      if (disclosure) disclosure.open = true;
      const range = document.createRange();
      range.selectNodeContents(prompt);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      announcement.textContent = manualMessage;
    }
  });
}

const agentPrompt = document.getElementById('agent-prompt');
if (!agentPrompt.textContent.includes('--no-kproof')) {
  // Research desks build their own copy prompt on the server.
  agentPrompt.textContent = agentPrompt.textContent.trimEnd() + (lang === 'en' ? ' ' : '') + sourceOnlyPrompt;
}

bindPromptCopy(
  document.getElementById('copy-prompt'),
  agentPrompt,
  document.getElementById('copy-announcement')
);

const rankingsPrompt = document.getElementById('rankings-prompt');
rankingsPrompt.textContent = agentPrompt.textContent;
bindPromptCopy(
  document.getElementById('copy-rankings'),
  rankingsPrompt,
  document.getElementById('rankings-copy-announcement')
);

const participation = document.getElementById('participation');
if (participation) {
  const prompt = document.getElementById('participation-prompt');
  prompt.textContent = agentPrompt.textContent;
  bindPromptCopy(
    document.getElementById('copy-participation-prompt'),
    prompt,
    document.getElementById('participation-copy-announcement')
  );
  bindPromptCopy(
    document.getElementById('copy-github-auth'),
    document.getElementById('github-auth-command'),
    document.getElementById('github-auth-announcement'),
    '请复制已选中的命令。'
  );

  const source = new URLSearchParams(window.location.search).get('from');
  const referrerHost = document.referrer ? new URL(document.referrer).hostname : '';
  if (source === 'zhihu' || referrerHost === 'zhihu.com' || referrerHost.endsWith('.zhihu.com')) {
    participation.open = true;
  }
  const openParticipationAnchor = () => {
    if (window.location.hash === '#participation') {
      participation.open = true;
      participation.scrollIntoView({behavior: motionOK() ? 'smooth' : 'auto', block: 'nearest'});
      const summary = participation.querySelector('summary');
      summary?.classList.remove('is-landed');
      void summary?.offsetWidth;
      summary?.classList.add('is-landed');
    }
  };
  openParticipationAnchor();
  window.addEventListener('hashchange', openParticipationAnchor);
}

