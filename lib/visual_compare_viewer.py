"""Self-contained image comparison UI, with no runtime or network dependencies."""

from __future__ import annotations

import json


def render_viewer(before: dict, after: dict) -> str:
    payload = json.dumps({"before": before, "after": after}, ensure_ascii=True, allow_nan=False).replace("<", "\\u003c")
    return _HTML.replace("__CAPTURE_DATA__", payload)


def render_batch_viewer(batch: dict) -> str:
    payload = json.dumps(batch, ensure_ascii=True, allow_nan=False).replace("<", "\\u003c")
    return _HTML.replace("__CAPTURE_DATA__", payload)


_HTML = r'''<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Capture comparison</title>
<style>
:root { color-scheme: dark; font: 15px system-ui,sans-serif; background:#10161e; color:#e5edf5; }
body { margin:0; padding:24px; }
h1 { font-size:24px; margin:0 0 16px; }
header { display:flex; gap:20px; align-items:center; flex-wrap:wrap; margin-bottom:18px; }
label { display:flex; gap:8px; align-items:center; }
select,button { font:inherit; padding:6px 10px; background:#263445; color:inherit; border:1px solid #576a80; border-radius:5px; }
input[type=range] { accent-color:#58c5ce; width:120px; }
button:focus-visible,select:focus-visible,input:focus-visible,textarea:focus-visible,summary:focus-visible { outline:2px solid #a78bfa; outline-offset:3px; }
#batch { margin:0 0 20px; padding:16px; background:#17212d; border:1px solid #405166; border-radius:8px; }
#batch[hidden],#timeline[hidden] { display:none; }
#qualityGrid[hidden] { display:none; }
.toolbar { display:flex; gap:14px; flex-wrap:wrap; align-items:center; }
#pair { max-width:100%; }
#coverage { color:#ffce85; }
#notes { display:block; width:100%; box-sizing:border-box; margin:12px 0; background:#10161e; color:inherit; border:1px solid #576a80; padding:10px; font:inherit; }
#recordStatus,#stale { color:#ffce85; }
#shareUrl { width:100%; box-sizing:border-box; font:inherit; }
.grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:16px; }
.pane { border:1px solid #405166; border-radius:8px; overflow:hidden; background:#17212d; }
h2 { font-size:16px; padding:12px 16px; margin:0; border-bottom:1px solid #405166; }
.viewport { height:55vh; min-height:220px; overflow:auto; background:repeating-conic-gradient(#24303d 0% 25%,#1b2631 0% 50%) 50%/20px 20px; }
canvas { display:block; image-rendering:pixelated; }
pre { padding:14px 16px; margin:0; white-space:pre-wrap; overflow-wrap:anywhere; max-height:240px; overflow:auto; font-size:12px; }
#status { color:#b8cbdc; margin:14px 0; }
.metadata { border-top:1px solid #405166; }
summary { cursor:pointer; padding:10px 16px; font-size:12px; color:#b8cbdc; }
body[data-theme=t3] { background:#18181b; color:#e4e4e7; padding:12px; font-size:13px; }
body[data-theme=t3] h1 { font-size:18px; margin-bottom:12px; }
body[data-theme=t3] header { gap:10px; margin-bottom:10px; }
body[data-theme=t3] select,body[data-theme=t3] button { padding:4px 8px; background:#27272a; border-color:#52525b; }
body[data-theme=t3] input[type=range] { accent-color:#a78bfa; width:100px; }
body[data-theme=t3] #batch { margin-bottom:12px; padding:10px; background:#202023; border-color:#3f3f46; border-radius:6px; }
body[data-theme=t3] .toolbar { gap:10px; }
body[data-theme=t3] #notes { margin:8px 0; padding:8px; background:#18181b; border-color:#52525b; }
body[data-theme=t3] .grid { gap:10px; }
body[data-theme=t3] .pane { background:#202023; border-color:#3f3f46; border-radius:6px; }
body[data-theme=t3] h2 { padding:8px 10px; font-size:13px; border-color:#3f3f46; }
body[data-theme=t3] .metadata { border-color:#3f3f46; }
body[data-theme=t3] summary { padding:8px 10px; color:#a1a1aa; }
body[data-theme=t3] pre { padding:10px; font-size:11px; }
body[data-theme=t3] #status { margin:10px 0; color:#a1a1aa; }
body[data-theme=t3] .viewport { min-height:180px; background:repeating-conic-gradient(#27272a 0% 25%,#202023 0% 50%) 50%/20px 20px; }
@media(max-width:700px) { body { padding:12px; } .grid { grid-template-columns:1fr; } .viewport { height:35vh; } }
body[data-quality=on] .grid { grid-template-columns:minmax(0,1fr) minmax(0,1fr); }
body[data-quality=on] .viewport { height:28vh; min-height:110px; }
#qualityGrid { margin-bottom:10px; }
</style>
<body id="viewer" data-theme="t3">
<h1>Capture comparison</h1>
<section id="batch" hidden aria-label="Batch inspection">
  <div class="toolbar">
    <label>View <select id="pair"></select></label>
    <label>Detail <select id="crop"></select></label>
    <button id="previous" type="button">Previous</button><button id="next" type="button">Next</button>
    <button id="copyCrop" type="button">Copy link to this crop</button>
    <button id="quality" type="button" aria-pressed="false" hidden>Quality grid</button>
  </div>
  <input id="shareUrl" aria-label="Link to this crop" readonly hidden>
  <div id="timeline" class="toolbar" hidden aria-label="Transition sequence">
    <button id="play" type="button">Play</button>
    <label>Frame <input id="scrub" type="range" min="0" max="0" value="0" step="1"><output id="frameValue"></output></label>
    <span id="cadence"></span>
  </div>
  <p id="coverage"></p>
  <details id="changes"><summary id="changesSummary">Observed setting changes</summary><pre id="changesList"></pre></details>
  <label><input id="inspected" type="checkbox"> I inspected this view at this crop</label>
  <p id="stale" hidden></p>
  <label for="notes">Observations / unresolved issues</label>
  <textarea id="notes" rows="2"></textarea>
  <div class="toolbar"><button id="export" type="button">Download inspection record</button>
    <button id="import" type="button">Open inspection record</button><input id="recordFile" type="file" accept=".json,application/json" hidden>
    <span id="progress" role="status"></span>
  </div>
  <p id="recordStatus" role="status"></p>
  <details id="archived" hidden><summary>Notes for views no longer in this gallery</summary><pre id="archivedNotes"></pre></details>
</section>
<header>
  <label>Layout <select id="theme"><option value="t3">T3 compact</option><option value="roomy">Roomy</option></select></label>
  <label>Zoom <input id="zoom" type="range" min="1" max="400" step="1" value="100"><output id="zoomValue">100%</output></label>
  <button id="fit" type="button">Fit</button>
  <label>Compare <select id="mode"><option value="after">After</option><option value="overlay">Overlay</option><option value="difference">Difference</option></select></label>
  <label>After opacity <input id="opacity" type="range" min="0" max="100" value="50"><output id="opacityValue">50%</output></label>
  <label>Difference gain <input id="gain" type="range" min="1" max="8" value="1"><output id="gainValue">1×</output></label>
</header>
<p id="status" role="status">Loading captures…</p>
<p id="baselineStatus" role="status" hidden></p>
<div id="qualityGrid" class="grid" hidden aria-label="Baseline quality captures">
  <section class="pane"><h2 id="baselineBeforeTitle">Before · Baseline</h2><div id="baselineBeforeViewport" class="viewport"><canvas id="baselineBeforeCanvas" aria-label="Before baseline capture"></canvas></div></section>
  <section class="pane"><h2 id="baselineAfterTitle">After · Baseline</h2><div id="baselineAfterViewport" class="viewport"><canvas id="baselineAfterCanvas" aria-label="After baseline capture"></canvas></div></section>
</div>
<div class="grid">
  <section class="pane"><h2 id="beforeTitle">Before</h2><div id="beforeViewport" class="viewport"><canvas id="beforeCanvas" aria-label="Before capture"></canvas></div><details class="metadata"><summary>Before metadata</summary><pre id="beforeSettings" aria-label="Before capture settings"></pre></details></section>
  <section class="pane"><h2 id="afterTitle">After</h2><div id="afterViewport" class="viewport"><canvas id="afterCanvas" aria-label="After capture"></canvas></div><details class="metadata"><summary>After metadata</summary><pre id="afterSettings" aria-label="After capture settings"></pre></details></section>
</div>
<script type="application/json" id="captureData">__CAPTURE_DATA__</script>
<script>
'use strict';
const data = JSON.parse(document.getElementById('captureData').textContent);
const get = id => document.getElementById(id);
get('theme').addEventListener('change', () => { get('viewer').dataset.theme = get('theme').value; });
const beforeCanvas = get('beforeCanvas'), afterCanvas = get('afterCanvas');
const beforeViewport = get('beforeViewport'), afterViewport = get('afterViewport');
const baselineCanvases = [get('baselineBeforeCanvas'), get('baselineAfterCanvas')];
const baselineViewports = [get('baselineBeforeViewport'), get('baselineAfterViewport')];
let qualityGrid = false;
const viewports = () => qualityGrid ? [beforeViewport, afterViewport, ...baselineViewports] : [beforeViewport, afterViewport];
const canvases = () => qualityGrid ? [beforeCanvas, afterCanvas, ...baselineCanvases] : [beforeCanvas, afterCanvas];
function scrollToPosition(left, top) {
  for (const viewport of viewports()) { viewport.scrollLeft = left; viewport.scrollTop = top; }
}
function qualityLabel(label, capture, keys) {
  const values = keys.map(key => `${key}: ${JSON.stringify(capture.metadata[key]) ?? 'missing'}`);
  return [label, ...values].join(' · ');
}
let beforeImage, afterImage, delta, changed = 0, equalSize = false;
let pairData = data, loadRevision = 0;
const records = Object.create(null);
const load = capture => new Promise((resolve, reject) => {
  const image = new Image();
  image.onload = () => resolve(image);
  image.onerror = () => reject(new Error('Invalid PNG capture'));
  image.src = data.images ? data.images[capture.metadata.sha256] : capture.image;
});
function scale(value) {
  for (const canvas of canvases()) {
    canvas.style.width = `${canvas.width * value / 100}px`;
    canvas.style.height = `${canvas.height * value / 100}px`;
  }
  get('zoomValue').textContent = `${Math.round(value)}%`;
}
function paint() {
  if (!afterImage) return;
  const ctx = afterCanvas.getContext('2d');
  ctx.clearRect(0, 0, afterCanvas.width, afterCanvas.height);
  const mode = get('mode').value;
  if (mode === 'difference' && equalSize) {
    const gain = Number(get('gain').value);
    const output = ctx.createImageData(delta.width, delta.height);
    for (let i = 0; i < delta.data.length; i += 4) {
      output.data[i] = Math.min(255, delta.data[i] * gain);
      output.data[i + 1] = Math.min(255, delta.data[i + 1] * gain);
      output.data[i + 2] = Math.min(255, delta.data[i + 2] * gain);
      output.data[i + 3] = 255;
    }
    ctx.putImageData(output, 0, 0);
  } else if (mode === 'overlay' && equalSize) {
    ctx.drawImage(beforeImage, 0, 0);
    ctx.globalAlpha = Number(get('opacity').value) / 100;
    ctx.drawImage(afterImage, 0, 0);
    ctx.globalAlpha = 1;
  } else {
    ctx.drawImage(afterImage, 0, 0);
  }
  get('opacityValue').textContent = `${get('opacity').value}%`;
  get('gainValue').textContent = `${get('gain').value}×`;
  get('opacity').disabled = mode !== 'overlay';
  get('gain').disabled = mode !== 'difference';
  get('status').textContent = pairData.issues?.length ? `Incompatible observations: ${pairData.issues.join('; ')}. Side-by-side inspection only.` : equalSize
    ? `${beforeCanvas.width} × ${beforeCanvas.height} · ${changed.toLocaleString()} changed pixels (${(100 * changed / (delta.width * delta.height)).toFixed(2)}%) · scroll is synchronized`
    : `Capture sizes differ: ${beforeCanvas.width} × ${beforeCanvas.height} vs ${afterCanvas.width} × ${afterCanvas.height}. Overlay and difference require equal dimensions.`;
}
let syncing = false;
for (const source of [beforeViewport, afterViewport, ...baselineViewports]) {
  source.addEventListener('scroll', () => {
    const active = viewports();
    if (syncing || !active.includes(source) || active.every(target =>
      target.scrollLeft === source.scrollLeft && target.scrollTop === source.scrollTop)) return;
    syncing = true;
    scrollToPosition(source.scrollLeft, source.scrollTop);
    requestAnimationFrame(() => { syncing = false; });
  });
}
get('zoom').addEventListener('input', () => scale(Number(get('zoom').value)));
for (const id of ['mode', 'opacity', 'gain']) get(id).addEventListener('input', paint);
get('fit').addEventListener('click', () => {
  const widths = viewports().map((viewport, index) => viewport.clientWidth / canvases()[index].width);
  const value = Math.min(400, 100 * Math.min(...widths));
  get('zoom').value = String(Math.max(1, value));
  scale(Math.max(1, value));
});
async function showPair(pair, rect = null, preserveView = false, position = null, baseline = null) {
 const previousMode = get('mode').value, previousZoom = Number(get('zoom').value) || 100;
 const previousScroll = [beforeViewport.scrollLeft, beforeViewport.scrollTop];
 const revision = ++loadRevision;
 qualityGrid = Boolean(baseline);
 get('viewer').dataset.quality = qualityGrid ? 'on' : 'off';
 get('qualityGrid').hidden = !qualityGrid;
 get('baselineStatus').hidden = !baseline?.issues.length;
 get('baselineStatus').textContent = baseline?.issues.length ? `Baseline incompatible: ${baseline.issues.join('; ')}` : '';
 pairData = pair;
 beforeImage = afterImage = null;
 get('status').textContent = 'Loading captures…';
 get('inspected').disabled = true;
 try {
  const captures = [pair.before, pair.after, ...(baseline ? [baseline.before, baseline.after] : [])];
  const [before, after, ...references] = await Promise.all(captures.map(load));
  if (revision !== loadRevision) return;
  for (const [index, image] of [before, after, ...references].entries()) {
    const capture = captures[index];
    if (image.naturalWidth !== capture.metadata.width || image.naturalHeight !== capture.metadata.height) throw new Error('Decoded image dimensions differ from PNG header');
  }
  beforeImage = before; afterImage = after;
  changed = 0; delta = null;
  get('mode').value = position?.mode ?? (preserveView ? previousMode : 'after');
  if (position) {
    get('opacity').value = String(position.opacity);
    get('gain').value = String(position.gain);
  }
  for (const [canvas, image, capture, side] of [[beforeCanvas, before, pair.before, 'before'], [afterCanvas, after, pair.after, 'after']]) {
    canvas.width = image.naturalWidth; canvas.height = image.naturalHeight;
    canvas.getContext('2d').drawImage(image, 0, 0);
    const revision = side === 'before' ? 'Before' : 'After';
    get(`${side}Title`).textContent = qualityGrid ? qualityLabel(`${revision} · ${pair.variant ?? pair.label}`, capture, pair.quality_keys) :
      `${side === 'before' ? 'Before' : pair.variant ?? 'After'} · ${capture.label}`;
    get(`${side}Settings`).textContent = JSON.stringify(capture.metadata, null, 2);
  }
  equalSize = beforeCanvas.width === afterCanvas.width && beforeCanvas.height === afterCanvas.height && !pair.issues?.length;
  for (const [index, image] of references.entries()) {
    const canvas = baselineCanvases[index];
    canvas.width = image.naturalWidth; canvas.height = image.naturalHeight;
    canvas.getContext('2d').drawImage(image, 0, 0);
    const revision = index === 0 ? 'Before' : 'After';
    get(`baseline${revision}Title`).textContent = qualityLabel(`${revision} · Baseline`, captures[index + 2], pair.quality_keys);
  }
  if (!equalSize || qualityGrid) get('mode').value = 'after';
  get('mode').disabled = qualityGrid;
  for (const option of get('mode').options) option.disabled = (!equalSize || qualityGrid) && option.value !== 'after';
  if (equalSize) {
    const first = beforeCanvas.getContext('2d').getImageData(0, 0, beforeCanvas.width, beforeCanvas.height);
    const second = afterCanvas.getContext('2d').getImageData(0, 0, afterCanvas.width, afterCanvas.height);
    delta = afterCanvas.getContext('2d').createImageData(first.width, first.height);
    for (let i = 0; i < first.data.length; i += 4) {
      const alphaDifference = Math.abs(first.data[i + 3] - second.data[i + 3]);
      let differs = alphaDifference > 0;
      for (let channel = 0; channel < 3; channel++) {
        const difference = Math.abs(first.data[i + channel] - second.data[i + channel]);
        delta.data[i + channel] = Math.max(difference, alphaDifference);
        differs = differs || difference > 0;
      }
      if (differs) changed++;
      delta.data[i + 3] = 255;
    }
  }
  scale(100); paint();
  if (position) {
    get('zoom').value = String(position.zoom); scale(position.zoom);
    scrollToPosition(position.left, position.top);
  } else if (rect) {
    const [x,y,w,h] = rect;
    const value = Math.max(1, Math.min(400, 100 * Math.min(beforeViewport.clientWidth / w, afterViewport.clientWidth / w, beforeViewport.clientHeight / h, afterViewport.clientHeight / h)));
    get('zoom').value = String(value); scale(value);
    scrollToPosition(Math.max(0, (x + w / 2) * value / 100 - beforeViewport.clientWidth / 2),
      Math.max(0, (y + h / 2) * value / 100 - beforeViewport.clientHeight / 2));
  } else if (preserveView) {
    get('zoom').value = String(previousZoom); scale(previousZoom);
    scrollToPosition(...previousScroll);
  } else {
    get('zoom').value = '100';
    scrollToPosition(0, 0);
  }
  get('inspected').disabled = false;
  return true;
 } catch(error) {
  if (revision === loadRevision) {
    beforeImage = afterImage = null;
    for (const canvas of canvases()) canvas.getContext('2d').clearRect(0,0,canvas.width,canvas.height);
    get('status').textContent = error.message;
  }
  return false;
 }
}
if (data.pairs) {
  get('batch').hidden = false;
  document.querySelector('h1').textContent = data.title;
  document.title = data.title;
  get('coverage').textContent = data.missing_categories.length
    ? `Missing coverage categories: ${data.missing_categories.join(', ')}`
    : 'Review each view and crop.';
  const groups = new Map();
  for (const pair of data.pairs) {
    let parent = get('pair');
    if (pair.group) {
      if (!groups.has(pair.group)) {
        const group = document.createElement('optgroup'); group.label = pair.group;
        parent.append(group); groups.set(pair.group, group);
      }
      parent = groups.get(pair.group);
    }
    const option = document.createElement('option'); option.value = pair.id;
    option.textContent = [pair.category, pair.label, pair.variant, pair.issues.length ? 'incompatible' : null].filter(Boolean).join(' · ');
    parent.append(option);
    records[pair.id] = Object.fromEntries(['Full image', ...pair.crops.map(crop => crop.name)].map(name => [name, {inspected_at:null, notes:''}]));
  }
  get('pair').value = data.pairs[0].id;
  const currentPair = () => data.pairs.find(pair => pair.id === get('pair').value);
  const currentRecord = () => records[get('pair').value][get('crop').value];
  const frameIds = data.sequence ? (data.sequence.pair_ids ?? data.pairs.map(pair => pair.id)) : [];
  const currentFrame = () => frameIds.indexOf(get('pair').value);
  let pairLoad, previousPair, dirty = false, archived = [], gridRequested = false;
  function progress() {
    const all = Object.values(records).flatMap(Object.values);
    const stale = all.filter(record => record.needs_review).length;
    get('progress').textContent = `${all.filter(record => record.inspected_at).length} / ${all.length} views and crops inspected${stale ? ` · ${stale} need another look` : ''}`;
  }
  function selectCrop(preserveView = false, position = null) {
    const pair = currentPair(), record = currentRecord();
    get('shareUrl').hidden = true;
    get('inspected').checked = Boolean(record.inspected_at); get('notes').value = record.notes;
    get('stale').hidden = !record.needs_review;
    get('stale').textContent = record.needs_review ? 'The capture, linked baseline, or crop changed. Review this view again. The previous note is shown below.' : '';
    const baseline = data.pairs.find(item => item.id === pair.baseline_pair);
    get('quality').hidden = !baseline;
    get('quality').setAttribute('aria-pressed', String(Boolean(baseline && gridRequested)));
    pairLoad = showPair(pair, pair.crops.find(crop => crop.name === get('crop').value)?.rect, preserveView, position,
      gridRequested ? baseline : null);
    return pairLoad;
  }
  function selectPair(preserveView = false, crop = null, position = null) {
    const pair = currentPair(), oldCrop = get('crop').value;
    get('crop').replaceChildren();
    for (const name of ['Full image', ...pair.crops.map(crop => crop.name)]) {
      const option = document.createElement('option'); option.value = option.textContent = name; get('crop').append(option);
    }
    if (crop !== null && Object.hasOwn(records[pair.id], crop)) get('crop').value = crop;
    else if (pair.group && pair.group === previousPair?.group &&
        pair.crop_refs?.includes(oldCrop) && previousPair.crop_refs?.includes(oldCrop)) get('crop').value = oldCrop;
    previousPair = pair;
    const changes = pair.setting_changes ?? [];
    const observed = (change, side) => change[`${side}_json`] ?? '(missing)';
    get('changesSummary').textContent = changes.length ? `Observed setting changes (${changes.length})` : 'No observed setting changes';
    get('changesList').textContent = changes.map(change =>
      `${change.key}${change.planned ? ' (planned)' : ''}\n  Before: ${observed(change, 'before')}\n  After:  ${observed(change, 'after')}`
    ).join('\n\n');
    get('changes').hidden = !changes.length;
    if (frameIds.length) {
      const index = currentFrame();
      get('scrub').value = String(Math.max(0, index));
      get('frameValue').textContent = index < 0 ? 'Still view' : `${index + 1} / ${frameIds.length} · ${currentPair().label}`;
    }
    return selectCrop(preserveView, position);
  }
  function selectFrame(index) {
    get('pair').value = frameIds[index];
    return selectPair(true);
  }
  let playing = false, playbackTimer = null, playbackRevision = 0;
  function pause() {
    playing = false; playbackRevision++; clearTimeout(playbackTimer); get('play').textContent = 'Play';
  }
  function scheduleFrame() {
    const revision = playbackRevision;
    playbackTimer = setTimeout(async () => {
      if (!playing || revision !== playbackRevision) return;
      const next = currentFrame() + 1;
      if (next >= frameIds.length) { pause(); return; }
      const loaded = await selectFrame(next);
      if (revision !== playbackRevision) return;
      if (!loaded) { pause(); return; }
      scheduleFrame();
    }, 1000 / data.sequence.fps);
  }
  if (frameIds.length) {
    get('timeline').hidden = false;
    get('scrub').max = String(frameIds.length - 1);
    get('cadence').textContent = `${data.sequence.fps} fps requested · paired frames advance together; decode may slow playback`;
    get('play').addEventListener('click', async () => {
      if (playing) { pause(); return; }
      playing = true; get('play').textContent = 'Pause';
      const revision = ++playbackRevision;
      const index = currentFrame();
      const loaded = await (index < 0 || index === frameIds.length - 1 ? selectFrame(0) : pairLoad);
      if (revision !== playbackRevision) return;
      if (!loaded) { pause(); return; }
      scheduleFrame();
    });
    get('scrub').addEventListener('input', () => {
      pause(); selectFrame(Number(get('scrub').value));
    });
    document.addEventListener('visibilitychange', () => { if (document.hidden) pause(); });
  }
  get('pair').addEventListener('change', () => { pause(); selectPair(); });
  get('crop').addEventListener('change', () => { pause(); selectCrop(); });
  get('quality').addEventListener('click', () => { pause(); gridRequested = !gridRequested; selectCrop(); });
  for (const [id, offset] of [['previous', -1], ['next', 1]]) get(id).addEventListener('click', () => {
    pause();
    get('pair').selectedIndex = (get('pair').selectedIndex + offset + data.pairs.length) % data.pairs.length; selectPair();
  });
  get('inspected').addEventListener('change', () => {
    pause(); dirty = true;
    const record = currentRecord();
    record.inspected_at = get('inspected').checked ? new Date().toISOString() : null;
    if (record.inspected_at) { delete record.needs_review; get('stale').hidden = true; }
    progress();
  });
  get('notes').addEventListener('focus', pause);
  get('notes').addEventListener('input', () => { pause(); dirty = true; currentRecord().notes = get('notes').value; });
  function openCropLink() {
    const target = new URLSearchParams(location.hash.slice(1));
    const id = target.get('pair');
    if (id === null || !Object.hasOwn(records, id)) return false;
    pause(); gridRequested = target.get('grid') === '1'; get('pair').value = id; selectPair(false, target.get('crop'));
    return true;
  }
  window.addEventListener('hashchange', openCropLink);
  get('copyCrop').addEventListener('click', async () => {
    const fragment = new URLSearchParams({pair:get('pair').value,crop:get('crop').value});
    if (qualityGrid) fragment.set('grid', '1');
    const href = location.href.split('#')[0] + '#' + fragment;
    try {
      await navigator.clipboard.writeText(href);
      get('recordStatus').textContent = 'Crop link copied.';
    } catch {
      const field = get('shareUrl');
      field.hidden = false; field.value = href; field.focus(); field.select();
      get('recordStatus').textContent = 'Copy the selected crop link.';
    }
  });
  function restore(report) {
    if (report?.schema_version !== 1 || typeof report.batch_id !== 'string' ||
        !Array.isArray(report.pairs) || report.pairs.length > 256 ||
        (report.archived !== undefined && !Array.isArray(report.archived))) {
      throw new Error('Choose a version 1 gallery inspection record.');
    }
    const current = new Map(data.pairs.map(pair => [pair.id, pair]));
    const saved = new Map(report.pairs.map(pair => [pair?.id, pair]));
    if (saved.size !== report.pairs.length) throw new Error('Duplicate inspection pair ID.');
    const sameCaptures = (pair, prior) => Boolean(pair && prior &&
      pair.before.metadata.sha256 === prior.before_sha256 && pair.after.metadata.sha256 === prior.after_sha256);
    const sameCrop = (pair, prior, name) => name === 'Full image' || report.batch_id === data.batch_id ||
      JSON.stringify(pair.crops.find(crop => crop.name === name)?.rect) ===
        JSON.stringify(Array.isArray(prior.crops) ? prior.crops.find(crop => crop?.name === name)?.rect : undefined);
    const updates = new Map(), archivedNotes = [...(report.archived ?? [])];
    for (const prior of report.pairs) {
      if (typeof prior?.id !== 'string' || !prior.views ||
          typeof prior.views !== 'object' || Array.isArray(prior.views) || Object.keys(prior.views).length > 33) {
        throw new Error('Invalid inspection pair or view list.');
      }
      const pair = current.get(prior.id), views = Object.create(null);
      // Older records include the baseline captures but have no explicit link.
      const baselineId = pair?.baseline_pair ?? null;
      const savedBaselineId = Object.hasOwn(prior, 'baseline_pair') ? prior.baseline_pair : baselineId;
      const baseline = current.get(baselineId), savedBaseline = saved.get(savedBaselineId);
      const sameLink = baselineId === savedBaselineId && (baselineId === null || sameCaptures(baseline, savedBaseline));
      const sameImages = sameCaptures(pair, prior);
      for (const [name, item] of Object.entries(prior.views)) {
        if (typeof item?.notes !== 'string' || (item.inspected_at !== null &&
            (typeof item.inspected_at !== 'string' || !Number.isFinite(Date.parse(item.inspected_at))))) {
          throw new Error('Invalid inspection note or timestamp.');
        }
        if (!pair || !Object.hasOwn(records[pair.id], name)) {
          if (item.inspected_at || item.notes) archivedNotes.push({pair:prior.id, crop:name, notes:item.notes});
          continue;
        }
        const matchingView = sameImages && sameCrop(pair, prior, name) && sameLink &&
          (baselineId === null || sameCrop(baseline, savedBaseline, name));
        const stale = item.needs_review === true || !matchingView && Boolean(item.inspected_at || item.notes);
        views[name] = {notes:item.notes, inspected_at:stale ? null : item.inspected_at};
        if (stale) views[name].needs_review = true;
      }
      updates.set(prior.id, views);
    }
    if (archivedNotes.length > 8448 || archivedNotes.some(item =>
        typeof item?.pair !== 'string' || typeof item.crop !== 'string' || typeof item.notes !== 'string')) {
      throw new Error('Invalid archived review notes.');
    }
    if (dirty && !window.confirm('Replace the unsaved notes in this tab with the opened record?')) return;
    pause();
    for (const pair of data.pairs) for (const name of Object.keys(records[pair.id])) {
      records[pair.id][name] = updates.get(pair.id)?.[name] ?? {inspected_at:null, notes:''};
    }
    archived = archivedNotes;
    get('archived').hidden = !archived.length;
    get('archivedNotes').textContent = archived.map(item => `${item.pair} / ${item.crop}\n${item.notes}`).join('\n\n');
    const position = report.position;
    if (current.has(position?.pair_id)) {
      get('pair').value = position.pair_id;
      gridRequested = position.grid === true;
      const savedView = [position.zoom, position.left, position.top].every(Number.isFinite) &&
        position.zoom >= 1 && position.zoom <= 400 && position.left >= 0 && position.top >= 0 ? {
          ...position,
          mode:['overlay', 'difference'].includes(position.mode) ? position.mode : 'after',
          opacity:Number.isInteger(position.opacity) && position.opacity >= 0 && position.opacity <= 100 ? position.opacity : 50,
          gain:Number.isInteger(position.gain) && position.gain >= 1 && position.gain <= 8 ? position.gain : 1,
        } : null;
      selectPair(false, position.crop ?? null, savedView);
    } else selectPair();
    dirty = false;
    progress();
    get('recordStatus').textContent = 'Inspection record opened.';
  }
  get('import').addEventListener('click', () => get('recordFile').click());
  get('recordFile').addEventListener('change', async () => {
    const file = get('recordFile').files[0];
    get('recordFile').value = '';
    if (!file) return;
    try {
      if (file.size > 64 * 1024 * 1024) throw new Error('Inspection record exceeds 64 MiB.');
      restore(JSON.parse(await file.text()));
    } catch(error) {
      get('recordStatus').textContent = `Could not open inspection record. ${error.message}`;
    }
  });
  get('export').addEventListener('click', () => {
    const report = {schema_version:1, batch_id:data.batch_id, sequence:data.sequence, exported_at:new Date().toISOString(), visual_correctness:'unverified', expected_categories:data.expected_categories, missing_categories:data.missing_categories,
      position:{pair_id:get('pair').value, crop:get('crop').value, zoom:Number(get('zoom').value),
        left:beforeViewport.scrollLeft, top:beforeViewport.scrollTop, grid:qualityGrid, mode:get('mode').value,
        opacity:Number(get('opacity').value), gain:Number(get('gain').value)}, archived,
      pairs:data.pairs.map(pair => ({id:pair.id, group:pair.group, variant:pair.variant, setting_changes:pair.setting_changes,
        baseline_pair:pair.baseline_pair ?? null,
        before_sha256:pair.before.metadata.sha256, after_sha256:pair.after.metadata.sha256, crops:pair.crops,
        issues:pair.issues, views:records[pair.id]}))};
    const url = URL.createObjectURL(new Blob([JSON.stringify(report,null,2)], {type:'application/json'}));
    const anchor = document.createElement('a'); anchor.href = url; anchor.download = 'inspection.json'; anchor.click(); setTimeout(() => URL.revokeObjectURL(url),1000);
    dirty = false;
  });
  if (!openCropLink()) selectPair();
  progress();
} else showPair(data);
</script>
</body>
</html>
'''
