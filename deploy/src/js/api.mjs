// Public JSON API fetchers, disclosure loaders, and bounded task-detail cache.

import { lang, strings } from './config.mjs';
import { element } from './dom.mjs';
import { appState } from './state.mjs';

export async function fetchPublicJson(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(15000) });
  if (!response.ok) throw new Error("Public data unavailable");
  return response.json();
}

export function loadDisclosure(target, request, render) {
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

export function loadTaskDetail(id) {
  const now = Date.now();
  const cached = appState.taskDetails.get(id);
  if (cached && cached.until > now) return cached.request;
  const entry = { until: now + 30000 };
  entry.request = fetchPublicJson('api/task?lemma=' + encodeURIComponent(id)).catch(error => {
    if (appState.taskDetails.get(id) === entry) appState.taskDetails.delete(id);
    throw error;
  });
  appState.taskDetails.delete(id);
  appState.taskDetails.set(id, entry);
  if (appState.taskDetails.size > 48) appState.taskDetails.delete(appState.taskDetails.keys().next().value);
  return entry.request;
}

export function loadTaskPage(params) {
  return fetchPublicJson('api/task-page?' + new URLSearchParams({ lang, ...params }));
}
