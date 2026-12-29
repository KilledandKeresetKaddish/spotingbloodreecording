// 小窗「吃药喝水」。小修桌面约定 v1 的小窗页，在普通浏览器里也能打开看。
// Everything is on the server: this page only shows it, and keeps a click that got no clear answer.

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
let done = '';          // what was done last, in words
let behind = false;     // the numbers do not show that yet
let trouble = '';       // why the page could not be asked for again
const busy = new Set(); // rows with a request on its way
const unsure = new Map(); // row -> the last click on it, when nobody knows what became of it
const turns = new Map();  // row -> how often what it shows has changed. Back to an old look is still a change
const turn = (row) => turns.get(row) || 0;
const rows = () => (data ? ['water', ...data.meds.map((m) => m.id)] : []);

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

// True when the page is up to date afterwards.
async function load() {
  const mine = ++asked;
  try {
    const fresh = await call('/api/desk/today');
    if (mine < shown) return true;
    shown = mine;
    const same = JSON.stringify(fresh) === JSON.stringify(data);
    const was = new Map(rows().map((row) => [row, look(row)]));
    data = fresh;
    for (const row of rows()) if (was.has(row) && was.get(row) !== look(row)) turns.set(row, turn(row) + 1);
    if (!same) paint();  // not while nothing changed: a button must not be replaced under the mouse
    behind = false;
    const from = $('say').dataset.from;
    if (from === 'load') say('');
    if (from === 'done') say(done, 'done');
    for (const [row, click] of unsure) {
      if (busy.has(row) || click.turn === turn(row)) continue;
      unsure.delete(row);  // the row moved on: 「再点一次」 would now be one more
      if (from === row) say('');
    }
    return true;
  } catch (e) {
    if (mine < shown) return true;
    if (!data) $('cups').textContent = $('meds').querySelector('.empty').textContent = '还没载入';
    const from = $('say').dataset.from;
    trouble = `${behind ? '数字还没刷新。' : ''}${e.message}${e.again ? '，过一分钟自己再试' : ''}`;
    if (from === 'done' && behind) say(`${done}，${trouble}`, 'done');
    else if (!from || from === 'load' || (from === 'done' && !undo)) say(trouble, 'load');
    return false;  // what a click came to, and an undo, stay: they matter more
  }
}

// The desk answers with a promise. It syncs by itself every few minutes, so nothing depends on it.
const ask = (what, ...args) => { try { Promise.resolve(desk?.[what]?.(...args)).catch(() => {}); } catch { /* an old desk */ } };

// ---------------------------------------------------------------- doing things

// from: 'load', 'done', or the row that it is about
function say(text, from = '') {
  if ($('say').textContent !== text) $('say').textContent = text;
  $('say').classList.toggle('trouble', !!text && from !== 'done');
  $('say').dataset.from = from;
}

function offerUndo(how) {
  undo = how;
  clearTimeout(undoTimer);
  if (how) undoTimer = setTimeout(() => {
    offerUndo(null);
    if ($('say').dataset.from === 'done') say(behind ? trouble : '', behind ? 'load' : '');
  }, 8000);
  $('undo').hidden = !how;
  $('more').hidden = !!how;
}

// What a row shows, and so what a click on it means.
function look(row) {
  const med = data.meds.find((m) => m.id === row);
  return row === 'water' ? `${data.date} ${data.water?.count}` : `${data.date} ${med?.pending[0]?.id} ${med?.count}`;
}

// One click on a row: disabled until there is an answer, then the page is asked for again.
// ``click``: what it takes to send the very same thing once more.
async function act(row, work, words, back, click = {}) {
  if (busy.has(row)) return;
  const started = turn(row);
  busy.add(row);
  paint();
  try {
    const answer = await work();
    unsure.delete(row);
    offerUndo(back ? back(answer) : null);
    done = words;
    behind = true;
    say(done, 'done');
    ask('refresh');
    if (!await load()) setTimeout(load, 5000);  // only looks again: what was done is never sent twice
  } catch (e) {
    // The row changed while the click was on its way: perhaps by this click, perhaps not. What
    // it shows now is what there is, and the next click means what the button says now.
    const moved = turn(row) !== started;
    if (e.clear || moved) unsure.delete(row);
    else unsure.set(row, { ...click, turn: started });
    if (moved && e.again) say(`${e.message}。上面的数字是新的，没记上再点`, 'load');
    else say(e.message + (e.again ? '，再点一次' : ''), row);
    if (e.clear) await load();  // what is on the screen is no longer true
  } finally {
    busy.delete(row);
    paint();
  }
}

// Nobody knows what became of the last click on this row, and the row still looks the same: then
// this one is that one again, word for word and with its X-Rid, so an answer that got lost does
// not make two records. After midnight it is a new one: a record of today.
function record(row, itemId, reminder, words) {
  const now = new Date();
  const last = unsure.get(row);
  const click = last?.body?.date === day(now) ? last : {
    rid: crypto.randomUUID(),
    body: { date: day(now), item_id: itemId, time: `${pad(now.getHours())}:${pad(now.getMinutes())}`, reminder },
  };
  act(row, () => call('/api/entries', { method: 'POST', body: click.body, headers: { 'X-Rid': click.rid } }), words,
    // an undo for the record as this click made it; changed on another page since, it stays
    (entry) => (entry.edits ? null : () => call(`/api/entries/${entry.id}?seen=0`, { method: 'DELETE' })
      .catch((e) => { if (e.status !== 404) throw e; })), click);  // gone already: that is what was asked for
}

function skip(med, slot) {
  const body = { item_id: med.id, reminder: slot.id };
  act(med.id, () => call('/api/desk/skip', { method: 'POST', body }), `${when(slot)} 这次不吃`,
    ({ op }) => () => call(`/api/desk/skip?${new URLSearchParams({ ...body, op })}`, { method: 'DELETE' }));  // a proxy may drop its body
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
    button(label, 'do', () => record(med.id, med.id, slot?.id, `已记 · ${med.name}`)));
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

$('drink').onclick = () => record('water', data.water.id, undefined, '已记 · 喝水 +1');
$('undo').onclick = takeBack;
$('more').onclick = (e) => {
  if (typeof desk?.full !== 'function') return;  // a plain link then
  e.preventDefault();
  ask('full', '/#/day');
};
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') ask('close'); });
window.addEventListener('focus', () => load());
setInterval(() => { if (!document.hidden) load(); }, 60000);  // a time can come, or the phone record one, while it is open
load();
