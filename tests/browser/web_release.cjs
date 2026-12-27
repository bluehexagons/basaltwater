'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require(process.argv[2]);
const origin = process.argv[3];

async function rehearse(browser) {
  const errors = [];
  const freshPage = async (width = 1280, height = 900) => {
    const page = await browser.newPage({viewport: {width, height}});
    page.setDefaultTimeout(5000);
    page.on('pageerror', error => errors.push(error.message));
    return page;
  };
  const size = (page, pattern) => page.evaluate(pattern => performance.getEntriesByType('resource')
    .filter(r => new RegExp(pattern).test(r.name)).reduce((sum, r) => sum + r.encodedBodySize, 0), pattern);
  const phone = await freshPage(320, 640);
  await phone.goto(origin);
  await phone.locator('img').first().evaluate(img => img.decode());
  assert(await phone.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert(await phone.locator('img').first().evaluate(img => img.currentSrc.endsWith('/shore-small.svg')));
  const small = await size(phone, '/shore-small[.]svg$');
  assert(small > 0);
  await phone.keyboard.press('Tab');
  await phone.keyboard.press('Enter');
  await phone.waitForURL('**/#pools');
  await phone.close();

  // Resizing the first page would fetch the wide image before the second navigation.
  const page = await freshPage();
  await page.goto(origin);
  await page.locator('img').first().evaluate(img => img.decode());
  assert(await page.locator('img').first().evaluate(img => img.currentSrc.endsWith('/shore-wide.svg')));
  const wide = await size(page, '/shore-wide[.]svg$');
  assert(small < wide);

  const app = origin + '/app/';
  await page.goto(app + 'eager.html');
  await page.locator('main[data-ready]').waitFor();
  const eager = await size(page, '[.]js$');
  await page.goto(app + 'details');
  await page.getByRole('heading', {name: 'Draft details'}).waitFor();
  await page.getByText('Continue editing').click();
  const input = page.getByRole('textbox');
  await input.fill('First draft');
  await page.getByRole('link', {name: 'Draft details'}).click();
  await page.goBack();
  assert(await input.evaluate(el => document.activeElement === el));
  await page.reload();
  await page.locator('main[data-ready]').waitFor();
  assert.equal(await input.inputValue(), 'First draft');
  await page.route('**/api/echo?*', route => route.fulfill({status: 503}), {times: 1});
  await page.getByText('Save', {exact: true}).click();
  const retry = page.getByRole('button', {name: 'Retry'});
  await retry.waitFor();
  assert(await retry.evaluate(el => document.activeElement === el));
  assert.equal(await input.inputValue(), 'First draft');
  await retry.click();
  await page.getByText('Saved on this device.').waitFor();
  let release;
  const held = new Promise(resolve => { release = resolve; });
  await page.route('**/api/echo?*', async route => {
    await held;
    await route.continue();
  });
  const request = page.waitForRequest('**/api/echo?*');
  await page.getByRole('button', {name: 'Save'}).click();
  await request;
  await input.fill('Later draft');
  release();
  await page.getByText('Earlier version saved.', {exact: false}).waitFor();
  await page.reload();
  await page.locator('main[data-ready]').waitFor();
  assert.equal(await input.inputValue(), 'Later draft');
  await page.close();

  // Keep routing/interception out of this fresh profile so the HTTP cache is active.
  const tab = await freshPage();
  await tab.goto(app);
  const draft = tab.getByRole('textbox');
  await tab.locator('main[data-ready]').waitFor();
  const deferred = await size(tab, '[.]js$');
  assert(deferred > 0 && deferred < eager);
  console.log('Cold encoded body bytes', {small, wide, deferred, eager});
  await draft.fill('Low tide');
  assert(!await tab.evaluate(() => performance.getEntriesByType('resource').some(r => r.name.includes('/details-'))));
  await tab.goto(app);
  assert(await tab.evaluate(() => performance.getEntriesByType('resource').some(
    r => r.name.includes('/editor-') && r.decodedBodySize > 0 && r.transferSize === 0)));
  // The working directory belongs to the disposable Nginx fixture.
  fs.renameSync('app', 'previous');
  fs.renameSync('next', 'app');
  await tab.getByRole('link', {name: 'Draft details'}).click();
  await tab.getByRole('button', {name: 'Reload'}).click();
  await tab.getByRole('heading', {name: 'Updated draft details'}).waitFor();
  assert.equal(await tab.locator('blockquote').textContent(), 'Low tide');
  assert.equal(await tab.title(), 'Field notes, revised');
  assert(await tab.evaluate(() => performance.getEntriesByType('resource').some(
    r => r.name.includes('/shared-') && r.decodedBodySize > 0 && r.transferSize === 0)));
  await tab.getByText('Continue editing').click();
  assert.equal(await draft.inputValue(), 'Low tide');
  assert.deepEqual(errors, []);
}

(async () => {
  const browser = await chromium.launch({executablePath: chromium.executablePath(), headless: true});
  try { await rehearse(browser); }
  finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
