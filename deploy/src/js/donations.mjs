/*
 * 【模块职责】社区捐赠公开区块的渐进增强（donations.mjs）
 * 【设计意图】服务端只渲染每个标签页的第一页；脚本负责 tab 切换、按页追加、昵称检索，
 *            这样首页 HTML 不会随捐赠条数线性变长，列表在固定高度的容器里滚动。
 * 【核心实现】导出 `initDonations()`：读取 `data-donations-api` 拉取下一页，
 *            把 `html` 追加到 `[data-donations-list]`，并同步计数、空态与「加载更多」按钮。
 */

const SEARCH_DELAY = 250;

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

  const endpoint = root.dataset.donationsApi;
  if (!endpoint) return;

  const panelOf = (tab) => panels.find((panel) => panel.dataset.donationsPanel === tab) || null;

  const apply = (panel, data, append) => {
    if (!panel) return;
    const list = panel.querySelector('[data-donations-list]');
    const empty = panel.querySelector('[data-donations-empty]');
    const count = panel.querySelector('[data-donations-count]');
    const more = panel.querySelector('[data-donations-more]');
    if (!list || !empty || !count || !more) return;
    if (append) list.insertAdjacentHTML('beforeend', data.html);
    else list.innerHTML = data.html;
    list.hidden = data.empty;
    empty.hidden = !data.empty;
    const title = empty.querySelector('[data-donations-empty-title]');
    const text = empty.querySelector('[data-donations-empty-text]');
    if (title) title.textContent = data.empty_title;
    if (text && text.firstChild) text.firstChild.textContent = `${data.empty_text} `;
    count.textContent = data.count_label;
    more.dataset.page = String(data.page);
    more.textContent = data.more_label || '';
    more.hidden = !data.more_label;
    more.disabled = false;
  };

  const request = async (tab, page, query, signal) => {
    const url = new URL(endpoint, document.baseURI);
    url.searchParams.set('tab', tab);
    url.searchParams.set('page', String(page));
    if (query) url.searchParams.set('q', query);
    try {
      const response = await fetch(url, {signal, headers: {'Accept': 'application/json'}});
      return response.ok ? await response.json() : null;
    } catch (error) {
      return null;
    }
  };

  for (const more of root.querySelectorAll('[data-donations-more]')) {
    more.addEventListener('click', async () => {
      const tab = more.dataset.tab;
      more.disabled = true;
      const data = await request(tab, Number(more.dataset.page || '1') + 1, '');
      if (!data) {
        more.disabled = false;
        return;
      }
      apply(panelOf(tab), data, true);
    });
  }

  const input = root.querySelector('#donations-q');
  const all = panelOf('all');
  if (!input || !all) return;
  let controller = null;
  let timer = 0;
  const search = async () => {
    if (controller) controller.abort();
    controller = new AbortController();
    const data = await request('all', 1, input.value.trim(), controller.signal);
    if (!data || controller.signal.aborted) return;
    apply(all, data, false);
    const scroll = all.querySelector('[data-donations-scroll]');
    if (scroll) scroll.scrollTop = 0;
  };
  input.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(search, SEARCH_DELAY);
  });
}
