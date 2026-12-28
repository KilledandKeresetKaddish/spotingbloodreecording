// healthy 0.2 的同步页。小修桌面约定 v1，样板第 2 版
const desk = typeof window.__xiuDesk?.sync === 'function' ? window.__xiuDesk : null;
const show = x => document.body.append(Object.assign(document.createElement('pre'), { textContent: JSON.stringify(x, null, 2) }));
const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;

// 浏览器里试按钮：地址后面加 #act=提醒id:按钮id
const tryAct = () => {
  const m = /^#act=(.+):([^:]+)$/.exec(decodeURIComponent(location.hash));
  return m ? [{ key: 'test-' + m[1] + '-' + m[2], reminder: m[1], action: m[2], at: new Date().toISOString(), due: null, rev: null }] : [];
};

// 自己的接口从来不转到别处去：被转走了，就是被带去登录了
const call = async (path, options = {}) => {
  const r = await fetch(path, {
    cache: 'no-store', credentials: 'same-origin', redirect: 'manual', signal: AbortSignal.timeout(8000),
    ...options, headers: { 'X-Tz': tz, ...(options.headers || {}) },
  }).catch(() => { throw new Error('net'); });
  if (r.status === 401 || r.type === 'opaqueredirect') throw new Error('login');
  return r;
};

// 只认自己后端说的 JSON。登录页、出错页、限流页都不算回答
const said = r => /^application\/json/i.test(r.headers.get('Content-Type') || '') ? r.json().catch(() => null) : null;

try {
  // 1. 小修按过的按钮，一条条记到后端。后端亲口说了结果，才回给小修桌面。
  //    整个过程限 20 秒，超了这一次就全不算数：按键攒多了、网又慢，送满 10 秒先交单子，剩下的留到下次
  const enough = performance.now() + 10000;
  for (const act of desk ? await desk.acts() : tryAct()) {
    if (performance.now() > enough) break;
    const r = await call('/api/desk/act', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(act) });
    const result = (await said(r))?.result;
    if (!desk) show({ 按键: act.action, 状态码: r.status, 回答: result ?? '没有读懂' });
    if (!['ok', 'stale', 'refused'].includes(result)) break;   // 没有准话：这一条和后面的留着，下次再送
    if (desk) await desk.acted(act.key, result);
  }
  // 2. 问后端现在有哪些提醒。这个接口只读
  const r = await call('/api/desk');
  if (r.status === 403) throw new Error('denied');
  const data = r.ok ? await said(r) : null;
  if (!data || data.spec !== 1) throw new Error('feed ' + r.status);
  // 3. 原样交回去。交成了，上面那些结果才算数
  desk ? await desk.sync(data) : show(data);
} catch (e) {
  const reason = String(e?.message || e).slice(0, 80);
  desk ? await desk.fail(reason) : show({ fail: reason });
}
