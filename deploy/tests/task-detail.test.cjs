const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const siteSource = fs.readFileSync(path.join(__dirname, '../site.js'), 'utf8');
const fnMatch = siteSource.match(/function taskClaimMetrics\(gap\)\s*\{[\s\S]*?\r?\n  return grid;\r?\n\}/);
assert.ok(fnMatch, 'taskClaimMetrics(gap) should exist in site.js');
const rankFnMatch = siteSource.match(/function renderRankingResult\(entry, period\)\s*\{[\s\S]*?\r?\n  return result;\r?\n\}/);
assert.ok(rankFnMatch, 'renderRankingResult(entry, period) should exist in site.js');

function escapeHtml(text) {
  return String(text ?? '').replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

function makeDomNode(tag, text, className) {
  const children = [];
  return {
    tagName: tag.toUpperCase(),
    className: className || '',
    textContent: text !== undefined ? String(text) : '',
    children,
    append(...items) {
      for (const item of items) {
        children.push(typeof item === 'string' ? { textContent: item, outerHTML: escapeHtml(item) } : item);
      }
    },
    get outerHTML() {
      const cls = this.className ? ` class="${escapeHtml(this.className)}"` : '';
      const inner = (this.textContent ? escapeHtml(this.textContent) : '')
        + children.map(child => child.outerHTML).join('');
      return `<${tag}${cls}>${inner}</${tag}>`;
    },
  };
}

function renderMetrics(gap, lang = 'zh') {
  const context = {
    lang,
    locale: lang === 'zh' ? 'zh-CN' : 'en-US',
    Number,
    Boolean,
    element: makeDomNode,
    closedClaimLabel: () => (lang === 'zh' ? '已停止新领取' : 'Closed to new claims'),
  };
  vm.runInNewContext(fnMatch[0], context);
  return context.taskClaimMetrics(gap);
}

function renderRanking(entry, period, lang = 'zh') {
  const context = {
    lang,
    locale: lang === 'zh' ? 'zh-CN' : 'en-US',
    Number,
    element: makeDomNode,
    strings: {
      pointsUnit: lang === 'zh' ? '分' : 'pts',
      verifiedCount: n => lang === 'zh' ? `${n} 条已通过` : `${n} ${n === 1 ? 'proof' : 'proofs'}`,
    },
  };
  vm.runInNewContext(rankFnMatch[0], context);
  return context.renderRankingResult(entry, period);
}

test('shows shared funds awaiting verification after the upload cutoff', () => {
  const gap = {resolved: true, reward_pool: {points: 100, opened_at: 10, closes_at: 3610, finalized_at: null}};
  const html = renderMetrics(gap).outerHTML;
  assert.match(html, /共享奖池 100 分/);
  assert.match(html, /已截止，等待结算/);
});

test('renders independent task reports and pending verifications', () => {
  const html = renderMetrics({ reported_users: 2, active_claims: 5, pending_verifications: 3 }).outerHTML;
  assert.match(html, /2 人</);
  assert.match(html, /3 份待核验/);
  assert.match(html, /连续心跳每满 1 小时保底 \+1 分/);
  const enHtml = renderMetrics({ reported_users: 1, pending_verifications: 0 }, 'en').outerHTML;
  assert.match(enHtml, /\+1 guaranteed pt per continuous heartbeat hour/);
});

test('labels heartbeat bonus points on leaderboard entries in Chinese and English', () => {
  const zhHtml = renderRanking({ points: 11, accepted: 1, heartbeat_points: 2 }, '累计', 'zh').outerHTML;
  assert.match(zhHtml, /\+11<span class="ranking-unit">分<\/span>/);
  assert.match(zhHtml, /含心跳保底 \+2 分/);
  const enHtml = renderRanking({ points: 1, accepted: 0, heartbeat_points: 1 }, 'All time', 'en').outerHTML;
  assert.match(enHtml, /\+1<span class="ranking-unit">pts<\/span>/);
  assert.match(enHtml, /incl\. \+1 heartbeat bonus/);
  const plainHtml = renderRanking({ points: 5, accepted: 1 }, '累计', 'zh').outerHTML;
  assert.doesNotMatch(plainHtml, /心跳保底/);
});

test('renders live score, anonymized active claimers, and history breakdown in Chinese', () => {
  const node = renderMetrics({
    id: 'L-goldbach-sample',
    proved: false,
    resolved: false,
    points: 128,
    active_claimers: 3,
    active_claims: 2,
    pending_verifications: 1,
    settled_points: null,
    claim_history: {
      total_claims: 9,
      unique_claimers: 6,
      released: 3,
      expired: 1,
      rejected: 2,
      accepted: 0,
      interrupted: 0,
    },
  }, 'zh');

  const html = node.outerHTML;
  assert.match(html, /当前 128 分/);
  assert.match(html, /当前 3 人认领/);
  assert.match(html, /2 份认领中 · 1 份待核验/);
  assert.match(html, /历史累计 9 人次认领 · 6 人参与/);
  assert.match(html, /进行中 3/);
  assert.match(html, /已释放 3/);
  assert.match(html, /超时 1/);
  assert.match(html, /未通过 2/);
  assert.match(html, /已通过 0/);
});

test('renders settled score and zero active claims for resolved tasks in English', () => {
  const node = renderMetrics({
    id: 'L-goldbach-settled',
    proved: true,
    resolved: true,
    points: null,
    settled_points: 95,
    active_claimers: 0,
    active_claims: 0,
    pending_verifications: 0,
    claim_history: {
      total_claims: 4,
      unique_claimers: 3,
      released: 2,
      expired: 0,
      rejected: 1,
      accepted: 1,
      interrupted: 0,
    },
  }, 'en');

  const html = node.outerHTML;
  assert.match(html, /Settled · 95 pts/);
  assert.match(html, /0 people claiming/);
  assert.match(html, /4 total claims · 3 people/);
  assert.match(html, /history-chip is-accepted">Accepted 1</);
});

test('renders settled fallback when no standalone lease score exists and empty history cleanly', () => {
  const settledHtml = renderMetrics({
    id: 'L-goldbach-assembled',
    proved: true,
    resolved: true,
    assembly: { run: 1 },
    points: null,
    settled_points: null,
    active_claimers: 0,
    active_claims: 0,
    pending_verifications: 0,
    claim_history: { total_claims: 0, unique_claimers: 0 },
  }, 'zh').outerHTML;

  assert.match(settledHtml, /已结案/);
  assert.match(settledHtml, /由子题组合证明结案/);
  assert.match(settledHtml, /暂无认领记录/);
});
