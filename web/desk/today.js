// 小窗「吃药喝水」。小修桌面约定 v1 的小窗页，在普通浏览器里也能打开看。
// Everything is on the server: this page only shows it and keeps the X-Rid of a click that got no clear answer.

const desk = typeof window.__xiuDesk?.close === 'function' ? window.__xiuDesk : null;
document.documentElement.classList.toggle('solid', !desk);

const $ = (id) => document.getElementById(id);
const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
const pad = (n) => String(n).padStart(2, '0');
const day = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const md = (s) => `${Number(s.slice(5, 7))}月${Number(s.slice(8, 10))}日`;
const num = (v) => String(Math.round(v * 100) / 100);

let data = null;        // the last answer of /api/desk/today
let asked = 0;          // loads can overlap: only the newest answer is shown
let shown = 0;
let undo = null;        // how to take the last thing back
let undoTimer = null;
const busy = new Set(); // rows with a request on its way
const rids = new Map(); // what was clicked, as the row was then -> its X-Rid, until the server says what became of it

// ---------------------------------------------------------------- asking the server

// clear: the server did say no. Otherwise nobody knows whether it was done, and once more may help.
class Trouble extends Error {
  constructor(text, { clear = false, again = false, status = 0 }) { super(text); Object.assign(this, { clear, again, status }); }
}

async function call(path, { method = 'GET', body, headers } = {}) {
  let r;
  try {
    r = await fetch(path, {
      method, cache: 'no-store', credentials: 'same-origin', redirect: 'manual', signal: AbortSignal.timeout(10000),
      headers: { 'X-Tz': tz, ...(body && { 'Content-Type': 'application/json' }), ...headers },
      body: body && JSON.stringify(body),
    });
  } catch { throw new Trouble('没连上', { again: true }); }
  const status = r.status;
  if (status === 401 || r.type === 'opaqueredirect') throw new Trouble('通行证过期了。关掉小窗再打开，会带你重新过门', { status });
  const said = /^application\/json/i.test(r.headers.get('Content-Type') || '') ? await r.json().catch(() => null) : null;
  if (r.ok && said) return said;
  if (r.ok || status >= 500 || status === 408 || status === 429) throw new Trouble(`服务器没有好好回答（${status}）`, { status, again: true });
  if (status === 410) throw new Trouble('这一条已经撤销了', { status, clear: true });
  throw new Trouble(typeof said?.detail === 'string' ? said.detail : `没记上（${status}）`, { status, clear: true });
}

async function load() {
  const mine = ++asked;
  try {
    const fresh = await call('/api/desk/today');
    if (mine < shown) return;
    shown = mine;
    const same = JSON.stringify(fresh) === JSON.stringify(data);
    data = fresh;
    if (!same) paint();  // not while nothing changed: a button must not be replaced under the mouse
    if ($('say').dataset.from === 'load') say('');
  } catch (e) {
    if (mine < shown || undo) return;  // what was just done matters more; it is asked for again every minute
    if (!data) $('cups').textContent = $('meds').querySelector('.empty').textContent = '还没载入';
    say(e.message + (e.again ? '，过一分钟自己再试' : ''), 'load');
  }
}

// The desk answers with a promise. It syncs by itself every few minutes, so nothing depends on it.
const ask = (what, ...args) => { try { Promise.resolve(desk?.[what]?.(...args)).catch(() => {}); } catch { /* an old desk */ } };

// ---------------------------------------------------------------- doing things

function say(text, from = '') {
  $('say').textContent = text;
  $('say').classList.toggle('trouble', !!text && from !== 'done');
  $('say').dataset.from = from;
}

function offerUndo(how) {
  undo = how;
  clearTimeout(undoTimer);
  if (how) undoTimer = setTimeout(() => { offerUndo(null); if ($('say').dataset.from === 'done') say(''); }, 8000);
  $('undo').hidden = !how;
  $('more').hidden = !!how;
}

// One click on a row: disabled until there is an answer, then the page is asked for again.
async function act(row, work, done, back) {
  if (busy.has(row)) return;
  busy.add(row);
  paint();
  try {
    const answer = await work();
    offerUndo(back ? back(answer) : null);
    say(done, 'done');
    ask('refresh');
    await load();
  } catch (e) {
    say(e.message + (e.again ? '，再点一次' : ''), 'act');
    if (e.clear) await load();  // what is on the screen is no longer true
  } finally {
    busy.delete(row);
    paint();
  }
}

// ``as`` is how the row looks: the same click again gets the same X-Rid, so an answer that got
// lost does not make two records. Once the page shows it was recorded, a click means one more.
function record(row, as, itemId, reminder, done) {
  const key = `${row} ${as}`;
  const rid = rids.get(key) || crypto.randomUUID();
  rids.set(key, rid);
  const now = new Date();
  const body = { date: day(now), item_id: itemId, time: `${pad(now.getHours())}:${pad(now.getMinutes())}`, reminder };
  act(row, async () => {
    try {
      const entry = await call('/api/entries', { method: 'POST', body, headers: { 'X-Rid': rid } });
      rids.delete(key);
      return entry;
    } catch (e) {
      if (e.clear) rids.delete(key);
      throw e;
    }
  }, done, (entry) => () => call(`/api/entries/${entry.id}`, { method: 'DELETE' })
    .catch((e) => { if (e.status !== 404) throw e; }));  // gone already: that is what was asked for
}

function skip(med, slot) {
  const body = { item_id: med.id, reminder: slot.id };
  act(med.id, () => call('/api/desk/skip', { method: 'POST', body }), `${when(slot)} 这次不吃`,
    () => () => call(`/api/desk/skip?${new URLSearchParams(body)}`, { method: 'DELETE' }));  // a proxy may drop its body
}

function takeBack() {
  const how = undo;
  clearTimeout(undoTimer);
  act('undo', async () => {
    try { return await how(); } catch (e) { offerUndo(e.clear ? null : how); throw e; }
  }, '撤销了');
}

// ---------------------------------------------------------------- what it looks like

const when = (slot) => (slot.date === data.date ? '' : '昨天 ') + slot.time;

function h(tag, props, ...children) {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...children.filter(Boolean));
  return el;
}

function medRow(med) {
  const [slot, ...more] = med.pending;
  const text = slot ? `${when(slot)} 待吃${more.length ? ` · 共 ${med.pending.length} 次` : ''}`
    : med.count ? `今天 ${med.count} 次${med.last ? ` · ${med.last}` : ''}`
    : med.next > data.date ? `下次 ${md(med.next)}` : '今天还没记';
  const label = !slot && med.count ? '再记' : '吃了';
  const off = busy.has(med.id);
  const button = (name, className, onclick) => {
    const b = h('button', { type: 'button', className, textContent: name, disabled: off, onclick });
    b.dataset.key = `${med.id} ${className}`;
    b.setAttribute('aria-label', `${med.name}：${name}`);
    return b;
  };
  return h('li', { className: slot ? 'due' : '' },
    h('div', { className: 'text' },
      h('span', { className: 'name', textContent: med.name, title: med.name }),
      h('span', { className: 'when', textContent: text })),
    slot && button('不吃', 'not', () => skip(med, slot)),
    button(label, 'do', () => record(med.id, `${slot?.id || ''} ${med.count}`, med.id, slot?.id, `已记 · ${med.name}`)));
}

function paint() {
  if (!data) return;
  const first = $('meds').querySelector('.empty') !== null;
  const focus = document.activeElement?.dataset?.key;
  const top = $('meds').scrollTop;
  $('day').textContent = `今天 ${md(data.date)}`;
  $('meds').replaceChildren(...(data.meds.length ? data.meds.map(medRow)
    : [h('li', { className: 'empty', textContent: '还没有药。在完整页面的设置里添加' })]));
  $('meds').scrollTop = top;
  if (focus) $('meds').querySelector(`[data-key="${CSS.escape(focus)}"]`)?.focus();
  if (first) $('meds').querySelector('.due')?.scrollIntoView({ block: 'nearest' });

  const w = data.water;
  $('water').hidden = !w;
  $('drink').disabled = !w || busy.has('water');
  if (!w) return;
  $('cups').textContent = w.count ? `今天 ${w.count}${w.goal ? ` / ${w.goal}` : ''} 杯 · ${num(w.total)} ml` : '今天还没喝';
  const marks = w.goal && w.goal <= 12;
  $('marks').hidden = !marks;
  if (marks) $('marks').replaceChildren('✦'.repeat(Math.min(w.count, w.goal)), h('i', { textContent: '✧'.repeat(Math.max(w.goal - w.count, 0)) }));
}

// ---------------------------------------------------------------- start

$('drink').onclick = () => record('water', String(data.water.count), data.water.id, undefined, '已记 · 喝水 +1');
$('undo').onclick = takeBack;
$('more').onclick = (e) => {
  if (typeof desk?.full !== 'function') return;  // a plain link then
  e.preventDefault();
  ask('full', '/#/day');
};
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') ask('close'); });
window.addEventListener('focus', load);
setInterval(() => { if (!document.hidden) load(); }, 60000);  // a time can come, or the phone record one, while it is open
load();
