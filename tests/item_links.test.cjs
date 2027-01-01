// node --test tests/item_links.test.cjs (wizard-os#2017): what a link to one episode or show does in the page.
const test = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const src = fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8');
const code = src.slice(src.indexOf('function openLinked() {'), src.indexOf('(async function start() {'));

function page() {
  const log = [], on = {};
  const c = vm.createContext({
    location: { hash: '', pathname: '/wizard-podcasts/', search: '?tab=feed' }, openView: (...a) => log.push(a),
    history: { state: null, replaceState(_s, _t, url) { log.url = url; c.location.hash = ''; } },
    window: { addEventListener: (k, f) => { on[k] = f; } },
  });
  vm.runInContext(code, c);
  return { log, tap: (hash, cold) => { c.location.hash = hash; return cold ? c.openLinked() : on.hashchange(); } };
}

test('a link opens exactly that episode or show, cold and while Podcasts is open, once', () => {
  const p = page();
  assert.equal(p.tap('#episode=12', true), true);
  p.tap('#show=3');
  assert.deepEqual([...p.log], [['episode', 12], ['show', 3]]);
  assert.equal(p.log.url, '/wizard-podcasts/?tab=feed', 'the address loses the link, so a reload never opens it again');
  assert.equal(p.tap('', true), false);
});

test('anything else in the address is left alone', () => {
  const p = page();
  for (const bad of ['#episode=', '#episode=1x', '#show=-1', '#other=1', '#episode=1234567890123']) assert.equal(p.tap(bad, true), false, bad);
  assert.equal(p.log.length, 0);
});
