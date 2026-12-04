function appendRouteLink(parent, id) {
  const route = gapRoutes.get(id);
  if (route && programs.has(route)) parent.append(anchor(programName(route), '#track-' + route, 'log-note'));
}

function renderLogEntry(run) {
  const article = element('article');
  article.dataset.run = run.run_id + '/' + run.run_attempt;
  const row = element('div', undefined, 'log-entry');
  const judgement = run.verdict === 'ACCEPTED' ? 'accepted' : 'rejected';
  const label = element('div', undefined, 'log-main');
  const meta = element('div', undefined, 'log-meta');
  meta.append(element('span', strings.attempt + ' ' + run.run_attempt + ' · #' + run.run_id, 'log-note'));
  if (run.kind && run.kind !== 'prove') meta.append(element('span', run.kind, 'log-note'));
  const route = gapRoutes.get(run.lemma_id);
  if (route && programs.has(route)) {
    meta.append(element('span', '·', 'log-sep'), anchor(programName(route), '#track-' + route, 'log-note'));
  }
  label.append(element('code', run.lemma_id, 'log-id'), meta);
  row.append(label, verdictTag(strings[judgement], judgement), runLink(run, strings.run));
  article.append(row);
  if (run.agent) {
    const a = run.agent;
    const model = agentName(a.model), harness = agentName(a.harness);
    const version = a.harness_version && a.harness_version !== 'unknown' ? ' ' + a.harness_version : '';
    article.append(element('p', (lang === 'zh' ? '模型：' : 'Model: ') + model +
      ' · Harness: ' + harness + version + ' · ' +
      (a.source === 'self_reported' ? (lang === 'zh' ? '提交者自报' : 'Self-reported') :
        (lang === 'zh' ? '未记录' : 'Unrecorded')), 'log-note agent-attribution'));
  }
  if (run.has_manifest || run.manifest) {
    const details = element('details', undefined, 'manifest');
    const content = element('div');
    details.append(element('summary', strings.manifest), content);
    details.addEventListener('toggle', () => {
      if (!details.open || content.hasChildNodes()) return;
      const params = new URLSearchParams({run: run.run_id, attempt: run.run_attempt});
      loadDisclosure(content,
        () => run.manifest ? Promise.resolve(run) : fetchPublicJson('api/record-manifest?' + params),
        record => content.replaceChildren(element('pre', JSON.stringify(record.manifest, null, 2))));
    });
    article.append(details);
  }
  return article;
}

function renderActivity(event) {
  const item = element('li', undefined, 'activity-item');
  const details = element('div', undefined, 'activity-details');
  const label = Object.hasOwn(strings.activities, event.kind) ? strings.activities[event.kind] : strings.event;
  const byline = element('div', undefined, 'activity-byline');
  byline.append(element('span', event.handle || strings.participant), element('code', event.lemma_id));
  appendRouteLink(byline, event.lemma_id);
  details.append(element('strong', label), byline);

  const links = element('div', undefined, 'activity-links');
  const date = new Date(typeof event.at === 'number' ? event.at * 1000 : event.at);
  if (Number.isFinite(date.getTime())) {
    const timestamp = element('time', eventTime.format(date));
    timestamp.dateTime = date.toISOString();
    links.append(timestamp);
  }
  if (Number.isSafeInteger(event.run_id) && event.run_id > 0) {
    links.append(runLink(event, strings.run));
  } else if (Number.isSafeInteger(event.pr) && event.pr > 0) {
    links.append(anchor(strings.pullRequest + ' ↗', repository + '/pull/' + event.pr, 'evidence-link'));
  }
  item.append(details, links);
  return item;
}

