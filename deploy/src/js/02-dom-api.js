function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function anchor(label, href, className) {
  const link = element('a', label, className);
  link.href = href;
  return link;
}

function taskLink(id, label = id) {
  return anchor(label, '?lang=' + lang + '&lemma=' + encodeURIComponent(id));
}

function routeDescription(text) {
  const paragraph = element('p');
  const parts = text.split(/(\bL-[A-Za-z0-9]+(?:-[A-Za-z0-9]+){2,}\b)/g);
  for (let i = 0; i < parts.length; i++) {
    paragraph.append(i % 2 === 0 ? parts[i] : taskLink(parts[i]));
  }
  return paragraph.outerHTML;
}

function runLink(run, label) {
  let path = '/actions/runs/' + run.run_id;
  if (Number.isSafeInteger(run.check_id) && run.check_id > 0) {
    path = '/runs/' + run.check_id;
  } else if (typeof run.head_sha === 'string' && /^[a-f0-9]{40}$/.test(run.head_sha)) {
    path = '/commit/' + run.head_sha;
  }
  return anchor(label + ' ↗', repository + path, 'evidence-link');
}

async function fetchPublicJson(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(15000) });
  if (!response.ok) throw new Error("Public data unavailable");
  return response.json();
}

function loadDisclosure(target, request, render) {
  target.setAttribute('aria-busy', 'true');
  const loadingLabel = lang === 'zh' ? '正在加载详情…' : 'Loading details…';
  target.replaceChildren(element('p', loadingLabel, 'detail-context'));
  request().then(data => {
    if (!target.isConnected) return;
    target.removeAttribute('aria-busy');
    render(data);
  }).catch(() => {
    if (!target.isConnected) return;
    target.removeAttribute('aria-busy');
    const retry = element('button', lang === 'zh' ? '重试' : 'Retry', 'button');
    retry.type = 'button';
    retry.addEventListener('click', () => loadDisclosure(target, request, render));
    target.replaceChildren(element('p', strings.failure, 'detail-context'), retry);
  });
}

const taskDetails = new Map();

function loadTaskDetail(id) {
  const now = Date.now();
  const cached = taskDetails.get(id);
  if (cached && cached.until > now) return cached.request;
  const entry = { until: now + 30000 };
  entry.request = fetchPublicJson('api/task?lemma=' + encodeURIComponent(id)).catch(error => {
    if (taskDetails.get(id) === entry) taskDetails.delete(id);
    throw error;
  });
  taskDetails.delete(id);
  taskDetails.set(id, entry);
  if (taskDetails.size > 48) taskDetails.delete(taskDetails.keys().next().value);
  return entry.request;
}

function loadTaskPage(params) {
  return fetchPublicJson('api/task-page?' + new URLSearchParams({ lang, ...params }));
}

function rememberTasks(rows) {
  for (const gap of rows) {
    gapRoutes.set(gap.id, programOf(gap));
    if (gap.assignment) assignments[gap.id] = gap.assignment;
    else delete assignments[gap.id];
  }
}

function cutEvidence(gap) {
  const zh = lang === 'zh';
  const block = element('div', undefined, 'detail-context');
  const reasons = {
    cuts_closed: zh ? '已暂停新的拆题' : 'New cuts are paused',
    cut_depth_limit: zh ? '已到拆题深度上限' : 'Cut depth limit reached',
    cut_limit: zh ? '有效拆法数已达上限' : 'Live cut limit reached',
    claims_closed: closedClaimLabel(),
    settled: zh ? '此题已结案' : 'This task is settled'
  };
  const states = {
    live: zh ? '可继续' : 'Live', refuted: zh ? '前提已证伪' : 'Premise refuted',
    completed: zh ? '已组合证明' : 'Completed', superseded: zh ? '父题已结案' : 'Parent settled',
    surplus: zh ? '未采用' : 'Unused'
  };
  block.append(element('p', [
    gap.takes_cuts ? (zh ? '可提交拆题' : 'Open for cuts') : reasons[gap.cut_reason],
    (zh ? '深度 ' : 'Depth ') + (gap.depth || 0),
    (zh ? '有效拆法 ' : 'Live cuts ') + (gap.reductions_live || 0)
  ].filter(Boolean).join(' · ')));
  const credit = (row, item) => {
    if (item.handle) row.append(' · @' + item.handle);
    if (item.pr) row.append(' · ', anchor('PR #' + item.pr, repository + '/pull/' + item.pr));
    if (item.head) row.append(' · ', runLink({run_id: item.run_id || item.run, head_sha: item.head}, item.head.slice(0, 8)));
  };
  const cuts = gap.cuts || [];
  if (gap.cut_inputs && cuts.filter(cut => cut.status === 'live').length > 1) {
    block.append(element('p', zh
      ? '每套拆法都需要其全部前提。任一套齐备即可进入组合核验。'
      : 'Each live cut needs all its premises. Any complete set can go to assembly.'));
  }
  for (const cut of cuts) {
    const row = element('p', (zh ? '拆法' : 'Cut') + ' · ' + states[cut.status]);
    if (cut.reason) row.append(' · ' + (reasons[cut.reason] || cut.reason));
    if (cut.points) row.append(' · +' + cut.points.toLocaleString(locale) + ' ' + strings.pointsUnit);
    credit(row, cut);

    const children = cut.children;
    const inputs = gap.cut_inputs;
    if (cut.status === 'live' && children.length && children.every(id => typeof inputs?.[id]?.proved === 'boolean')) {
      const proved = children.filter(id => inputs[id].proved).length;
      row.append(` · ${zh ? '已证前提' : 'Proved premises'} ${proved}/${children.length}`);
      const list = element('ul');
      for (const id of children) {
        const input = inputs[id];
        const label = input.proved ? (zh ? '已证' : 'Proved') : (zh ? '待证' : 'Unproved');
        const item = element('li', label + ' · ');
        const link = taskLink(id, input.plain_statement?.[lang] || id);
        link.title = id;
        item.append(link);
        list.append(item);
      }
      block.append(row, list);
    } else {
      for (const id of children) row.append(' · ', taskLink(id));
      block.append(row);
    }
  }
  if (gap.cut_origin?.contributor_wording) {
    const cutPr = Number(gap.cut_origin.pr);
    const cutHref = cutPr > 0 ? repository + '/pull/' + cutPr
      : (typeof gap.cut_origin.head === 'string' && /^[a-f0-9]{40}$/.test(gap.cut_origin.head)
          ? repository + '/commit/' + gap.cut_origin.head : '');
    if (cutHref) {
      block.append(anchor(zh ? '查看拆题作者的双语说明' : 'Bilingual wording from the cut author', cutHref));
    }
  }
  if (gap.refutation?.handle) {
    const row = element('p', zh ? '已核验反证' : 'Verified refutation');
    credit(row, gap.refutation);
    if (gap.refutation.module) {
      row.append(' · ', anchor(zh ? '反证源码' : 'Refutation source', repository + '/blob/' +
        gap.refutation.head + '/lean/' + gap.refutation.module.replaceAll('.', '/') + '.lean'));
    }
    block.append(row);
  }
  if (gap.assembly) {
    const details = element('details');
    details.append(element('summary', zh ? '父题组合证明与贡献者' : 'Composed proof and contributors'));
    const add = (node) => {
      const row = element('p', node.gap);
      credit(row, node);
      details.append(row);
      for (const premise of node.premises || []) add(premise);
    };
    add(gap.assembly.proof);
    details.append(element('pre', gap.assembly.source));
    block.append(details);
  }
  return block;
}

function additionalProofEvidence(gap) {
  const entries = Array.isArray(gap.additional_proofs) ? gap.additional_proofs : [];
  if (!entries.length) return '';
  const zh = lang === 'zh';
  const block = element('section', undefined, 'detail-additional-proofs');
  block.append(element('h4', zh ? '经复核的补充解答' : 'Re-verified additional proofs'));
  const list = element('ul');
  const reasonLabels = {
    kproof_redeclares_false_positive: zh ? '平台误判复核通过' : 'Re-verified after checker false positive',
    platform_false_positive: zh ? '平台误判复核通过' : 'Re-verified after platform false positive',
    independent_proof: zh ? '独立备选证明' : 'Independent alternative proof',
  };
  for (const entry of entries) {
    const item = element('li');
    const head = element('p', undefined, 'detail-additional-head');
    if (entry.handle) head.append(element('strong', '@' + entry.handle));
    const label = reasonLabels[entry.reason] || entry.reason;
    if (label) head.append(head.childNodes.length ? ' · ' : '', label);
    if (Number.isSafeInteger(entry.original_run_id) && entry.original_run_id > 0) {
      head.append(' · #' + entry.original_run_id);
    }
    item.append(head);

    const times = [];
    if (Number.isSafeInteger(entry.original_submitted_at) && entry.original_submitted_at > 0) {
      times.push((zh ? '原始提交：' : 'Original submission: ') + eventTime.format(new Date(entry.original_submitted_at * 1000)));
    }
    if (Number.isSafeInteger(entry.reverified_at) && entry.reverified_at > 0) {
      times.push((zh ? '复核通过：' : 'Re-verified: ') + eventTime.format(new Date(entry.reverified_at * 1000)));
    }
    if (times.length) item.append(element('p', times.join(' · '), 'detail-additional-meta'));

    const links = element('p', undefined, 'detail-additional-links');
    const sha = typeof entry.commit_sha === 'string' && /^[a-f0-9]{40}$/.test(entry.commit_sha) ? entry.commit_sha : '';
    const filePath = typeof entry.file_path === 'string'
      && /^lean\/[A-Za-z0-9_./-]+\.lean$/.test(entry.file_path)
      && !entry.file_path.includes('..')
      ? entry.file_path : '';
    if (sha) {
      links.append(anchor((zh ? 'Git 提交 ' : 'Commit ') + sha.slice(0, 8), repository + '/commit/' + sha, 'evidence-link'));
    }
    if (sha && filePath) {
      links.append(' · ', anchor(zh ? '查看归档源码' : 'View archived proof', repository + '/blob/' + sha + '/' + filePath, 'evidence-link'));
    }
    if (links.childNodes.length) item.append(links);
    list.append(item);
  }
  block.append(list);
  return block;
}

function verdictTag(label, status) {
  return element('span', label, status ? 'verdict verdict-' + status : 'verdict');
}

