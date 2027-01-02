// Issue 50: the sleep timer this page keeps itself (browser, desktop, video): web/app.js's own code in a vm.
// Run: node --test tests/sleep_timer.test.cjs (also run by tests/test_podcasts.py).
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const src = fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8');
const between = (a, b) => { const i = src.indexOf(a); assert.ok(i >= 0, a); return src.slice(i, src.indexOf(b, i)); };

function page({ speed = 1, duration = 3600 } = {}) {
  const store = {}, node = () => ({ classList: { toggle() {} }, setAttribute() {}, querySelector: () => null, addEventListener() {}, remove() {}, isConnected: false, textContent: '' });
  const g = {
    now: 1000000, timers: [], said: [], on: true,
    state: { current: { id: 1 }, settings: { speed } }, vid: { on: false, el: null, t: 0, playing: false }, mini: {}, YT_ORIGIN: 'https://yt',
    audio: { volume: 1, paused: false, currentTime: 0, listeners: {}, pause() { this.paused = true; }, addEventListener(t, f) { (this.listeners[t] ||= []).push(f); } },
    duration: () => duration, el: node, $: () => Object.assign(node(), { querySelector: node }), setText() {}, say: t => g.said.push(t), switchOn: () => g.on,
    stopVideo() { g.vid.on = false; g.vid.el = null; },
    document: { querySelector: node, addEventListener() {} },
    sessionStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }, removeItem: k => { delete store[k]; } },
    setTimeout: (f, ms) => { g.timers.push({ f, at: g.now + ms }); return g.timers.at(-1); },
    clearTimeout: t => { g.timers = g.timers.filter(x => x !== t); },
  };
  g.Date = { now: () => g.now };
  vm.createContext(g);
  vm.runInContext(between('const SLEEP_FADE', '/* pure:end */') + between("const SLEEP = 'sleep-timer'", '// ------------------------------------------------------------------ platform') + ';this.sleep = sleep;', g);
  g.run = ms => {  // time passes, the episode plays on at its speed
    for (const end = g.now + ms; ;) {
      const next = g.timers.filter(t => t.at <= end).sort((a, b) => a.at - b.at)[0], to = next ? next.at : end;
      if (!g.audio.paused) g.audio.currentTime += (to - g.now) / 1000 * speed;
      g.now = to;
      if (!next) return;
      g.timers = g.timers.filter(t => t !== next); next.f();
    }
  };
  return g;
}

test('15 real minutes at 2x: full volume, a ten-second fade, pause, full volume again', () => {
  const g = page({ speed: 2 });
  g.setSleep(15);
  g.run(14 * 60000); assert.equal(g.sleepLabel(false, g.sleepLeft()), '1m'); assert.equal(g.audio.volume, 1);
  g.run(55000); assert.ok(Math.abs(g.audio.volume - 0.5) < 0.05, String(g.audio.volume)); assert.equal(g.audio.paused, false);
  g.run(5000); assert.equal(g.audio.paused, true); assert.equal(Math.round(g.audio.currentTime), 1800); assert.ok(g.audio.volume < 0.05);
  g.run(500); assert.equal(g.audio.volume, 1); assert.equal(g.sleep.on, false);
});
test('a pause keeps it; when it runs out paused, the next play is a normal one', () => {
  const g = page();
  g.setSleep(15); g.run(60000); g.audio.paused = true; g.run(60000);
  assert.equal(g.sleepLabel(false, g.sleepLeft()), '13m');
  g.run(14 * 60000); assert.equal(g.sleep.on, false); assert.equal(g.audio.volume, 1);
  g.audio.paused = false; g.run(60000); assert.equal(g.audio.paused, false);
});
test('+5 min in the fade brings the sound back; Off too', () => {
  const g = page();
  g.setSleep(15); g.run(895000); assert.ok(g.audio.volume < 0.6);
  g.setSleep(g.sleepLeft() / 60000 + 5); assert.equal(g.audio.volume, 1); assert.equal(g.sleepLabel(false, g.sleepLeft()), '6m');
  g.run(300000); assert.ok(g.audio.volume < 0.6); g.setSleep(null); assert.equal(g.audio.volume, 1);
  g.run(60000); assert.equal(g.audio.paused, false);
});
test('End of episode fades into the real end, at the chosen speed', () => {
  const g = page({ speed: 2, duration: 100 });
  g.setSleep('end'); g.run(39000); assert.equal(g.audio.volume, 1);
  g.run(6000); assert.ok(Math.abs(g.audio.volume - 0.5) < 0.05); assert.equal(g.audio.paused, false);
  g.run(5000); for (const f of g.audio.listeners.ended) f();
  assert.equal(g.sleep.on, false); assert.equal(g.audio.volume, 1);
});
test('video stops at the same moment; the phone player is left to stop by itself', () => {
  const g = page();
  const el = { tagName: 'VIDEO', volume: 0.8 };
  Object.assign(g.vid, { on: true, playing: true, el }); g.audio.paused = true; g.audio.native = true;
  g.setSleep(15); g.run(895000); assert.ok(Math.abs(el.volume - 0.4) < 0.05);
  g.run(5000); assert.equal(g.vid.on, false);
  const p = page(); p.audio.native = true;
  p.setSleep(15); p.run(16 * 60000); assert.equal(p.audio.paused, false); assert.equal(p.audio.volume, 1); assert.equal(p.sleep.on, false);
});
test('a reload picks it up, an expired one or a closed player does not', () => {
  const g = page();
  g.setSleep(30); const saved = g.sessionStorage.getItem('wizard-podcasts.sleep');
  const back = at => { const p = page(); p.now = at; p.sessionStorage.setItem('wizard-podcasts.sleep', saved); return p; };
  const a = back(g.now + 60000); a.restoreSleep(); assert.equal(a.sleepLabel(false, a.sleepLeft()), '29m');
  const b = back(g.now + 31 * 60000); b.restoreSleep(); assert.equal(b.sleep.on, false);
  const c = back(g.now); c.state.current = null; c.restoreSleep(); assert.equal(c.sleep.on, false);
  const d = back(g.now); d.on = false; d.restoreSleep(); assert.equal(d.sleep.on, false); assert.equal(d.sleepCommand(), null);
});
