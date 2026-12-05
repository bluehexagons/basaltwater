// Offline UI contract: switching pairs/crops, incompatible modes and manual records.
'use strict';
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const html = fs.readFileSync(0, 'utf8');
assert.match(html, /<body id="viewer" data-theme="t3">/);
assert.equal((html.match(/<details class="metadata">/g) || []).length, 2, 'Capture metadata should start collapsed');
const payload = html.match(/id="captureData">([\s\S]*?)<\/script>/)[1];
const data = JSON.parse(payload);
const script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
class Element {
  constructor(id) {
    this.id = id; this.value = ''; this.children = []; this.handlers = {}; this.checked = false; this.style = {}; this.dataset = {};
    this.clientWidth = 600; this.clientHeight = 300; this.scrollLeft = this.scrollTop = 0;
    this.width = this.height = 4;
  }
  get options() { return this.children.flatMap(child => child.id === 'optgroup' ? child.options : [child]); }
  get selectedIndex() { return this.options.findIndex(child => child.value === this.value); }
  set selectedIndex(index) { this.value = this.options[index].value; }
  append(child) { this.children.push(child); if (this.children.length === 1) this.value = child.value; }
  replaceChildren() { this.children = []; this.value = ''; }
  addEventListener(event, handler) { this.handlers[event] = handler; }
  setAttribute(name, value) { this[name] = value; }
  click() { if (this.id === 'a') downloaded = this; else this.handlers.click?.(); }
  focus() {}
  select() {}
  getContext() {
    return {clearRect() {}, drawImage() {}, putImageData() {}, createImageData: (w,h) => ({width:w,height:h,data:new Uint8ClampedArray(w*h*4)}),
      getImageData: (x,y,w,h) => ({width:w,height:h,data:new Uint8ClampedArray(w*h*4)})};
  }
}
const elements = new Map();
const get = id => { if (!elements.has(id)) elements.set(id, new Element(id)); return elements.get(id); };
get('captureData').textContent = payload;
for (const value of ['after','overlay','difference']) { const el = new Element(); el.value = value; get('mode').append(el); }
get('opacity').value = '50'; get('gain').value = '1';
let downloaded, blob, copied, timerId = 0;
let deferDecode = false;
const pendingImages = [];
const timers = new Map(), documentHandlers = {};
const context = {document:{getElementById:get, querySelector:get, createElement:tag => new Element(tag),
  addEventListener:(event, handler) => { documentHandlers[event] = handler; }},
  Image:class {
    constructor() { this.naturalWidth = this.naturalHeight = 4; }
    set src(value) {
      assert.match(value, /^data:image\/png;base64,/);
      if (deferDecode) pendingImages.push(this);
      else Promise.resolve().then(() => this.onload());
    }
  },
  Blob, URL:{createObjectURL(value) { blob = value; return 'blob:test'; }, revokeObjectURL() {}},
  URLSearchParams, location:{href:'file:///private/index.html', hash:''},
  navigator:{clipboard:{writeText: async value => { copied = value; }}},
  window:{addEventListener:(event, handler) => { documentHandlers[event] = handler; }, confirm:() => true},
  requestAnimationFrame:fn => fn(), setTimeout:fn => { timers.set(++timerId, fn); return timerId; },
  clearTimeout:id => timers.delete(id), Uint8ClampedArray};
vm.runInNewContext(script, context);
const flush = () => new Promise(resolve => setImmediate(resolve));
const loadRecord = async value => {
  get('recordFile').files = [new Blob([JSON.stringify(value)])];
  await get('recordFile').handlers.change(); await flush();
};
(async () => {
  await flush();
  const variant = data.pairs.find(pair => pair.baseline_pair);
  if (variant) {
    get('pair').value = variant.id; get('pair').handlers.change(); await flush();
    assert.equal(get('quality').hidden, false);
    get('quality').click(); await flush();
    assert.equal(get('qualityGrid').hidden, false);
    assert.equal(get('mode').disabled, true);
    assert.match(get('baselineBeforeTitle').textContent, /Before · Baseline · contrast: 4/);
    assert.match(get('afterTitle').textContent, /After · Low contrast · contrast: 1/);
    get('crop').selectedIndex = 1; get('crop').handlers.change(); await flush();
    get('zoom').value = '175'; get('zoom').handlers.input();
    assert.equal(get('baselineAfterCanvas').style.width, get('afterCanvas').style.width);
    get('baselineAfterViewport').scrollLeft = 11; get('baselineAfterViewport').handlers.scroll();
    assert.equal(get('beforeViewport').scrollLeft, 11);
    get('notes').value = 'grid note'; get('notes').handlers.input();
    get('inspected').checked = true; get('inspected').handlers.change();
    get('export').click();
    const review = JSON.parse(await blob.text());
    assert.equal(review.pairs.find(pair => pair.id === variant.id).baseline_pair, variant.baseline_pair);
    await loadRecord(review);
    assert.equal(get('qualityGrid').hidden, false);
    assert.equal(get('inspected').checked, true);
    const baselineReview = review.pairs.find(pair => pair.id === variant.baseline_pair);
    baselineReview.before_sha256 = 'old-baseline';
    await loadRecord(review);
    assert.equal(get('inspected').checked, false);
    assert.equal(get('notes').value, 'grid note');
    assert.match(get('stale').textContent, /linked baseline/);
    delete review.pairs.find(pair => pair.id === variant.id).baseline_pair;
    await loadRecord(review);
    assert.equal(get('inspected').checked, false);
    assert.equal(get('notes').value, 'grid note');
    get('quality').click(); await flush();
    assert.equal(get('qualityGrid').hidden, true);
    assert.equal(get('mode').disabled, false);
    return;
  }
  get('theme').value = 'roomy'; get('theme').handlers.change();
  assert.equal(get('viewer').dataset.theme, 'roomy');
  get('theme').value = 't3'; get('theme').handlers.change();
  assert.equal(get('viewer').dataset.theme, 't3');
  assert.equal(get('inspected').disabled, false, get('status').textContent);
  assert.equal(get('inspected').checked, false);
  get('inspected').checked = true; get('inspected').handlers.change();
  get('notes').value = 'junction protrudes'; get('notes').handlers.input();
  get('crop').selectedIndex = 1; get('crop').handlers.change(); await flush();
  assert.equal(get('inspected').checked, false);
  get('next').click(); await flush();
  assert.match(get('status').textContent, /Incompatible/);
  assert.equal(get('mode').options[1].disabled, true);
  if (data.pairs[1].group) {
    assert.equal(get('pair').children[0].label, data.pairs[1].group);
    assert.equal(get('crop').value, 'attachment');
    assert.match(get('afterTitle').textContent, /High contrast/);
    assert.match(get('changesList').textContent, /contrast \(planned\)\n  Before: 1\n  After:  1\.0\n/);
    assert.match(get('changesList').textContent, /quality/);
  }
  get('previous').click(); await flush();
  assert.equal(get('mode').options[1].disabled, false);
  if (data.pairs[1].group) {
    assert.equal(get('crop').value, 'attachment');
    get('crop').selectedIndex = 0; get('crop').handlers.change(); await flush();
  }
  assert.equal(get('inspected').checked, true);
  assert.equal(get('notes').value, 'junction protrudes');
  get('export').click();
  const record = JSON.parse(await blob.text());
  assert.equal(downloaded.download, 'inspection.json');
  assert.ok(record.pairs[0].views['Full image'].inspected_at);
  assert.equal(record.pairs[0].views.attachment.inspected_at, null);
  assert.deepEqual(record.pairs[1].setting_changes, data.pairs[1].setting_changes);
  assert.equal(record.pairs[1].setting_changes.find(change => change.key === 'contrast').after_json, '1.0');
  assert.equal(record.visual_correctness, 'unverified');
  assert.deepEqual(record.expected_categories, data.expected_categories);
  assert.deepEqual(record.missing_categories, data.missing_categories);
  assert.deepEqual(record.sequence, data.sequence ?? undefined);
  get('crop').selectedIndex = 1; get('crop').handlers.change(); await flush();
  get('zoom').value = '144'; get('zoom').handlers.input();
  get('mode').value = 'difference'; get('gain').value = '4'; get('opacity').value = '75'; get('mode').handlers.input();
  get('beforeViewport').scrollLeft = 18; get('beforeViewport').scrollTop = 31;
  get('notes').value = 'detail note'; get('notes').handlers.input();
  get('inspected').checked = true; get('inspected').handlers.change();
  get('export').click();
  const resume = JSON.parse(await blob.text());
  get('next').click(); await flush();
  await loadRecord(resume);
  assert.equal(get('pair').value, data.pairs[0].id);
  assert.equal(get('crop').value, 'attachment');
  assert.equal(get('notes').value, 'detail note');
  assert.equal(get('zoom').value, '144');
  assert.equal(get('afterViewport').scrollTop, 31);
  assert.equal(get('mode').value, 'difference');
  assert.equal(get('gain').value, '4');
  assert.equal(get('opacity').value, '75');
  assert.equal(get('inspected').checked, true);
  resume.pairs[0].after_sha256 = 'old-capture';
  await loadRecord(resume);
  assert.equal(get('notes').value, 'detail note');
  assert.equal(get('inspected').checked, false);
  assert.equal(get('stale').hidden, false);
  assert.match(get('progress').textContent, /need another look/);
  await get('copyCrop').handlers.click();
  assert.match(copied, /^file:\/\/\/private\/index\.html#pair=/);
  get('next').click(); await flush();
  context.location.hash = copied.slice(copied.indexOf('#'));
  documentHandlers.hashchange(); await flush();
  assert.equal(get('pair').value, data.pairs[0].id);
  assert.equal(get('crop').value, 'attachment');
  get('crop').selectedIndex = 0; get('crop').handlers.change(); await flush();
  const exportTimers = [...timers.entries()];
  for (const [id, cleanup] of exportTimers) { timers.delete(id); cleanup(); }
  if (data.sequence) {
    const frames = data.sequence.pair_ids ?? data.pairs.map(pair => pair.id);
    assert.equal(get('timeline').hidden, false);
    assert.equal(get('scrub').max, String(frames.length - 1));
    if (data.sequence.pair_ids) assert.equal(get('frameValue').textContent, 'Still view');
    get('zoom').value = '150'; get('zoom').handlers.input();
    get('mode').value = 'overlay'; get('mode').handlers.input();
    get('play').click();
    assert.equal(get('play').textContent, 'Pause');
    await flush();
    assert.equal(get('pair').value, frames[0]);
    // Ignore the export's URL cleanup timer and advance playback once.
    const frameTimer = Math.max(...timers.keys());
    const tick = timers.get(frameTimer); timers.delete(frameTimer); await tick(); await flush();
    assert.equal(get('pair').value, frames[1]);
    assert.equal(get('scrub').value, '1');
    assert.equal(get('zoom').value, '150');
    assert.equal(get('mode').value, 'after'); // incompatible frame disables overlay
    assert.equal(get('inspected').checked, false); // playback never marks inspection
    const endTimer = Math.max(...timers.keys());
    const finish = timers.get(endTimer); timers.delete(endTimer); await finish();
    assert.equal(get('play').textContent, 'Play');
    assert.equal(get('pair').value, frames[1]);
    get('scrub').value = '0'; get('scrub').handlers.input(); await flush();
    assert.equal(get('play').textContent, 'Play');
    assert.equal(get('pair').value, frames[0]);
    assert.equal(get('zoom').value, '150');
    get('play').click(); context.document.hidden = true; documentHandlers.visibilitychange();
    assert.equal(get('play').textContent, 'Play');
    context.document.hidden = false;

    // Starting during a scrub must wait for both PNGs before scheduling playback.
    const timersBeforePlay = timers.size;
    deferDecode = true;
    get('scrub').handlers.input();
    get('play').click();
    assert.equal(pendingImages.length, 2);
    await flush();
    assert.equal(timers.size, timersBeforePlay);
    pendingImages.shift().onload();
    await flush();
    assert.equal(timers.size, timersBeforePlay);
    pendingImages.shift().onload();
    await flush();
    assert.equal(timers.size, timersBeforePlay + 1);
    get('play').click();

    // A bad frame at Play must leave its decode error visible and cancel playback.
    get('scrub').handlers.input();
    get('play').click();
    pendingImages.shift().onerror();
    pendingImages.shift().onload();
    await flush();
    assert.equal(get('status').textContent, 'Invalid PNG capture');
    assert.equal(get('play').textContent, 'Play');
    assert.equal(timers.size, timersBeforePlay);
  }
  process.stdout.write('Batch UI contract passed\n');
})().catch(error => { console.error(error); process.exitCode = 1; });
