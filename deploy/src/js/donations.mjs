/*
 * 【模块职责】社区捐赠公开区块的渐进增强（donations.mjs）
 * 【设计意图】服务端已渲染完整名单；脚本只负责 tab 切换、昵称检索和分页显示，脚本不可用时三段内容仍可读。
 * 【核心实现】导出 `initDonations()`：按 `data-donations-tab` / `data-donations-panel` 切换面板，
 *            在「全部支持者」里按 `data-name` 过滤 `<li>`、高亮命中并更新计数与「显示更多」。
 */

const PAGE = 10;

function fill(template, values) {
  return template.replace(/\{(\w+)\}/g, (match, key) => (key in values ? String(values[key]) : match));
}

export function initDonations() {
  const root = document.getElementById('donations');
  if (!root) return;

  const tabs = [...root.querySelectorAll('[data-donations-tab]')];
  const panels = [...root.querySelectorAll('[data-donations-panel]')];
  if (!tabs.length || !panels.length) return;

  const show = (key) => {
    for (const panel of panels) panel.hidden = panel.dataset.donationsPanel !== key;
    for (const tab of tabs) tab.setAttribute('aria-pressed', String(tab.dataset.donationsTab === key));
  };
  for (const tab of tabs) tab.addEventListener('click', () => show(tab.dataset.donationsTab));
  show(tabs[0].dataset.donationsTab);

  const input = root.querySelector('#donations-q');
  const list = root.querySelector('#donations-supporters');
  const count = root.querySelector('#donations-count');
  const more = root.querySelector('#donations-more');
  const none = root.querySelector('#donations-none');
  if (!input || !list || !count || !more || !none) return;

  const rows = [...list.children];
  const names = new Map(rows.map((row) => [row, row.querySelector('strong')?.textContent || '']));
  const labels = {
    total: count.dataset.totalLabel || count.textContent,
    found: count.dataset.foundLabel || count.textContent,
    more: more.dataset.moreLabel || more.textContent,
    none: none.dataset.noneLabel || '',
  };
  const total = Number(list.dataset.total) || rows.length;
  const title = none.querySelector('strong');
  let limit = PAGE;

  const highlight = (row, query) => {
    const node = row.querySelector('strong');
    const text = names.get(row);
    if (!node) return;
    const at = query ? text.toLowerCase().indexOf(query) : -1;
    if (at < 0) {
      if (node.firstElementChild) node.textContent = text;
      return;
    }
    const mark = document.createElement('mark');
    mark.textContent = text.slice(at, at + query.length);
    node.replaceChildren(document.createTextNode(text.slice(0, at)), mark, document.createTextNode(text.slice(at + query.length)));
  };

  const refresh = () => {
    const query = input.value.trim().toLowerCase();
    const matched = rows.filter((row) => !query || (row.dataset.name || '').includes(query));
    const found = matched.filter((row) => row.dataset.anon !== '1').length;
    for (const row of rows) {
      row.hidden = !matched.includes(row) || matched.indexOf(row) >= limit;
      highlight(row, query);
    }
    count.textContent = fill(query ? labels.found : labels.total, {n: query ? found : total});
    const remaining = matched.length - Math.min(matched.length, limit);
    more.hidden = remaining <= 0;
    more.textContent = fill(labels.more, {n: remaining});
    none.hidden = matched.length > 0;
    if (title) title.textContent = fill(labels.none, {q: input.value.trim()});
  };

  input.addEventListener('input', () => { limit = PAGE; refresh(); });
  more.addEventListener('click', () => { limit += PAGE; refresh(); });
  refresh();
}
