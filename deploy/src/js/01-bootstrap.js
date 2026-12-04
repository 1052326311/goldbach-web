'use strict';

const lang = document.documentElement.lang.startsWith('zh') ? 'zh' : 'en';
const sourceOnlyPrompt = {
  zh: '如果缺少本地 Lean 或依赖缓存，可用 submit --no-kproof 保密直传完整源码，由标准队列核验。',
  en: 'If local Lean or its dependency cache is unavailable, use submit --no-kproof to upload the complete proof privately for standard verification.'
}[lang];
const topic = document.body.dataset.problem;
const guideUrl = 'https://www.movan.tech/goldbach/' + (topic ? 'problems/' + topic + '/' : '') +
  (lang === 'zh' ? 'join-zh.txt' : 'join.txt');
const claimCommand = 'python tools/goldbach.py claim' + (topic ? ' --problem ' + topic : '');
const repository = 'https://github.com/CGandGameEngineLearner/goldbach-proofs';
const menu = document.querySelector('.menu-toggle');
const navigation = document.getElementById('site-nav');
menu.addEventListener('click', () => {
  menu.setAttribute('aria-expanded', String(navigation.classList.toggle('expanded')));
});
navigation.addEventListener('click', () => {
  navigation.classList.remove('expanded');
  menu.setAttribute('aria-expanded', 'false');
});
const motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
const motionOK = () => !motionQuery.matches;
const EASE_OUT = 'cubic-bezier(.2,.7,.2,1)';
function settle(el, delay = 0, duration = 200, from = {opacity: 0, transform: 'translateY(4px)'}) {
  if (el?.animate && motionOK()) el.animate([from, {opacity: 1, transform: 'none'}], {duration, delay, easing: EASE_OUT, fill: 'backwards'});
}
function staggerIn(list) {
  if (!list) return;
  [...list.children].filter(row => !row.classList.contains('ranking-sentinel')).slice(0, 8).forEach((row, i) => settle(row, i * 20));
}
function setLive(el, text, value) {
  if (!el) return;
  const previous = el.textContent;
  if (previous !== text) {
    el.textContent = text;
    if (motionOK()) {
      el.classList.remove('is-updated', 'is-arriving');
      void el.offsetWidth;
      el.classList.add(previous && previous !== '—' ? 'is-updated' : 'is-arriving');
      el.addEventListener('animationend', () => el.classList.remove('is-updated', 'is-arriving'), {once: true});
    }
  }
  if (value !== undefined) el.classList.toggle('is-zero', value === 0);
}
function placePill(group) {
  if (!group) return;
  const on = group.querySelector('[aria-pressed="true"], .active');
  if (!on || !on.offsetWidth) {
    group.classList.remove('pill-ready');
    return;
  }
  group.classList.add('seg-pill');
  for (const [key, value] of [['x', on.offsetLeft], ['y', on.offsetTop], ['w', on.offsetWidth], ['h', on.offsetHeight]]) {
    group.style.setProperty('--pill-' + key, value + 'px');
  }
  if (!group.classList.contains('pill-ready')) {
    void group.offsetWidth;
    group.classList.add('pill-ready');
  }
}
const strings = {
  zh: {
    open: '待证', proved: '已通过', accepted: '已通过', rejected: '已拒绝',
    assignments: { working: '已领取', submitted: '已提交', checking: '验证中' },
    run: '查看运行', latestRun: '最近运行', noRun: '暂无', attempt: '运行尝试',
    manifest: '查看证据清单', empty: '没有匹配的引理。', noRecords: '还没有权威验证记录。',
    count: n => '找到 ' + n + ' 条引理。',
    failure: '暂时无法获取实时数据。', published: '查看 GitHub 命题清单',
    copied: '已复制', copyManual: '请复制已选中的提示词。',
    stale: '暂时无法刷新，正在显示上次获取的数据。',
    deskUnavailable: '暂时无法获取社区数据。',
    noActivity: '暂无参与记录。',
    noContributors: '暂无有署名的通过记录。',
    noHourContributors: '最近一小时暂无首次通过的引理。',
    rankingsUnavailable: '暂时无法获取贡献榜。',
    rankingsCount: n => '共 ' + n + ' 位贡献者。',
    rankingsSummary: (people, proofs) => people + ' 位贡献者共通过 ' + proofs + ' 条引理，榜单按贡献积分排列。',
    rankingPeriods: { hour: '最近一小时', all_time: '累计' },
    justNow: '刚刚',
    participant: '参与者',
    activities: {
      claimed: '领取引理', submitted: '登记提交', checking: '开始验证', error: '核验中断，可重试',
      released: '归还引理', accepted: '验证通过', rejected: '验证拒绝', expired: '任务凭证过期'
    },
    event: '任务状态更新',
    verifiedCount: n => n.toLocaleString(locale) + ' 题',
    pointsUnit: '分',
    pullRequest: '查看 PR',
    allPrograms: '全部路线',
    programCount: (verified, published) => verified + ' / ' + published + ' 已通过',
    pageRange: (first, last, total) => '第 ' + first + '–' + last + ' 条，共 ' + total + ' 条',
    file: '证明文件',
    copyLemma: '复制这条引理的参与提示词',
    occupied: '这条引理当前正在处理。',
    alreadyVerified: '这条引理已通过权威验证。',
    lemmaPrompt: gap => '读取 ' + guideUrl + '，按指南用 ' + claimCommand + ' ' + gap.id + ' 领取并通过 python tools/goldbach.py submit 保密直传验证这一条引理（核验通过前切勿推送公开分支或创建 PR，用 status 查询进度）。可跨猜想导入全站已验证社区模块，完整清单见领取指南。'
      + '建议先在 lean/ 下运行 lake env lean --version 与 lake exe cache get 备好 Lean 4.36.0 与 Mathlib 缓存（勿跑 lake update），使 submit 自动导出 KProof 进入 13 槽高优快速通道并提前锁定首解时间。' + sourceOnlyPrompt
      + '若发现反例，可在领取命令后加 --kind refute，证明原命题的完整否定。证伪与正向证明共享同一份首解积分。'
      + (gap.takes_cuts ? '也可用 ' + claimCommand + ' ' + gap.id + ' --kind cut 领取拆题。写 Lean 前先读当前路线、已有拆法和回执中的 discussion.search_url 讨论，选定具体卡点，在对应 Discussion 帖或提交说明中写明新前提如何推进并注明讨论来源。每套经 Lean 核验并被采用的拆法另加 1 分。' : '')
      + (gap.imports?.length ? '本题推荐  ' + gap.imports.join('、') + '。' : '')
      + '请在提交说明或对应 Discussion 帖注明参考来源；遵守静态守卫与封号红线（禁双引号、a%b、非 simp 属性，伪造/调包一击永封 UID，反复 源码编译 30 分钟或内核复核 20 分钟超时或 16G OOM 阶梯封号）。如果无法领取这条引理，请说明原因，不要改领其他题。'
  },
  en: {
    open: 'Open', proved: 'Verified', accepted: 'Accepted', rejected: 'Rejected',
    assignments: { working: 'Claimed', submitted: 'Submitted', checking: 'Checking' },
    run: 'View run', latestRun: 'Latest run', noRun: 'Pending', attempt: 'Attempt',
    manifest: 'View evidence manifest', empty: 'No matching lemmas.', noRecords: 'No authoritative runs have been recorded.',
    count: n => n === 1 ? '1 matching lemma.' : n + ' matching lemmas.',
    failure: 'Live data is temporarily unavailable.', published: 'View statements on GitHub',
    copied: 'Copied', copyManual: 'Copy the selected prompt.',
    stale: 'Refresh failed. Showing the last available data.',
    deskUnavailable: 'Community data is temporarily unavailable.',
    noActivity: 'No community activity yet.',
    noContributors: 'No attributed proofs have passed verification yet.',
    noHourContributors: 'No lemmas passed for the first time in the past hour.',
    rankingsUnavailable: 'The leaderboard is temporarily unavailable.',
    rankingsCount: n => n + (n === 1 ? ' contributor.' : ' contributors.'),
    rankingsSummary: (people, proofs) => people + (people === '1' ? ' contributor has ' : ' contributors have ') +
      proofs + (proofs === '1' ? ' accepted proof, ranked by points.' : ' accepted proofs, ranked by points.'),
    rankingPeriods: { hour: 'This hour', all_time: 'All time' },
    justNow: 'Just now',
    participant: 'Participant',
    activities: {
      claimed: 'Claimed a lemma', submitted: 'Registered a submission', checking: 'Started verification', error: 'Verification interrupted · retry available',
      released: 'Returned a lemma', accepted: 'Proof accepted', rejected: 'Proof rejected', expired: 'Lease expired'
    },
    event: 'Task status changed',
    verifiedCount: n => n.toLocaleString(locale) + (n === 1 ? ' proof' : ' proofs'),
    pointsUnit: 'pts',
    pullRequest: 'View PR',
    allPrograms: 'All programs',
    programCount: (verified, published) => verified + ' / ' + published + ' verified',
    pageRange: (first, last, total) => first + '–' + last + ' of ' + total + ' lemmas',
    file: 'Proof file',
    copyLemma: 'Copy this lemma’s join prompt',
    occupied: 'This lemma is currently in progress.',
    alreadyVerified: 'The authoritative verifier has accepted this lemma.',
    lemmaPrompt: gap => 'Read ' + guideUrl + ' and follow it to claim and verify exactly ' + gap.id + ' with ' + claimCommand + ' ' + gap.id + ' and submit confidentially via python tools/goldbach.py submit (do not push a public branch or open a PR before verification succeeds; track progress with status). Verified community modules are available across conjectures (see the guide). '
      + "Prepare Lean 4.36.0 + Mathlib cache in lean/ via lake env lean --version and lake exe cache get (never lake update) so submit exports KProof for the 13-slot Fast-Track and early timestamp locking. " + sourceOnlyPrompt + " "
      + 'If you find a counterexample, append --kind refute to the claim command and prove the full negation. Both directions share one first-solution award. '
      + (gap.takes_cuts ? 'You can also use ' + claimCommand + ' ' + gap.id + ' --kind cut. Before writing Lean, read the live roadmap, existing cuts, and discussion.search_url from the receipt. Pick a concrete blocker, explain how your premises address it in the task Discussion or commit message, and cite helpful threads. Each Lean-verified cut adopted by the desk earns a separate point. ' : '')
      + (gap.imports?.length ? 'Suggested imports include ' + gap.imports.join(', ') + '. ' : '')
      + 'Cite sources in the commit message or GitHub Discussion, and follow the guard and moderation rules (no string quotes, a%b, or non-simp attributes; tampering permanently bans your UID immediately, and repeated timeouts (30 min for source compilation, 20 min for kernel verification)/16 GiB OOMs escalate to 24h and permanent bans). If that lemma is unavailable, report why and do not choose another.'
  }
}[lang];

