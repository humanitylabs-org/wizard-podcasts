// node --test tests/tap_opens.test.cjs (issue 49): what a tap on a row or its play button does, and that
// Back reads back every row a show's page had.
const test = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const src = fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8');
const fn = name => { const m = src.match(new RegExp('^(async )?function ' + name + '\\(.*\\{\\n[\\s\\S]*?\\n\\}\\n', 'm')); assert.ok(m, name); return m[0]; };
const names = ['playButton', 'paintPlayButton', 'episodeRow', 'cardRow', 'previewEpisode', 'saveShowPlace', 'backToShow', 'episodePages'];

function el(tag, cls, text) {
  const n = { tag, className: cls || '', textContent: text || '', dataset: {}, attrs: {}, kids: [], style: {},
    classList: { add: c => { n.className += ' ' + c; } }, append: (...k) => n.kids.push(...k),
    setAttribute: (k, v) => { n.attrs[k] = v; }, getAttribute: k => n.attrs[k] };
  return n;
}
function app() {
  const log = [], main = { scrollTop: 0 };
  const c = vm.createContext({
    el, log, main, PAGE: 100, state: { current: null, stack: [], show: null, showEpisodes: [] }, audio: { paused: true }, tasteOf: new Map(), $: () => main,
    setIcon: (b, n) => { b.icon = n; }, icon: () => el('svg'), art() {}, epArt() {}, posted: () => 'now', postedFull: () => '', minutes: () => '5 min',
    showName: () => 'Show', currentView: () => 'feed', swipeable() {}, skipEpisode: () => log.push('skip'), thumbButton: () => el('button', 'pc-thumb'),
    followToggle() {}, setTaste() {}, say: m => log.push(m), togglePlay: () => log.push('toggle'), playEpisode: e => log.push('play ' + e.id),
    previewShow: i => log.push('preview ' + i.title), openView: (v, id) => log.push('open ' + v + ' ' + id), renderShow: d => log.push('rows ' + d.episodes.length),
  });
  vm.runInContext(names.map(fn).join('\n'), c);
  return c;
}
const ep = { id: 7, title: 'One', published: 1, duration: 300, position: 0, played: false, skipped: false };
const item = { title: 'Pod', feed_url: 'https://x/f', latest: { title: 'New', published: 1, playable: true } };
const part = (n, cls) => n.kids.find(k => k.className.split(' ').includes(cls));

test('the row opens the page, its button plays and pauses, a swipe does neither', () => {
  const a = app(), li = a.episodeRow(ep), b = part(li, 'pc-rowplay');
  part(li, 'pc-ep-open').onclick();
  assert.deepEqual([...a.log], ['open episode 7']);
  b.onclick();
  a.state.current = ep; a.audio.paused = false; a.paintPlayButton(b);
  assert.deepEqual([b.icon, b.attrs['aria-label']], ['pause', 'Pause One']);
  b.onclick();
  li.__swiped = true; b.onclick(); part(li, 'pc-ep-open').onclick();
  assert.deepEqual([...a.log], ['open episode 7', 'play 7', 'toggle']);
  a.audio.paused = true; a.paintPlayButton(b);
  assert.equal(b.icon, 'play');
});

test('a Discover card opens its newest episode, its button previews', () => {
  const a = app(), card = a.cardRow(item);
  part(card, 'pc-card-open').onclick();
  part(part(card, 'pc-card-acts'), 'pc-rowplay').onclick();
  assert.deepEqual([...a.log], ['open episode preview:https://x/f', 'preview Pod']);
});

test("Back to a show's page reads every row it had and keeps the place", async () => {
  const a = app(), asked = [], top = { view: 'show', id: 3 };
  a.api = async url => { asked.push(url); const q = new URLSearchParams(url.split('?')[1]), at = +q.get('offset'); return { episodes: Array(Math.min(+q.get('limit'), 620 - at)).fill(0) }; };
  a.state.stack = [top]; a.state.show = { id: 3 }; a.state.showEpisodes = Array(600); a.main.scrollTop = 4321;
  a.saveShowPlace();
  a.main.scrollTop = 0;
  await a.backToShow(top);
  assert.deepEqual(asked, ['api/shows/3?limit=500&offset=0', 'api/shows/3?limit=500&offset=500']);
  assert.equal(a.main.scrollTop, 4321);
  assert.deepEqual([...a.log], ['rows 620']);
});

test('Unfollow marks the Discover card, and its Undo marks it followed again', async () => {
  const disc = { items: [{ followed: 3 }, { followed: 4 }] };
  let undo;
  const c = vm.createContext({ disc, state: { current: null }, filter: { show: null }, closeSheet() {}, currentView: () => 'show', say: assert.fail, reload() {}, unloadPlayer() {},
    finish: (_m, u) => { undo = u; }, api: async url => url === 'api/subscribe' ? { show: { id: 9 } } : {} });
  vm.runInContext(fn('unfollow'), c);
  await c.unfollow({ id: 3, title: 'Pod', feed_url: 'https://x/f' });
  assert.deepEqual(disc.items.map(i => i.followed), [null, 4]);
  await undo();
  assert.deepEqual(disc.items.map(i => i.followed), [9, 4]);
});
