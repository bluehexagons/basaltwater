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
  click() { if (this.id === 'a') downloaded = this; else this.handlers.click?.(); }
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
let downloaded, blob, timerId = 0;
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
  requestAnimationFrame:fn => fn(), setTimeout:fn => { timers.set(++timerId, fn); return timerId; },
  clearTimeout:id => timers.delete(id), Uint8ClampedArray};
vm.runInNewContext(script, context);
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await flush();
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
