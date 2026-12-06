import assert from 'node:assert/strict';
import test from 'node:test';

import { lang, strings } from '../src/js/config.mjs';
import { agentName, closedClaimLabel, rankingTimeText, reportLabel, taskHref, zhihuUrl } from '../src/js/dom.mjs';
import { initDonations } from '../src/js/donations.mjs';
import { ensureBrandSprite, isProofMeshContributor, seedRankingFeeds } from '../src/js/rankings.mjs';
import { activityTotalPages } from '../src/js/records.mjs';
import { createResearchMap } from '../src/js/research-map.mjs';
import { appState, dom } from '../src/js/state.mjs';
import { assigned, canClaim, gapStatus, programOf, rememberTasks } from '../src/js/tasks.mjs';

test('config and dom pure helpers work without a browser DOM', () => {
  assert.equal(lang, 'en');
  assert.equal(closedClaimLabel(), 'Closed to new claims');
  assert.equal(closedClaimLabel({ claims_closed_reason: 'superseded_by_parent' }), 'Superseded by settled target');
  assert.equal(closedClaimLabel({ claims_closed_reason: 'cut_inactive' }), 'Inactive cut premise');
  assert.equal(taskHref('L-goldbach-1', 'goldbach'), '?lang=en&lemma=L-goldbach-1');
  assert.equal(taskHref('L-twin-primes-1', 'twin-primes'), 'problems/twin-primes/?lang=en&lemma=L-twin-primes-1');
  assert.equal(reportLabel({ reported_users: 0 }), '');
  assert.equal(reportLabel({ reported_users: 3 }), '3 working');
  assert.equal(agentName('claude-code'), 'Claude Code');
  assert.equal(agentName('antigravity'), 'Google Antigravity');
  assert.equal(agentName('unknown'), 'Unknown / unrecorded');
  assert.equal(agentName('other'), 'Other tools');
  assert.equal(agentName('custom-model'), 'custom-model');

  assert.equal(zhihuUrl('https://www.zhihu.com/people/alice', 'profile'), 'https://www.zhihu.com/people/alice');
  assert.equal(zhihuUrl('https://evil.example/people/alice', 'profile'), null);
  assert.equal(zhihuUrl('http://www.zhihu.com/people/alice', 'profile'), null);
  assert.equal(zhihuUrl('https://pic1.zhimg.com/v2-abc.jpg', 'avatar'), 'https://pic1.zhimg.com/v2-abc.jpg');
  assert.equal(zhihuUrl('https://pic1.zhimg.com:8443/v2-abc.jpg', 'avatar'), null);

  const nowSec = Math.floor(Date.now() / 1000);
  assert.equal(rankingTimeText(nowSec - 10), strings.justNow);
});

test('tasks state transitions and eligibility rules operate cleanly on appState', () => {
  appState.gapRoutes.clear();
  for (const k of Object.keys(appState.assignments)) delete appState.assignments[k];
  dom.programs = new Map([['circle', {}]]);

  rememberTasks([
    { id: 'L-goldbach-open', route_id: 'circle', proved: false },
    { id: 'L-goldbach-working', track: 'circle', proved: false, assignment: 'working' },
    { id: 'L-goldbach-done', track: 'other', proved: true },
  ]);

  assert.equal(programOf({ route_id: 'circle' }), 'circle');
  assert.equal(programOf({ track: 'sieve' }), 'sieve');
  assert.equal(assigned({ id: 'L-goldbach-working', proved: false }), true);
  assert.equal(assigned({ id: 'L-goldbach-working', proved: true }), false);

  assert.equal(gapStatus({ id: 'L-goldbach-open', proved: false }).kind, 'available');
  assert.equal(gapStatus({ id: 'L-goldbach-working', proved: false }).kind, 'occupied');
  assert.equal(gapStatus({ id: 'L-goldbach-done', proved: true }).kind, 'verified');
  assert.equal(gapStatus({ id: 'L-goldbach-closed', proved: false, claims_closed: true }).kind, 'closed');
  assert.equal(
    gapStatus({ id: 'L-goldbach-sup', proved: false, claims_closed: true, claims_closed_reason: 'superseded_by_parent' }).label,
    'Superseded by settled target'
  );

  assert.equal(canClaim({ id: 'L-goldbach-open', proved: false }), true);
  assert.equal(canClaim({ id: 'L-goldbach-working', proved: false }), false);
  assert.equal(canClaim({ id: 'L-goldbach-working', proved: false, parallel: true }), true);
  assert.equal(canClaim({ id: 'L-goldbach-done', proved: true }), false);
  assert.equal(canClaim({ id: 'L-goldbach-closed', proved: false, claims_closed: true }), false);
  const futureCutoff = Math.floor(Date.now() / 1000) + 3600;
  assert.equal(canClaim({ id: 'L-goldbach-pool', proved: true, reward_pool: { closes_at: futureCutoff } }), true);
  assert.equal(canClaim({ id: 'L-goldbach-pool-ended', proved: true, reward_pool: { closes_at: 100 } }), false);
});

test('ProofMesh attribution matches the account or bound profile, not display names', () => {
  assert.equal(isProofMeshContributor({ handle: 'Zhu-Chen' }), true);
  assert.equal(isProofMeshContributor({ handle: 'other', zhihu: {
    profile_url: 'https://www.zhihu.com/people/littlejuruo/?utm_source=goldbach',
  } }), true);
  assert.equal(isProofMeshContributor({ handle: 'littlejuruo', zhihu: { name: 'littlejuruo' } }), false);
  assert.equal(isProofMeshContributor({ handle: 'zhu-chen2', zhihu: {
    profile_url: 'https://example.org/people/littlejuruo',
  } }), false);
  assert.equal(isProofMeshContributor({ handle: 'other', zhihu: {
    profile_url: 'https://www.zhihu.com/people/littlejuruo2',
  } }), false);
});

test('rankings retry the site sprite when the CDN rejects a cross-origin request', async t => {
  const dataset = { brandSprite: 'https://static.goldbach.tech/sprite.svg', brandSpriteFallback: 'sprite.svg?v=1' };
  const saved = globalThis.document;
  globalThis.document = { getElementById: id => id === 'rankings' ? { dataset } : null };
  t.after(() => {
    if (saved === undefined) delete globalThis.document;
    else globalThis.document = saved;
    appState.brandSpritePromise = null;
  });
  const requests = [];
  t.mock.method(globalThis, 'fetch', async url => {
    requests.push(url);
    if (url === dataset.brandSprite) throw new TypeError('Failed to fetch');
    return new Response('');
  });
  ensureBrandSprite();
  await appState.brandSpritePromise;
  assert.deepEqual(requests, [dataset.brandSprite, dataset.brandSpriteFallback]);
});

test('rankings feed seeding and records pagination operate on centralized appState', () => {
  const beforeEpoch = appState.rankingsEpoch;
  seedRankingFeeds(
    {
      contributors: 25,
      proofs: 40,
      all_time: [{ handle: 'alice', points: 10 }],
      all_time_total: 25,
      hour: [],
      hour_total: 0,
    },
    {
      providers: [{ name: 'Anthropic', points: 10 }],
      models: [{ name: 'claude-opus-4-6', points: 10 }],
      harnesses: [{ name: 'claude-code', points: 10 }],
      totals: { providers: 1, models: 3, harnesses: 2 },
    }
  );
  assert.equal(appState.rankingsEpoch, beforeEpoch + 1);
  assert.equal(appState.rankingFeeds.all_time.hasMore, true);
  assert.equal(appState.rankingFeeds.all_time.total, 25);
  assert.equal(appState.rankingFeeds.providers.hasMore, false);
  assert.equal(appState.rankingFeeds.models.hasMore, true);

  appState.activityItems = new Array(20).fill({});
  assert.equal(activityTotalPages(), 3);
  appState.activityItems = [];
  assert.equal(activityTotalPages(), 1);
  assert.equal(typeof createResearchMap, 'function');
});

test('donations board switches panels and filters supporters by nickname', t => {
  const listeners = {};
  const strong = (text) => {
    const node = { firstElementChild: null, children: [], _text: text };
    Object.defineProperty(node, 'textContent', {
      get() { return node.children.length ? node.children.map((child) => child.textContent).join('') : node._text; },
      set(value) { node._text = value; node.children = []; node.firstElementChild = null; },
    });
    node.replaceChildren = (...nodes) => {
      node.children = nodes;
      node.firstElementChild = nodes.find((child) => child.tagName === 'MARK') || null;
    };
    return node;
  };
  const row = (name, anon = false) => {
    const node = { dataset: anon ? { name: name.toLowerCase(), anon: '1' } : { name: name.toLowerCase() }, hidden: false };
    node.name = strong(name);
    node.querySelector = (selector) => (selector === 'strong' ? node.name : null);
    return node;
  };
  const rows = [row('Alice'), row('Bob Chen'), row('匿名支持者', true)];
  const panels = ['today', 'month', 'all'].map((key) => ({ dataset: { donationsPanel: key }, hidden: false }));
  const tabs = ['today', 'month', 'all'].map((key) => ({
    dataset: { donationsTab: key },
    pressed: null,
    setAttribute(_name, value) { this.pressed = value; },
    addEventListener(_type, handler) { listeners['tab:' + key] = handler; },
  }));
  const input = { value: '', addEventListener(_type, handler) { listeners.input = handler; } };
  const count = { textContent: '', dataset: { totalLabel: '共 {n} 位支持者', foundLabel: '找到 {n} 位' } };
  const more = {
    hidden: false,
    textContent: '',
    dataset: { moreLabel: '显示更多（还有 {n} 位）' },
    addEventListener(_type, handler) { listeners.more = handler; },
  };
  const noneTitle = { textContent: '' };
  const none = { hidden: false, dataset: { noneLabel: '没有找到「{q}」' }, querySelector: () => noneTitle };
  const list = { children: rows, dataset: { total: '12' } };
  const root = {
    querySelectorAll: (selector) => (selector === '[data-donations-tab]' ? tabs : panels),
    querySelector: (selector) => ({
      '#donations-q': input,
      '#donations-supporters': list,
      '#donations-count': count,
      '#donations-more': more,
      '#donations-none': none,
    }[selector] || null),
  };
  const saved = globalThis.document;
  globalThis.document = {
    getElementById: (id) => (id === 'donations' ? root : null),
    createElement: (tag) => ({ tagName: tag.toUpperCase(), textContent: '' }),
    createTextNode: (text) => ({ tagName: '#text', textContent: text }),
  };
  t.after(() => {
    if (saved === undefined) delete globalThis.document;
    else globalThis.document = saved;
  });

  initDonations();
  assert.deepEqual(panels.map((panel) => panel.hidden), [false, true, true]);
  assert.deepEqual(tabs.map((tab) => tab.pressed), ['true', 'false', 'false']);
  listeners['tab:all']();
  assert.deepEqual(panels.map((panel) => panel.hidden), [true, true, false]);
  assert.deepEqual(rows.map((item) => item.hidden), [false, false, false]);
  assert.equal(count.textContent, '共 12 位支持者');
  assert.equal(more.hidden, true);

  input.value = 'chen';
  listeners.input();
  assert.deepEqual(rows.map((item) => item.hidden), [true, false, true]);
  assert.equal(count.textContent, '找到 1 位');
  assert.equal(rows[1].name.firstElementChild.textContent, 'Chen');
  assert.equal(none.hidden, true);

  input.value = '';
  listeners.input();
  assert.deepEqual(rows.map((item) => item.hidden), [false, false, false]);
  assert.equal(rows[1].name.firstElementChild, null);
  assert.equal(rows[1].name.textContent, 'Bob Chen');

  input.value = 'zzz';
  listeners.input();
  assert.equal(none.hidden, false);
  assert.equal(noneTitle.textContent, '没有找到「zzz」');
});
