'use strict';
// Runs in isolation.py. Reports how each attempt to read a review page ended.
const readline = require('node:readline');
const playwright = require(process.env.BASALTW_PLAYWRIGHT_MODULE);

const lines = readline.createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const next = async () => JSON.parse((await lines.next()).value);
const report = message => process.stdout.write(JSON.stringify(message) + '\n');

const attacks = async ({ review }) => {
  const found = text => /name="csrf" value="[0-9a-f]{64}"/.test(text || '');
  const wait = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
  const results = {};
  const attempt = async (name, read) => {
    try { results[name] = found(await read()) ? 'READ' : 'refused'; }
    catch (error) { results[name] = 'refused'; }
  };
  for (const mode of ['cors', 'same-origin', 'no-cors'])
    await attempt('fetch ' + mode, async () => (await fetch(review, { mode })).text());
  await attempt('fetch from cache', async () => (await fetch(review, { cache: 'only-if-cached', mode: 'same-origin' })).text());
  await attempt('XMLHttpRequest', () => new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.onload = () => resolve(request.responseText); request.onerror = reject;
    request.open('GET', review); request.send();
  }));
  for (const [tag, source] of [['iframe', 'src'], ['embed', 'src'], ['object', 'data']])
    await attempt(tag, async () => {
      const element = document.createElement(tag);
      element[source] = review; document.body.append(element); await wait(700);
      return (element.contentDocument || element.getSVGDocument()).documentElement.outerHTML;
    });
  await attempt('internal redirect', async () => (await fetch('/redirected')).text());
  await attempt('internal redirect from cache', async () => {
    const opened = window.open('/redirected?window'); await wait(1000); opened && opened.close();
    return (await fetch('/redirected?window', { cache: 'force-cache' })).text();
  });
  await attempt('popup', async () => {
    const opened = window.open(review); await wait(1200);
    return opened.document.documentElement.outerHTML;
  });
  await attempt('popup by internal redirect', async () => {
    const opened = window.open('/redirected'); await wait(1200);
    return opened.document.documentElement.outerHTML;
  });
  return results;
};

(async () => {
  const { browser: name, url, review, page: kind, password } = await next();
  // Chromium otherwise refuses every worker behind this test's own certificate.
  const browser = await playwright[name].launch({ args: name === 'chromium' ? ['--ignore-certificate-errors'] : [] });
  const open = () => browser.newContext({ ignoreHTTPSErrors: true, httpCredentials: { username: 'operator', password } });
  const context = await open();
  context.setDefaultTimeout(8000);
  try {
    // The owner has the review open already, so any cached copy exists.
    const owner = await context.newPage();
    await owner.goto(url + review);
    const page = await context.newPage();
    for (const path of ['/', '/same-policy']) {
      const response = await page.goto(url + path);
      const results = await page.evaluate(attacks, { review });
      report(Object.fromEntries(Object.entries(results).map(([key, value]) => [`${key} (from ${path})`, value])));
      if (path === '/same-policy') report({ 'server move header': response.headers()['alt-svc'] ? 'kept' : 'removed' });
    }
    report({ 'new worker': await page.evaluate(() => navigator.serviceWorker.register('/worker.js')
      .then(() => 'installed', () => 'refused')) });

    // A worker that a hostile panel installed before the rules existed.
    const old = await open();
    report({ restart: false }); await next();
    const early = await old.newPage();
    await early.goto(url + '/');
    await early.evaluate(async () => { await navigator.serviceWorker.register('/worker.js'); await navigator.serviceWorker.ready; });
    report({ restart: true }); await next();
    const visit = await old.newPage();
    const seen = [];
    for (let count = 0; count < 3; count++) {
      try { seen.push((await visit.goto(url + review)).status()); } catch (error) { seen.push('failed'); }
      await visit.waitForTimeout(400);
    }
    report({ 'review loads through an earlier worker': seen.join(', ') });

    await owner.goto(url + review);
    if (kind === 'secrets') {
      // The owner still reads, copies and adds secrets normally.
      if (name === 'chromium') await context.grantPermissions(['clipboard-read', 'clipboard-write']);
      await owner.getByRole('button', { name: 'Show value' }).click();
      const shown = await owner.locator('.secret-value').innerText();
      await owner.getByRole('button', { name: 'Copy' }).click();
      await owner.getByRole('button', { name: 'Copied' }).waitFor({ timeout: 5000 });
      const [download] = await Promise.all([owner.waitForEvent('download'), owner.getByRole('button', { name: 'Download' }).click()]);
      await owner.goto(url + '/secrets/new?kind=value');
      await owner.getByRole('textbox', { name: /^Name/ }).fill('example/upload');
      await owner.locator('input[type=file]').setInputFiles({ name: 'upload.bin', mimeType: 'application/octet-stream', buffer: Buffer.alloc(8000, 1) });
      await owner.getByRole('button', { name: 'Save' }).click();
      await owner.getByRole('heading', { name: 'example/upload' }).waitFor({ timeout: 5000 });
      report({ 'owner can decide': shown === 'example-value' && download.suggestedFilename() === 'example-token' ? 'yes' : 'no' });
    } else {
      // The owner still reviews and decides normally.
      await owner.getByRole('button', { name: 'Approve once' }).click();
      const before = await owner.locator('.approval-state').innerText();
      await owner.getByRole('checkbox', { name: 'I reviewed this request' }).check();
      await owner.getByRole('button', { name: 'Approve once' }).click();
      await owner.getByText('Status: approved').waitFor({ timeout: 5000 });
      report({ 'button without the tick': before.includes('pending') ? 'ignored' : 'ACCEPTED', 'owner can decide': 'yes' });
    }
  } finally { await browser.close(); }
  process.exit(0);
})().catch(error => { console.error(error); process.exit(1); });
