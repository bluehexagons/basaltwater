'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const crypto = require('node:crypto');
const { execFileSync, spawn } = require('node:child_process');
const modulePath = process.env.BASALTW_PLAYWRIGHT_MODULE;
const { test: base, expect } = require(require(path.join(modulePath, 'package.json')).name === '@playwright/test' ? modulePath : path.join(modulePath, 'test'));
const fixture = JSON.parse(fs.readFileSync(process.env.BASALTW_BROWSER_FIXTURE, 'utf8'));
const urls = fixture.urls;

function trust(directory, additionalCA) {
  fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
  execFileSync('certutil', ['-N', '--empty-password', '-d', `sql:${directory}`]);
  execFileSync('certutil', ['-A', '-d', `sql:${directory}`, '-n', 'Disposable fixture CA', '-t', 'C,,', '-i', fixture.ca]);
  if (additionalCA) execFileSync('certutil', ['-A', '-d', `sql:${directory}`, '-n', 'Disposable development CA', '-t', 'C,,', '-i', additionalCA]);
}

const test = base.extend({
  developmentSurface: [null, { option: true }],
  developmentHttps: [false, { option: true }],
  developmentServer: async ({ developmentSurface, developmentHttps }, use) => {
    if (!developmentSurface) { await use(null); return; }
    const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'basaltwater-specialized-watch-'));
    const watched = path.join(temporary, 'extra.css');
    fs.writeFileSync(watched, 'initial');
    const args = [path.join(__dirname, '../../scripts/panel_dev.py'), '--port', '0', '--surface', developmentSurface, '--watch', watched];
    if (developmentHttps) args.push('--https');
    if (['desktop', 'console'].includes(developmentSurface)) args.push('--guacamole-assets', process.env.BASALTW_BROWSER_GUACAMOLE_ASSETS);
    const server = spawn(process.env.BASALTW_BROWSER_PYTHON, args,
      { cwd: path.join(__dirname, '../..'), stdio: ['ignore', 'pipe', 'pipe'] });
    let stdout = '', stderr = '', stateDirectory;
    server.stdout.on('data', chunk => { stdout += chunk; });
    server.stderr.on('data', chunk => { stderr += chunk; });
    const exited = new Promise(resolve => server.once('exit', resolve));
    try {
      await expect.poll(() => {
        stateDirectory = stdout.match(/Temporary state: ([^\r\n]+)/)?.[1];
        return !!stateDirectory && fs.existsSync(path.join(stateDirectory, 'ready.json'));
      }, { timeout: 30000, message: 'Specialized development server starts' }).toBe(true);
      const settings = JSON.parse(fs.readFileSync(path.join(stateDirectory, 'settings.json')));
      const generation = () => {
        try { return JSON.parse(fs.readFileSync(path.join(stateDirectory, 'ready.json'))).generation; }
        catch { return null; }
      };
      await use({ ...settings, watched, generation,
        ca: settings.https ? path.join(stateDirectory, 'certificates/ca.crt') : null,
        restart: async action => {
          const previous = generation();
          await action();
          await expect.poll(() => { const current = generation(); return !!current && current !== previous; }, { timeout: 20000 }).toBe(true);
        } });
    } finally {
      server.kill('SIGTERM');
      const stopped = await Promise.race([exited.then(() => true), new Promise(resolve => setTimeout(() => resolve(false), 15000))]);
      if (!stopped) server.kill('SIGKILL');
      fs.rmSync(temporary, { recursive: true, force: true });
      expect(stopped, 'Specialized supervisor and worker stop gracefully').toBe(true);
      if (stateDirectory) expect(fs.existsSync(stateDirectory), 'Specialized disposable state removed').toBe(false);
      expect(stderr, 'No specialized worker exceptions').toBe('');
    }
  },
  context: async ({ playwright, browserName, developmentServer, javaScriptEnabled }, use, info) => {
    const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'basaltwater-browser-profile-'));
    const profile = path.join(directory, 'profile');
    let context;
    try {
      trust(browserName === 'firefox' ? profile : path.join(directory, '.pki/nssdb'), developmentServer?.ca);
      const type = playwright[browserName];
      context = await type.launchPersistentContext(profile, {
        headless: process.env.BASALTW_BROWSER_HEADED !== '1', executablePath: type.executablePath(),
        chromiumSandbox: true,
        env: { ...process.env, HOME: directory },
        args: browserName === 'chromium' ? ['--disable-features=NativeNotifications'] : [],
        viewport: { width: 1440, height: 900 },
        javaScriptEnabled,
        httpCredentials: { username: developmentServer?.username || fixture.username,
          password: developmentServer?.password || fixture.password },
        extraHTTPHeaders: { 'X-Fixture-Engine': browserName },
        ignoreHTTPSErrors: false,
        firefoxUserPrefs: { 'security.enterprise_roots.enabled': false },
      });
      await context.tracing.start({ screenshots: true, snapshots: true });
      await info.attach('browser-context', { body: JSON.stringify({ engine: browserName,
        browser_version: context.browser().version(), playwright_version: require(path.join(process.env.BASALTW_PLAYWRIGHT_MODULE, 'package.json')).version,
        context: 'disposable persistent profile', network_origin: 'host', boundary: fixture.boundary }), contentType: 'application/json' });
      await use(context);
    } finally {
      try {
        if (context) {
          try {
            if (info.status !== info.expectedStatus) {
              for (const [index, page] of context.pages().entries())
                await page.screenshot({ path: info.outputPath(`failure-${index}.png`), fullPage: true }).catch(() => {});
            }
            if (info.status !== info.expectedStatus || process.env.BASALTW_BROWSER_TRACE === '1')
              await context.tracing.stop({ path: info.outputPath('trace.zip') });
            else await context.tracing.stop();
          } finally { await context.close(); }
        }
      } finally {
        fs.rmSync(directory, { recursive: true, force: true });
      }
    }
  },
  diagnostics: [async ({ page, context, developmentServer }, use, info) => {
    const allowed = new Set();
    const expectedConsole = [];
    const errors = [];
    const failures = [];
    const downloads = new Set();
    const optional = [];
    const cancelledStatus = [];
    const developmentOrigins = new Set(developmentServer ? [developmentServer.url] : []);
    const authChallenges = new Set();
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (!['127.0.0.1', 'localhost'].includes(url.hostname)) {
        errors.push(`Unexpected external request: ${url.origin}`);
        return route.abort();
      }
      return route.continue();
    });
    page.on('pageerror', error => errors.push(`Page error: ${error.message}`));
    page.on('console', message => {
      if (message.type() === 'error' && !allowed.has(message.location().url)
          && !expectedConsole.some(prefix => message.text().includes(prefix))) errors.push(`Console: ${message.text()}`);
    });
    page.on('requestfailed', request => {
      failures.push({ url: request.url(), method: request.method(), error: request.failure()?.errorText });
    });
    page.on('download', download => downloads.add(download.url()));
    page.on('response', response => {
      if (response.status() === 401 && /^Basic /i.test(response.headers()['www-authenticate'] || '')) {
        authChallenges.add(response.url());
        return;
      }
      if (response.ok()) authChallenges.delete(response.url());
      if (response.status() >= 400 && !allowed.has(response.url())) errors.push(`HTTP ${response.status()}: ${response.url()}`);
    });
    await use({ allowed, expectedConsole, developmentOrigins });
    for (const failure of failures) {
      // The status controller cancels passive reads on navigation, pause and
      // hidden tabs. status.spec.cjs verifies cancellation and resumption.
      const panelStatus = /^\/api\/panel\/v1\/(host|web|audit|proxmox|agents|storage|services)$/.test(new URL(failure.url).pathname);
      // Navigation can also supersede the development-only reload script or its status read.
      const url = new URL(failure.url);
      const developmentRefresh = developmentOrigins.has(url.origin) &&
        ['/__dev__/status', '/__dev__/reload.js'].includes(url.pathname);
      if (failure.method === 'GET' && (panelStatus || developmentRefresh) && /ERR_ABORTED|NS_BINDING_ABORTED/.test(failure.error)) {
        cancelledStatus.push(failure);
        continue;
      }
      // Browsers abort the document navigation when handing it to the
      // download manager. The download test independently verifies completion.
      if (new URL(failure.url).pathname === '/favicon.svg' && /ERR_ABORTED|NS_BINDING_ABORTED/.test(failure.error)) {
        optional.push(failure);
        continue;
      }
      if (!allowed.has(failure.url) && !(downloads.has(failure.url) && /ERR_ABORTED|NS_BINDING_ABORTED/.test(failure.error)))
        errors.push(`Failed request: ${failure.url} ${failure.error}`);
    }
    for (const url of authChallenges) {
      if (new URL(url).pathname === '/favicon.svg') optional.push({ url, issue: 'optional favicon authentication challenge' });
      else errors.push(`Unresolved authentication challenge: ${url}`);
    }
    await info.attach('optional-favicon-diagnostics', { body: JSON.stringify(optional), contentType: 'application/json' });
    await info.attach('cancelled-status-reads', { body: JSON.stringify(cancelledStatus), contentType: 'application/json' });
    await info.attach('required-request-and-console-errors', { body: JSON.stringify(errors), contentType: 'application/json' });
    expect(errors, 'No unexpected console errors or failed required requests').toEqual([]);
  }, { auto: true }],
});

async function switchPanelScenario(page, dev, scenario) {
  const toolbar = page.locator('#panel-development');
  await toolbar.getByLabel('Scenario').selectOption(scenario);
  await dev.restart(() => toolbar.getByRole('button', { name: 'Switch scenario' }).click());
  // Worker readiness can precede the browser finishing the redirected dashboard.
  await expect(toolbar).toHaveAttribute('data-generation', dev.generation());
  await page.waitForLoadState('load');
  await expect(toolbar.getByLabel('Scenario')).toHaveValue(scenario);
}

async function postForm(page, destination, fields) {
  const url = new URL(destination, page.url()).href;
  const response = page.waitForResponse(response => response.url() === url && response.request().method() === 'POST');
  const navigation = page.waitForNavigation({ waitUntil: 'domcontentloaded' });
  await page.evaluate(({ destination, fields }) => {
    const form = document.createElement('form');
    form.method = 'POST';
    form.action = destination;
    for (const [name, value] of Object.entries(fields)) {
      const input = document.createElement('input');
      input.type = 'hidden'; input.name = name; input.value = value;
      form.appendChild(input);
    }
    document.body.appendChild(form);
    form.requestSubmit();
  }, { destination, fields });
  const result = await response;
  await navigation;
  return { status: result.status() };
}

test('panel navigation, keyboard focus, layout, theme and disclosures', async ({ page }) => {
  await page.goto(urls.panel);
  await expect(page.getByRole('heading', { name: 'Browser fixture', exact: true })).toBeVisible();
  const skip = page.getByRole('link', { name: 'Skip to content' });
  await expect(skip).toHaveCSS('clip-path', 'inset(50%)');
  await page.keyboard.press('Tab');
  await expect(skip).toBeFocused();
  await expect(skip).toHaveCSS('clip-path', 'none');
  await expect(skip).toBeInViewport();
  await page.keyboard.press('Enter');
  await expect(page.locator('#main')).toBeFocused();
  await expect(skip).toHaveCSS('clip-path', 'inset(50%)');
  await expect(page.getByRole('meter', { name: 'Memory used' })).toHaveAttribute('value', '42');
  expect((await page.locator('.host-overview').evaluate(element => getComputedStyle(element).gridTemplateColumns)).split(' ')).toHaveLength(3);
  const summary = page.locator('.trust-disclosure > summary');
  await summary.focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('.trust-disclosure')).toHaveAttribute('open', '');
  const backgrounds = [];
  for (const colorScheme of ['light', 'dark']) {
    await page.emulateMedia({ colorScheme });
    backgrounds.push(await page.locator('body').evaluate(element => getComputedStyle(element).backgroundColor));
    for (const width of [1440, 780, 390]) {
      await page.setViewportSize({ width, height: 900 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${colorScheme}, ${width}px`).toBe(true);
      await expect(page.getByRole('heading', { name: 'Browser fixture', exact: true })).toBeVisible();
    }
  }
  expect(backgrounds[0]).not.toEqual(backgrounds[1]);
  const sections = page.getByRole('navigation', { name: 'Dashboard sections' });
  const jump = sections.getByRole('button', { name: 'On this page' });
  await jump.focus();
  await page.keyboard.press('Enter');
  await expect(sections.getByRole('link', { name: 'System overview' })).toBeVisible();
  await page.keyboard.press('Tab');
  await page.keyboard.press('Escape');
  await expect(jump).toBeFocused();
  await expect(jump).toHaveAttribute('aria-expanded', 'false');
  await jump.click();
  await sections.getByRole('link', { name: 'System audit log' }).click();
  await expect(page.locator('#audit-heading')).toBeInViewport();
  await page.getByRole('link', { name: 'Back to sections' }).click();
  await expect(sections).toBeFocused();
  await page.locator('.nav-mobile > summary').focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('.nav-mobile')).toHaveAttribute('open', '');
  await page.getByRole('navigation', { name: 'Panel sections' }).getByRole('link', { name: 'Local service status' }).click();
  await page.getByRole('button', { name: 'Load local service status' }).click();
  await expect(page.getByText('Synthetic service', { exact: true })).toBeVisible();
});

test('certificate shortcuts open details, select browser scripts and focus output', async ({ page }) => {
  await page.goto(urls.panel);
  const disclosure = page.locator('.trust-disclosure');
  await expect(disclosure).not.toHaveAttribute('open', '');
  const output = page.getByRole('textbox', { name: 'Certificate installation script' });
  await page.getByRole('button', { name: 'CachyOS · Chrome', exact: true }).click();
  await expect(disclosure).toHaveAttribute('open', '');
  await expect(output).toBeFocused();
  await expect(output).toHaveValue(/^ssh -n \S+ basaltwater-web ca --install-script arch --browser chromium \| sh$/);
  await page.locator('[data-trust-method]').selectOption('http');
  await expect(output).toHaveValue(/certutil -A/);
  await expect(output).toHaveValue(/^bash -c /);
  await page.locator('[data-trust-method]').selectOption('file');
  await page.getByRole('button', { name: 'CachyOS · Firefox', exact: true }).click();
  await expect(output).toBeFocused();
  await expect(output).toHaveValue(/Authorities > Import/);
  await expect(output).toHaveValue(/cp -- "\$certificate_file"/);
  await page.getByRole('button', { name: 'Windows · Edge / Chrome', exact: true }).click();
  await expect(page.locator('[data-trust-browser]')).toBeHidden();
  await expect(output).toHaveValue(/Copy-Item -LiteralPath \$CertificateFile/);
  await expect(output).not.toHaveValue(/Invoke-WebRequest/);
  await page.setViewportSize({ width: 320, height: 900 });
  await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
});

test.describe('certificate installation without JavaScript', () => {
  test.use({ javaScriptEnabled: false });

  test('local file installers are reachable from Certificate trust', async ({ page }) => {
    await page.goto(urls.panel);
    const disclosure = page.locator('.trust-disclosure');
    await disclosure.locator(':scope > summary').click();
    const summary = disclosure.getByText('Install from a local certificate file', { exact: true });
    await summary.click();
    const local = summary.locator('..');
    const windows = local.locator('.platform-script').filter({ has: page.getByRole('heading', { name: 'Windows PowerShell' }) });
    await expect(windows.locator('pre')).toBeVisible();
    await expect(windows.locator('pre')).toContainText('Copy-Item -LiteralPath $CertificateFile');
    await expect(windows.locator('pre')).not.toContainText('Invoke-WebRequest');
    const arch = local.locator('.platform-script').filter({ has: page.getByRole('heading', { name: 'Arch Linux / CachyOS' }) });
    await arch.getByText('Firefox', { exact: true }).click();
    await expect(arch.locator('details[open] pre')).toContainText('Authorities > Import');
  });
});

test('panel retired updater rejection and CA download', async ({ page, diagnostics }, info) => {
  await page.goto(urls.panel);
  diagnostics.allowed.add(urls.panel + '/actions/t3-update');
  expect((await postForm(page, '/actions/t3-update', { csrf: 'forged' })).status).toBe(404);
  await page.goto(urls.panel);
  await page.locator('.trust-disclosure > summary').click();
  const downloadEvent = page.waitForEvent('download');
  await page.getByRole('link', { name: 'Download VM CA certificate' }).click();
  const download = await downloadEvent;
  expect(await download.failure()).toBeNull();
  const filename = info.outputPath('downloaded-fixture-ca.crt');
  await download.saveAs(filename);
  expect(fs.readFileSync(filename).equals(fs.readFileSync(fixture.ca))).toBe(true);
  const digest = crypto.createHash('sha256').update(fs.readFileSync(filename)).digest('hex');
  await expect(page.locator('.fingerprint')).toContainText(digest);
});

test('pairing Secure cookie, nonce reuse rejection and fragment redirect', async ({ page, context, diagnostics }) => {
  await page.goto(urls.pairing + '/devices');
  const nonce = await page.locator('input[name=nonce]').first().inputValue();
  const cookie = (await context.cookies(urls.pairing)).find(cookie => cookie.name === 'basaltwater_pairing_nonce');
  expect(cookie).toMatchObject({ value: nonce, httpOnly: true, secure: true, sameSite: 'Strict' });
  await page.getByRole('button', { name: 'Pair this browser', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Continue in T3 Code' })).toBeVisible();
  const link = await page.getByRole('link', { name: 'Pair this browser with T3 Code' }).getAttribute('href');
  await page.getByRole('link', { name: 'Pair this browser with T3 Code' }).click();
  await expect(page).toHaveURL(urls.pairing + '/pair#token=fixture-token');
  await expect(page.getByRole('heading', { name: 'Synthetic destination' })).toBeVisible();
  diagnostics.allowed.add(urls.pairing + '/pair/t3code');
  expect((await postForm(page, '/pair/t3code', { nonce, intent: 'current' })).status).toBe(403);
  expect(link).toBe(urls.pairing + '/pair#token=fixture-token');
  // The production open-browser page submits a real form automatically.
  await page.goto(urls.pairing);
  await expect(page).toHaveURL(urls.pairing + '/pair#token=fixture-token');
});

test('approval real form origin, forged token, decision and replay rejection', async ({ page, browserName, diagnostics }) => {
  const identifier = (browserName === 'chromium' ? 'a' : 'b').repeat(32);
  const url = urls.approval + '/requests/' + identifier;
  await page.goto(url);
  await page.getByText('Technical details and request context', { exact: true }).click();
  await expect(page.getByText('Synthetic browser test <untrusted>', { exact: false })).toBeVisible();
  const digest = await page.locator('input[name=digest]').inputValue();
  const csrf = await page.locator('input[name=csrf]').inputValue();
  diagnostics.allowed.add(url);
  expect((await postForm(page, url, { csrf: 'forged', digest, decision: 'approve', confirm: '1' })).status).toBe(409);
  await page.goto(urls.panel + '/project/');
  expect((await postForm(page, url, { csrf, digest, decision: 'approve', confirm: '1' })).status).toBe(409);
  await page.goto(url);
  const submitted = page.waitForResponse(response => response.url() === url && response.request().method() === 'POST');
  await page.getByRole('checkbox', { name: 'I reviewed this request', exact: true }).check();
  await page.getByRole('button', { name: 'Approve once', exact: true }).click();
  expect((await submitted).status()).toBe(303);
  await expect(page.getByRole('button', { name: 'Approve once', exact: true })).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Refresh request status', exact: true })).toBeVisible();
  expect((await postForm(page, url, { csrf, digest, decision: 'approve', confirm: '1' })).status).toBe(409);
});

test('approval denial and expiry reject subsequent decisions', async ({ page, browserName, diagnostics }) => {
  const denial = (browserName === 'chromium' ? 'c' : 'd').repeat(32);
  const expiry = (browserName === 'chromium' ? 'e' : 'f').repeat(32);
  for (const [identifier, decision] of [[denial, 'deny'], [expiry, 'expire']]) {
    const url = urls.approval + '/requests/' + identifier;
    await page.goto(url);
    const csrf = await page.locator('input[name=csrf]').inputValue();
    const digest = await page.locator('input[name=digest]').inputValue();
    if (decision === 'deny') {
      const response = page.waitForResponse(response => response.url() === url && response.request().method() === 'POST');
      await page.getByRole('button', { name: 'Deny', exact: true }).click();
      expect((await response).status()).toBe(303);
      await expect(page.locator('.approval-state')).toHaveText('Status: denied');
    } else {
      // Change only this synthetic broker's clock boundary after rendering a
      // valid form. The production handler must reject its now-expired request.
      expect((await page.request.post(urls.approval + '/__fixture__/expire/' + identifier)).status()).toBe(200);
    }
    diagnostics.allowed.add(url);
    expect((await postForm(page, url, { csrf, digest, decision: 'approve', confirm: '1' })).status).toBe(409);
    const recovery = page.getByRole('link', { name: 'Check request status', exact: true });
    await expect(recovery).toHaveAttribute('href', '/requests/' + identifier);
    const checked = page.waitForResponse(response => response.url() === url && response.request().method() === 'GET');
    await recovery.click();
    expect((await checked).status()).toBe(200);
    await expect(page.getByRole('button', { name: 'Approve once', exact: true })).toHaveCount(0);
    await expect(page.locator('.approval-state')).toHaveText(`Status: ${decision === 'deny' ? 'denied' : 'expired'}`);
  }
});

test('authentication and invalid HTTPS remain rejected', async ({ page, playwright, diagnostics }) => {
  // Python 3.13 and other strict clients require CA/leaf key-usage extensions.
  execFileSync('openssl', ['verify', '-x509_strict', '-CAfile', fixture.ca,
    path.join(path.dirname(fixture.ca), 'server.crt')]);
  const anonymous = await playwright.request.newContext({ ignoreHTTPSErrors: false });
  try {
    for (const origin of [urls.panel, urls.pairing, urls.approval]) expect((await anonymous.get(origin + '/')).status()).toBe(401);
  } finally { await anonymous.dispose(); }
  diagnostics.allowed.add(urls.invalid + '/');
  await expect(page.goto(urls.invalid + '/')).rejects.toThrow(/CERT|SSL|certificate|SEC_ERROR/i);
});

test('pairing and approval narrow layout with enlarged text', async ({ page, browserName }) => {
  const identifier = (browserName === 'chromium' ? '1' : '2').repeat(32);
  for (const url of [urls.pairing + '/devices', urls.approval + '/requests/' + identifier]) {
    await page.goto(url);
    await page.setViewportSize({ width: 390, height: 900 });
    await page.addStyleTag({ content: 'html { font-size: 200%; }' });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), url).toBe(true);
    if (url.startsWith(urls.approval)) {
      await expect(page.getByRole('button', { name: 'Approve once', exact: true })).toBeVisible();
      await expect(page.locator('pre').filter({ hasText: 'x'.repeat(512) }).first()).toBeVisible();
    }
  }
});

test('Guacamole embed/session boundary with disposable protocol service', async ({ page, diagnostics }) => {
  test.skip(!urls.guacamole, 'Pinned Guacamole assets missing; integration coverage remains unqualified');
  await page.goto(urls.guacamole + '/desktop/');
  await page.getByRole('button', { name: 'Check desktop status' }).click();
  await expect(page.locator('#desktop-status')).toContainText('running');
  await page.getByLabel('Unix account password').fill('synthetic-no-real-login');
  await page.getByRole('button', { name: 'Connect to desktop', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Take control', exact: true })).toBeEnabled();
  expect(await page.locator('#password').inputValue()).toBe('');
  await expect(page.locator('#screen canvas').first()).toBeVisible();
  await expect.poll(() => page.locator('#screen canvas').first().evaluate(canvas =>
    Array.from(canvas.getContext('2d').getImageData(10, 10, 1, 1).data))).toEqual([64, 128, 192, 255]);
  await page.getByRole('button', { name: 'Take control', exact: true }).click();
  await expect(page.getByRole('button', { name: 'You have control' })).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('button', { name: 'Observe only', exact: true }).click();
  await expect(page.locator('#status')).toContainText('Observing only');
  await page.getByRole('button', { name: 'Disconnect browser session' }).click();
  await expect(page.getByRole('button', { name: 'Connect to desktop', exact: true })).toBeEnabled();
  await expect(page.locator('#screen')).toBeEmpty();
  diagnostics.allowed.add(urls.guacamole + '/desktop/session');
  const rejected = await page.evaluate(async () => (await fetch('/desktop/session', { method: 'POST',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ csrf: 'forged', password: 'fixture' }) })).status);
  expect(rejected).toBe(403);
});

test('panel development forms, scenarios, reload, reset and cleanup', async ({ page, diagnostics }) => {
  test.setTimeout(90000);
  const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'basaltwater-panel-watch-'));
  const watched = path.join(temporary, 'extra.css');
  fs.writeFileSync(watched, 'initial');
  const server = spawn(process.env.BASALTW_BROWSER_PYTHON,
    [path.join(__dirname, '../../scripts/panel_dev.py'), '--port', '0', '--watch', watched],
    { cwd: path.join(__dirname, '../..'), stdio: ['ignore', 'pipe', 'pipe'] });
  let stdout = '';
  let stderr = '';
  let stateDirectory;
  server.stdout.on('data', chunk => { stdout += chunk; });
  server.stderr.on('data', chunk => { stderr += chunk; });
  const exited = new Promise(resolve => server.once('exit', resolve));
  try {
    await expect.poll(() => {
      stateDirectory = stdout.match(/Temporary state: ([^\r\n]+)/)?.[1];
      return stateDirectory && fs.existsSync(path.join(stateDirectory, 'ready.json'));
    }, { timeout: 30000, message: 'Development server starts' }).toBe(true);
    const settings = JSON.parse(fs.readFileSync(path.join(stateDirectory, 'settings.json')));
    diagnostics.developmentOrigins.add(new URL(settings.url).origin);
    const authorization = 'Basic ' + Buffer.from(`${settings.username}:${settings.password}`).toString('base64');
    // Use this disposable server's credentials without modifying the fixture login.
    await page.route(settings.url + '/**', route => route.continue({ headers: { ...route.request().headers(), authorization } }));
    const status = async () => (await page.request.get(settings.url + '/__dev__/status', { headers: { authorization } })).json();
    const generation = async () => (await status()).generation;
    const waitForRestart = async previous => {
      await expect.poll(generation, { timeout: 20000 }).not.toBe(previous);
    };
    const t3Health = page.getByRole('region', { name: 'T3 Code', exact: true });
    for (const width of [1440, 320]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(settings.url);
      if (width === 320) await page.addStyleTag({ content: 'html { font-size: 200%; }' });
      await expect(t3Health.getByText('Running', { exact: true })).toBeVisible();
      await expect(t3Health.getByText('0.1.14', { exact: true })).toBeVisible();
      await expect(t3Health.getByText('Upstream responding', { exact: true })).toBeVisible();
      await expect(t3Health.locator('time')).toHaveCount(2);
      await expect(t3Health.getByRole('link', { name: 'Open T3 Code ↗', exact: true }))
        .toHaveAttribute('href', 'https://coding.example.test:8445/');
      expect(await t3Health.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      await t3Health.getByRole('link', { name: 'T3 service diagnostics', exact: true }).click();
      await expect(page.getByLabel('Service', { exact: true })).toHaveValue('t3code.service');
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(settings.url + '/agents?view=tasks');
    const sample = page.getByRole('article', { name: 'Example inspection', exact: true });
    await sample.getByRole('button', { name: 'Run once', exact: true }).click();
    await page.waitForLoadState('load');
    await expect.poll(async () => {
      await page.reload();
      return sample.getByRole('link', { name: 'View latest result', exact: true }).count();
    }).toBe(1);
    await sample.getByRole('link', { name: 'View latest result', exact: true }).click();
    await expect(page.locator('.agent-run[open]')).toContainText('Synthetic execution; no provider was contacted');
    await page.goto(settings.url + '/agents?view=t3');
    const workspace = page.getByRole('link', { name: 'Open T3 Code ↗', exact: true });
    await expect(workspace).toHaveAttribute('href', 'https://coding.example.test:8445/');
    await expect(workspace).toHaveAttribute('rel', 'noopener noreferrer');
    await expect(workspace).toHaveAttribute('target', '_blank');
    await expect(page.getByText('Manage T3 updates in its environment settings.', { exact: false })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Update T3 Code', exact: true })).toHaveCount(0);
    for (const route of ['/agents', '/agents?view=tasks', '/agent-tools', '/agent-inbox', '/maintenance-agent', '/admin', '/publishing',
                         '/services?load=1', '/jobs?load=1', '/logs?load=1', '/credentials']) {
      const response = await page.goto(settings.url + route);
      expect(response.status(), route).toBe(200);
      await expect(page.locator('#panel-development')).toBeVisible();
      await page.setViewportSize({ width: 320, height: 900 });
      await page.addStyleTag({ content: 'html { font-size: 200%; }' });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), route).toBe(true);
    }
    await page.setViewportSize({ width: 390, height: 900 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.setViewportSize({ width: 1440, height: 900 });
    const identity = page.locator('#git-identity > details > summary');
    if (await page.getByLabel('Author name', { exact: true }).isHidden()) await identity.click();
    diagnostics.allowed.add(settings.url + '/actions/credentials/identity');
    await page.getByLabel('Author name', { exact: true }).fill('Browser <Developer>');
    await page.getByLabel('Author email', { exact: true }).fill('browser@example.test');
    await page.getByRole('button', { name: 'Save commit identity' }).click();
    await expect(page.getByRole('alert')).toBeFocused();
    await expect(page.getByLabel('Author name')).toHaveAttribute('aria-invalid', 'true');
    await expect(page.getByLabel('Author email')).not.toHaveAttribute('aria-invalid', 'true');
    await page.keyboard.press('Tab');
    await expect(page.getByLabel('Author name')).toBeFocused();
    await expect(page.getByLabel('Author name')).toHaveValue('Browser <Developer>');
    await expect(page.getByLabel('Author email')).toHaveValue('browser@example.test');
    await page.getByLabel('Author name').fill('Browser Developer');
    await page.getByRole('button', { name: 'Save commit identity' }).click();
    await expect(page.getByLabel('Author name', { exact: true })).toHaveValue('Browser Developer');
    let previous = await generation();
    fs.writeFileSync(watched, 'reload once');
    await waitForRestart(previous);
    await expect.poll(() => page.locator('#panel-development').getAttribute('data-generation')).toBe(await generation());
    await expect(page.getByLabel('Author name', { exact: true })).toHaveValue('Browser Developer');

    // A code reload preserves unsaved edits and offers a deliberate refresh.
    await page.getByLabel('Author name', { exact: true }).fill('Unsaved developer');
    previous = await generation();
    fs.writeFileSync(watched, 'reload twice');
    await waitForRestart(previous);
    await expect(page.locator('#panel-reload')).toBeVisible();
    await expect(page.getByLabel('Author name', { exact: true })).toHaveValue('Unsaved developer');
    await page.locator('#panel-reload').click();
    await expect(page.getByLabel('Author name', { exact: true })).toHaveValue('Browser Developer');

    const toolbar = page.locator('#panel-development');
    previous = await generation();
    await toolbar.getByRole('button', { name: 'Reset sample data' }).click();
    await page.waitForLoadState('load');
    await waitForRestart(previous);
    await page.goto(settings.url + '/credentials');
    await expect(page.getByLabel('Author name', { exact: true })).toHaveValue('Development Operator');
    for (const scenario of ['minimal', 'empty', 'degraded']) {
      previous = await generation();
      await toolbar.getByLabel('Scenario').selectOption(scenario);
      await toolbar.getByRole('button', { name: 'Switch scenario' }).click();
      await page.waitForLoadState('load');
      await waitForRestart(previous);
      await expect(toolbar).toHaveAttribute('data-generation', await generation());
      await expect(toolbar.getByLabel('Scenario')).toHaveValue(scenario);
      if (scenario === 'minimal') await expect(page.locator('.sidebar a[href="/agents"]')).toHaveCount(0);
      if (scenario === 'empty') {
        await page.goto(settings.url + '/agent-inbox');
        await expect(page.getByText('No unread messages.', { exact: true })).toBeVisible();
      }
      if (scenario === 'degraded') {
        await expect(page.getByRole('meter', { name: 'Memory used' })).toHaveAttribute('value', '94');
        await expect(t3Health.getByText('Failed', { exact: true })).toBeVisible();
        await expect(t3Health.getByText('Upstream not responding', { exact: true })).toBeVisible();
        await expect(t3Health.getByRole('link', { name: 'T3 access help', exact: true })).toHaveAttribute('href', '/agents?view=t3');
      }
    }
    expect(stderr, 'No development worker exceptions').toBe('');
    // Leave the page before shutdown so background reload polling stops cleanly.
    await page.goto(urls.panel);
  } finally {
    server.kill('SIGTERM');
    const stopped = await Promise.race([exited.then(() => true), new Promise(resolve => setTimeout(() => resolve(false), 15000))]);
    if (!stopped) server.kill('SIGKILL');
    fs.rmSync(temporary, { recursive: true, force: true });
    expect(stopped, 'Supervisor and worker stop gracefully').toBe(true);
    if (stateDirectory) expect(fs.existsSync(stateDirectory), 'Disposable state removed').toBe(false);
  }
});

test.describe('development gallery', () => {
  test.use({ developmentSurface: 'panel' });

  test('shared controls retain focus, contrast cues and reflow at double text size', async ({ page, developmentServer: dev }, info) => {
    await page.goto(dev.url + '/');
    await page.getByRole('link', { name: 'Component gallery' }).click();
    const gallery = page.locator('.samples');
    await expect(gallery).toBeVisible();
    const email = gallery.getByLabel('Author email');
    await expect(email).toHaveAccessibleDescription(/Enter an address/);
    await page.emulateMedia({ colorScheme: 'dark' });
    await page.screenshot({ path: info.outputPath('gallery-dark.png'), fullPage: true });
    await page.emulateMedia({ forcedColors: 'active' });
    await email.focus();
    await page.keyboard.press('Tab');
    const save = gallery.getByRole('button', { name: 'Save changes' });
    await expect(save).toBeFocused();
    await expect(save).toHaveCSS('outline-style', 'solid');
    await page.setViewportSize({ width: 320, height: 720 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await gallery.locator('summary').click();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320);
    for (const control of await gallery.locator('button, input, select, summary').all()) {
      const box = await control.boundingBox();
      expect(box.height).toBeGreaterThanOrEqual(44);
      expect(box.x + box.width).toBeLessThanOrEqual(320);
    }
  });
});

test.describe('admin controls', () => {
  test.use({ developmentSurface: 'panel', javaScriptEnabled: false });

  // The development panel starts with one sample script approval.
  const expectOnlySampleRequest = async page => {
    const requests = page.getByRole('region', { name: 'Privilege approvals', exact: true }).locator('li');
    await expect(requests).toHaveCount(1);
    await expect(requests).toContainText('Privileged script: /bin/sh');
  };

  test('whole tasks open focused reviews, cancellation creates no request, and timing fits enlarged text', async ({ page, developmentServer: dev }, info) => {
    const adminPosts = [];
    page.on('request', request => {
      if (request.method() === 'POST') adminPosts.push(request.url());
    });

    await page.goto(dev.url + '/admin');
    await expect(page.getByRole('heading', { name: 'Admin controls', exact: true })).toBeVisible();
    await expect(page.getByRole('region', { name: 'Privilege approvals', exact: true })).toHaveCount(0);
    await page.getByRole('heading', { name: 'Check web configuration', exact: true }).click();
    await expect(page).toHaveURL(dev.url + '/approvals/admin/check-web');
    await expect(page.getByRole('heading', { name: 'Check web configuration', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Approve check web configuration', exact: true })).toBeVisible();
    await expect(page.locator('.approval-details')).not.toHaveAttribute('open', '');
    await expect(page.getByRole('heading', { name: 'Power', exact: true })).toHaveCount(0);
    await page.getByRole('link', { name: 'Cancel', exact: true }).click();
    await expect(page).toHaveURL(dev.url + '/admin');
    await page.getByRole('navigation', { name: 'Administration views' }).getByRole('link', { name: 'Requests', exact: true }).click();
    await expectOnlySampleRequest(page);
    await page.getByRole('link', { name: 'Refresh status', exact: true }).click();
    await expect(page).toHaveURL(dev.url + '/admin?view=requests');
    expect(adminPosts).toEqual([]);

    await page.goto(dev.url + '/admin');
    const restart = page.locator('a.admin-action-link').filter({ has: page.getByRole('heading', { name: 'Restart host', exact: true }) });
    await restart.focus();
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(dev.url + '/approvals/admin/reboot');
    await page.evaluate(() => { document.getElementById('panel-development').style.display = 'none'; });
    await expect(page.getByRole('radio', { name: /In 5 seconds/ })).toBeChecked();
    await expect(page.getByRole('radio', { name: /Warn users/ })).not.toBeChecked();
    await page.getByRole('heading', { name: 'Restart host', exact: true }).click();
    await page.screenshot({ path: info.outputPath('restart-review-desktop.png'), fullPage: true });
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await expect(page.getByRole('heading', { name: 'Restart host', exact: true })).toBeVisible();
    await page.getByRole('radio', { name: /Warn users/ }).check();
    await expect(page.getByRole('radio', { name: /Warn users/ })).toBeChecked();
    await expect(page.getByRole('button', { name: 'Approve restart host', exact: true })).toBeVisible();
    await page.screenshot({ path: info.outputPath('restart-review-narrow.png'), fullPage: true });
  });

  test('one approval opens its exact request and a lost response cannot repeat it', async ({ page, developmentServer: dev, diagnostics }) => {
    await page.goto(dev.url + '/admin');
    await page.getByRole('heading', { name: 'Check web configuration', exact: true }).click();
    const review = dev.url + '/approvals/admin/check-web';
    const ticket = await page.locator('input[name=ticket]').inputValue();
    const submitted = page.waitForResponse(response => response.url() === review
      && response.request().method() === 'POST');
    await page.getByRole('checkbox', { name: 'I reviewed this action', exact: true }).check();
    await page.getByRole('button', { name: 'Approve check web configuration', exact: true }).click();
    expect((await submitted).status()).toBe(303);
    await expect(page).toHaveURL(new RegExp('/requests/[a-f0-9]{32}$'));
    const requestUrl = page.url();
    await expect(page.locator('.approval-state')).toHaveText('Status: dispatched');
    await expect(page.getByRole('button', { name: /^Approve/ })).toHaveCount(0);
    await page.getByRole('link', { name: 'All requests', exact: true }).click();
    const task = page.locator('a.approval-task').filter({ hasText: 'Check web configuration' });
    await task.click();
    await expect(page).toHaveURL(requestUrl);
    await page.goto(dev.url + '/admin?view=requests');
    const requests = page.getByRole('region', { name: 'Privilege approvals', exact: true });
    const request = requests.locator('li').filter({ hasText: 'Check web configuration' });
    await expect(request).toContainText('Administration job: Check web configuration');
    await expect(request.locator('.badge')).toHaveText('dispatched');
    await expect(request.getByRole('link', { name: /Review exact action/ }))
      .toHaveAttribute('href', new URL(requestUrl).pathname);
    await expect(request.getByRole('button', { name: 'Cancel request', exact: true })).toHaveCount(0);
    diagnostics.allowed.add(review);
    expect((await postForm(page, review, { ticket, variant: 'check-web', decision: 'approve', confirm: '1' })).status).toBe(409);
    await page.getByRole('link', { name: 'All requests', exact: true }).click();
    await expect(task).toHaveCount(1);
  });

  for (const variant of ['reboot', 'reboot-warning']) test(`restart timing ${variant} is preserved in the approved plan`, async ({ page, developmentServer: dev }) => {
    await page.goto(dev.url + '/approvals/admin/reboot');
    if (variant === 'reboot-warning') await page.getByRole('radio', { name: /Warn users/ }).check();
    await page.getByRole('checkbox', { name: 'I reviewed this action', exact: true }).check();
    await page.getByRole('button', { name: 'Approve restart host', exact: true }).click();
    await expect(page.locator('.approval-state')).toHaveText('Status: dispatched');
    await page.getByText('Technical details and request context', { exact: true }).click();
    await expect(page.locator('dd').filter({ hasText: `"action": "${variant}"` })).toBeVisible();
  });

  test('a substituted power action is rejected without a request', async ({ page, developmentServer: dev, diagnostics }) => {
    const review = dev.url + '/approvals/admin/reboot';
    await page.goto(review);
    const ticket = await page.locator('input[name="ticket"]').inputValue();
    diagnostics.allowed.add(review);
    expect((await postForm(page, review, { ticket, variant: 'shutdown', decision: 'approve', confirm: '1' })).status).toBe(409);
    await page.goto(dev.url + '/admin?view=requests');
    await expectOnlySampleRequest(page);
  });
});

test.describe('agent task workflow', () => {
  test.use({ developmentSurface: 'panel', javaScriptEnabled: false });
  test('panel menu exposes every destination and current section without JavaScript', async ({ page, developmentServer: dev }) => {
    await page.setViewportSize({ width: 320, height: 900 });
    await page.goto(dev.url + '/publishing');
    const navigation = page.getByRole('navigation', { name: 'Panel sections', exact: true });
    const menu = navigation.locator('.nav-mobile');
    await expect(menu.locator('summary')).toContainText('Publishing');
    await expect(navigation.getByRole('link', { name: 'Service diagnostics', exact: true })).not.toBeVisible();
    await menu.locator('summary').focus();
    await page.keyboard.press('Enter');
    await expect(menu).toHaveAttribute('open', '');
    for (const label of ['Dashboard', 'Agents',
                         'Git & credentials', 'Publishing', 'Admin controls', 'Local service status', 'Storage',
                         'Scheduled jobs', 'GitHub runner', 'Service diagnostics'])
      await expect(navigation.getByRole('link', { name: label, exact: true })).toBeVisible();
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    expect(await menu.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
    await navigation.getByRole('link', { name: 'Service diagnostics', exact: true }).click();
    await expect(menu.locator('summary')).toContainText('Service diagnostics');
    await expect(menu).not.toHaveAttribute('open', '');
    await page.setViewportSize({ width: 1440, height: 900 });
    await expect(menu).not.toBeVisible();
    await expect(navigation.getByRole('link', { name: 'Service diagnostics', exact: true })).toHaveAttribute('aria-current', 'page');
    await navigation.getByRole('link', { name: 'Agents', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Agents dashboard', exact: true })).toBeVisible();
    await page.setViewportSize({ width: 320, height: 900 });
    const tabs = page.getByRole('navigation', { name: 'Agents', exact: true });
    for (const [label, route, heading] of [
      ['T3 Code', '/agents?view=t3', 'T3 Code'],
      ['Independent tasks', '/agents?view=tasks', 'Prompt tasks'],
      ['Run history', '/agents?view=history', 'Run history'],
      ['Agent tools', '/agent-tools', 'Agent tools'],
      ['Inbox', '/agent-inbox', 'Agent inbox'],
      ['Maintenance', '/maintenance-agent', 'Maintenance agent'],
      ['Readiness', '/agents?view=diagnostics', 'Agent readiness'],
      ['Dashboard', '/agents', 'Agents dashboard'],
    ]) {
      await tabs.getByRole('link', { name: label, exact: true }).focus();
      await page.keyboard.press('Enter');
      await expect(page).toHaveURL(dev.url + route);
      await expect(page.getByRole('heading', { name: heading, level: 1, exact: true })).toBeVisible();
      await expect(tabs.getByRole('link', { name: label, exact: true })).toHaveAttribute('aria-current', 'page');
      await expect(menu.locator('summary')).toContainText('Agents');
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), label).toBe(true);
    }
    await page.goto('about:blank');
  });

  test('agent readiness refresh keeps results and links to the restart hold', async ({ page, developmentServer: dev }, info) => {
    await page.goto(dev.url + '/agents?view=diagnostics');
    await page.getByRole('button', { name: 'Check agent readiness' }).click();
    const results = page.locator('.readiness-grid');
    await expect(results).toContainText('synthetic development runtime');
    await page.getByRole('link', { name: 'Refresh status', exact: true }).click();
    await expect(results).toContainText('GitHub CLI');
    await page.screenshot({ path: info.outputPath('readiness-results.png'), fullPage: true });
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await results.getByRole('link', { name: 'Manage restart hold' }).click();
    await expect(page.locator('#restart-hold-heading')).toBeInViewport();
    await page.goto('about:blank');
  });

  test('maintenance records and settings stay usable after validation errors', async ({ page, developmentServer: dev, diagnostics }, info) => {
    await page.goto(dev.url + '/maintenance-agent');
    const savedStatus = page.getByRole('region', { name: 'Saved maintenance status' });
    await expect(savedStatus).toContainText('Automatic maintenance enabled');
    await expect(page.getByLabel('Routine model', { exact: true })).not.toBeVisible();
    await page.getByRole('button', { name: 'Check once now', exact: true }).click();
    const records = page.getByRole('region', { name: 'Maintenance records', exact: true });
    await expect(records).toContainText('Synthetic development check');
    await expect(records.locator('time[data-local-time]').first()).toHaveText('2026-01-01 09:00:00 UTC');
    await expect(page.locator('footer')).toContainText('daily AI limits use UTC');
    await page.getByRole('navigation', { name: 'Maintenance sections' }).getByRole('link', { name: 'Settings', exact: true }).focus();
    await page.keyboard.press('Enter');
    if (await page.locator('#maintenance-settings').getAttribute('open') === null) {
      await page.locator('#maintenance-settings > summary').focus();
      await page.keyboard.press('Enter');
    }
    await page.getByLabel('Host check interval (minutes)', { exact: true }).fill('120');
    const automatic = page.getByLabel('Run automatic maintenance', { exact: true });
    await automatic.uncheck();
    await expect(page.locator('.when-disabled')).toBeVisible();
    await expect(page.locator('.when-enabled')).toBeHidden();
    await automatic.check();
    await page.getByLabel('Run managed housekeeping daily', { exact: true }).check();
    await expect(page.locator('.when-cleanup')).toBeVisible();
    await page.getByRole('button', { name: 'Discard edits' }).click();
    await expect(page.getByLabel('Host check interval (minutes)', { exact: true })).toHaveValue('60');
    await page.getByLabel('Host check interval (minutes)', { exact: true }).fill('120');
    await expect(page.getByRole('combobox', { name: 'Routine model', exact: true })).toHaveValue('auto');
    await page.getByText('Custom model IDs', { exact: true }).click();
    await page.getByLabel('Custom routine model', { exact: true }).fill('bad model');
    await page.getByLabel('Run managed housekeeping daily', { exact: true }).check();
    await page.screenshot({ path: info.outputPath('settings-open.png'), fullPage: true });
    diagnostics.allowed.add(dev.url + '/actions/maintenance-agent');
    await page.getByRole('button', { name: 'Save maintenance settings', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('Invalid model');
    await page.screenshot({ path: info.outputPath('settings-invalid.png'), fullPage: true });
    await expect(page.getByLabel('Custom routine model', { exact: true })).toBeVisible();
    await expect(page.getByRole('alert')).toBeFocused();
    await expect(page.getByLabel('Custom routine model', { exact: true })).toHaveValue('bad model');
    await expect(page.getByLabel('Host check interval (minutes)', { exact: true })).toHaveValue('120');
    await expect(page.getByLabel('Run managed housekeeping daily', { exact: true })).toBeChecked();
    await expect(savedStatus).toContainText('Automatic host checks: every 60 minutes');
    await expect(savedStatus).toContainText('security audits: every 7 days · daily housekeeping: off');
    await page.getByLabel('Custom routine model', { exact: true }).fill('');
    await page.getByRole('combobox', { name: 'Routine model', exact: true }).selectOption('auto');
    await page.getByLabel('Run automatic maintenance', { exact: true }).uncheck();
    await page.getByRole('button', { name: 'Save maintenance settings', exact: true }).click();
    await expect(savedStatus).toContainText('Manual checks only');
    await expect(savedStatus).toContainText('Automatic host checks: off · security audits: off · daily housekeeping: off');
    await expect(page.getByRole('button', { name: 'Check once now', exact: true })).toBeEnabled();
    const manualCheck = page.waitForResponse(response => response.url() === dev.url + '/actions/maintenance-agent'
      && response.request().method() === 'POST');
    await page.getByRole('button', { name: 'Check once now', exact: true }).click();
    expect((await manualCheck).status()).toBe(303);
    await expect(records).toContainText('Synthetic development check');
    await page.locator('#maintenance-settings > summary').click();
    await expect(page.getByLabel('Run automatic maintenance', { exact: true })).not.toBeChecked();
    await expect(page.getByLabel('Host check interval (minutes)', { exact: true })).toHaveValue('120');
    await expect(page.getByLabel('Run managed housekeeping daily', { exact: true })).toBeChecked();
    await expect(page.getByLabel('Schedule routine host checks', { exact: true })).toBeChecked();
    await expect(page.getByLabel('Schedule security audits', { exact: true })).toBeChecked();
    await page.getByText('Manage restart hold', { exact: true }).click();
    await page.getByLabel('Hold duration (hours)', { exact: true }).fill('2');
    await page.getByRole('button', { name: 'Hold automatic restarts', exact: true }).click();
    await expect(page.getByRole('status')).toContainText('Automatic restarts held until');
    await expect(page.getByRole('status')).toBeInViewport();
    await page.getByRole('button', { name: 'Release restart hold', exact: true }).click();
    await expect(page.getByRole('status')).toContainText('No active automatic restart hold');
    await expect(page.getByRole('status')).toBeInViewport();
    await page.screenshot({ path: info.outputPath('maintenance-desktop.png'), fullPage: true });
    await page.goto('about:blank');
  });

  test('inbox shows unread mail first and preserves a failed message draft', async ({ page, developmentServer: dev, diagnostics }, info) => {
    await page.goto(dev.url + '/agent-inbox');
    await expect(page.getByRole('region', { name: 'Unread messages', exact: true })).toContainText('Synthetic build completed');
    const mailbox = page.getByLabel('Mailbox', { exact: true });
    await mailbox.fill('bad name');
    await page.getByRole('button', { name: 'Read mailbox' }).click();
    await expect(mailbox).toBeFocused();
    await mailbox.fill('operator');
    await expect(page.locator('time')).toContainText('UTC');
    await expect(page.getByLabel('Message', { exact: true })).not.toBeVisible();
    await page.getByRole('link', { name: 'Write message', exact: true }).focus();
    await page.keyboard.press('Enter');
    await expect(page.getByLabel('Message', { exact: true })).toBeVisible();
    await page.getByLabel('Recipient', { exact: true }).fill('reviewer');
    await page.getByLabel('Sender label', { exact: true }).fill('bad sender');
    const draft = '\nSynthetic review complete.\nPlease inspect the report.\n\nThanks!';
    await page.getByLabel('Message', { exact: true }).fill(draft);
    diagnostics.allowed.add(dev.url + '/actions/agent-inbox');
    await page.getByRole('button', { name: 'Send to inbox', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('sender label');
    await expect(page.getByRole('alert')).toBeFocused();
    await expect(page.getByLabel('Mailbox', { exact: true })).toHaveValue('reviewer');
    await expect(page.getByLabel('Recipient', { exact: true })).toHaveValue('reviewer');
    await expect(page.getByLabel('Sender label', { exact: true })).toHaveValue('bad sender');
    await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toHaveValue(draft);
    await page.screenshot({ path: info.outputPath('inbox-retry.png'), fullPage: true });
    await page.getByLabel('Sender label', { exact: true }).fill('operator');
    await page.getByRole('button', { name: 'Send to inbox', exact: true }).click();
    await expect(page).toHaveURL(dev.url + '/agent-inbox?mailbox=reviewer');
    expect(await page.locator('.inbox-message pre').textContent()).toBe(draft);
    await expect(page.getByRole('region', { name: 'Unread messages', exact: true })).toContainText('Synthetic review complete.');
    await page.reload();
    const unread = page.getByRole('region', { name: 'Unread messages', exact: true });
    const archived = page.getByRole('region', { name: 'Archived/read messages', exact: true });
    await expect(unread).toContainText('Synthetic review complete.');
    await expect(unread.getByRole('button', { name: 'Archive', exact: true })).toBeVisible();
    await page.screenshot({ path: info.outputPath('inbox-desktop.png'), fullPage: true });
    await unread.getByRole('button', { name: 'Archive', exact: true }).click();
    await expect(page.getByText('No unread messages.', { exact: true })).toBeVisible();
    await expect(archived).toContainText('Synthetic review complete.');
    await page.reload();
    await expect(unread.getByRole('button', { name: 'Archive', exact: true })).toHaveCount(0);
    await page.getByRole('navigation', { name: 'Mailbox sections' }).getByRole('link', { name: 'Archived' }).click();
    await expect(page.locator('#archive-heading')).toBeInViewport();
    await archived.getByRole('button', { name: 'Restore', exact: true }).click();
    await expect(unread).toContainText('Synthetic review complete.');
    await expect(unread.getByRole('button', { name: 'Archive', exact: true })).toBeVisible();
    await expect(archived.getByRole('button', { name: 'Restore', exact: true })).toHaveCount(0);
    await page.goto('about:blank');
  });

  test('guided tasks hand off to review and agent support pages fit enlarged mobile text', async ({ page, developmentServer: dev }, info) => {
    await page.goto(dev.url + '/agent-tools');
    await page.getByRole('link', { name: 'Set up task: Review service logs', exact: true }).click();
    await expect(page.getByRole('combobox', { name: 'Service', exact: true })).toHaveValue('nginx.service');
    // The fixture exposes only Nginx as installed. Contextual links can still
    // prepare a review of a removed service's historical logs.
    await page.goto(dev.url + '/agent-tools?tool=logs&service=t3code.service');
    await page.getByRole('combobox', { name: 'Service', exact: true }).selectOption('t3code.service');
    await page.getByRole('combobox', { name: 'Time window', exact: true }).selectOption('boot');
    await page.getByRole('combobox', { name: 'Severity', exact: true }).selectOption('3');
    await page.getByRole('button', { name: 'Prepare prompt for review', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Review prepared task', exact: true })).toBeVisible();
    await expect(page.getByRole('textbox', { name: 'Prompt', exact: true })).toHaveValue(/basaltw agent diagnostics --service t3code\.service --window boot --priority 3/);
    await expect(page.getByRole('combobox', { name: 'Workspace', exact: true })).toHaveValue('run-directory');
    await expect(page.getByRole('link', { name: 'View latest result', exact: true })).toHaveCount(0);
    await page.getByRole('button', { name: 'Save draft', exact: true }).click();
    await expect(page.getByRole('article', { name: 'Review service logs: T3 Code (current user)', exact: true })).toContainText('Draft');
    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme });
      for (const route of ['/maintenance-agent', '/agent-inbox', '/agent-tools?tool=logs', '/agent-tools?tool=data-import']) {
        await page.goto(dev.url + route);
        await page.setViewportSize({ width: 320, height: 900 });
        await page.evaluate(() => {
          document.documentElement.style.fontSize = '200%';
          for (const details of document.querySelectorAll('details')) details.open = true;
        });
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${colorScheme}: ${route}`).toBe(true);
      }
    }
    await page.screenshot({ path: info.outputPath('guided-task-mobile-dark.png'), fullPage: true });
    await page.goto('about:blank');
  });

  test('agent tasks are discoverable and usable without JavaScript on narrow screens', async ({ page, developmentServer: dev, diagnostics }, info) => {
    test.setTimeout(90000);
    await page.goto(dev.url + '/agents');
    await expect(page.getByRole('heading', { name: 'Agents dashboard', exact: true })).toBeVisible();
    await page.getByRole('navigation', { name: 'Agents', exact: true }).getByRole('link', { name: 'Independent tasks', exact: true }).click();
    await expect(page).toHaveURL(dev.url + '/agents?view=tasks');
    const sample = page.getByRole('article', { name: 'Example inspection', exact: true });
    await expect(sample.getByRole('button', { name: 'Run once', exact: true })).toBeVisible();
    await expect(sample.getByRole('button', { name: 'Remove', exact: true })).not.toBeVisible();
    const newTask = page.locator('header').getByRole('link', { name: 'New task', exact: true });
    await newTask.focus();
    await page.keyboard.press('Enter');
    await expect(page.getByLabel('Task name', { exact: true })).toBeVisible();
    await expect(page.getByRole('combobox', { name: 'Context persistence', exact: true })).not.toBeVisible();
    await expect(page.getByLabel('First run with timezone', { exact: true })).not.toBeVisible();
    await page.getByLabel('Task name', { exact: true }).fill('Browser workflow draft');
    await page.getByLabel('Prompt', { exact: true }).fill('Inspect the synthetic workspace and report findings.');
    await page.getByRole('combobox', { name: 'Execution mode', exact: true }).selectOption('workspace');
    await page.getByLabel('Allow temporary file writes', { exact: false }).check();
    await page.getByLabel('Maximum runtime (minutes)', { exact: true }).fill('45');
    await page.getByRole('combobox', { name: 'Repeat', exact: true }).selectOption('custom');
    const scheduling = page.locator('.agent-form > details').filter({ has: page.locator('summary', { hasText: 'Scheduling options' }) });
    await scheduling.locator('summary').focus();
    await page.keyboard.press('Enter');
    await page.getByLabel('Custom repeat interval (minutes)', { exact: true }).fill('360');

    // The development server's home is a real temporary directory, but a
    // workspace task must point at a project beneath it rather than HOME.
    const saveURL = dev.url + '/actions/agent-task/save';
    const workingDirectory = page.getByLabel('Working directory', { exact: true });
    const home = await workingDirectory.inputValue();
    expect(home).toBeTruthy();
    diagnostics.allowed.add(saveURL);
    const homeSave = page.waitForResponse(response => response.url() === saveURL
      && response.request().method() === 'POST');
    await page.getByRole('button', { name: 'Save draft', exact: true }).click();
    expect((await homeSave).status()).toBe(422);
    await expect(page.getByRole('alert')).toContainText('Workspace changes require a specific project directory');
    await expect(workingDirectory).toHaveValue(home);
    await expect(page.getByLabel('Task name', { exact: true })).toHaveValue('Browser workflow draft');

    const projectDirectory = path.join(home, 'browser-project');
    fs.mkdirSync(projectDirectory, { mode: 0o700 });
    await workingDirectory.fill(projectDirectory);
    const projectSave = page.waitForResponse(response => response.url() === saveURL
      && response.request().method() === 'POST');
    await page.getByRole('button', { name: 'Save draft', exact: true }).click();
    expect((await projectSave).status()).toBe(303);
    const draft = page.getByRole('article', { name: 'Browser workflow draft', exact: true });
    await expect(draft.getByText('Draft', { exact: true })).toBeVisible();
    await expect(draft.getByText('Every 360 minutes', { exact: true })).toBeVisible();
    await expect(draft).toContainText('Run once keeps this schedule inactive. Use Start schedule to enable it.');
    const filters = page.getByRole('navigation', { name: 'Filter tasks' });
    await filters.getByRole('link', { name: /Drafts/ }).click();
    await page.reload();
    await expect(filters.locator('[aria-current]')).toContainText('Drafts');
    await expect(draft).toBeVisible();
    await filters.getByRole('link', { name: /All tasks/ }).click();
    await draft.getByRole('button', { name: 'Start schedule', exact: true }).click();
    await expect(draft.getByText('Scheduled', { exact: true })).toBeVisible();
    await draft.getByRole('button', { name: 'Pause', exact: true }).click();
    await expect(draft.getByText('Paused', { exact: true })).toBeVisible();
    await draft.getByRole('link', { name: 'Edit', exact: true }).click();
    await expect(page.getByLabel('Custom repeat interval (minutes)', { exact: true })).toBeVisible();
    await expect(page.getByLabel('Custom repeat interval (minutes)', { exact: true })).toHaveValue('360');
    await expect(page.getByLabel('Allow temporary file writes', { exact: false })).toBeChecked();

    // Server validation preserves inputs and opens options needed for correction.
    await page.getByLabel('Working directory', { exact: true }).fill('/missing-synthetic-directory');
    const invalidEdit = page.waitForResponse(response => response.url() === saveURL
      && response.request().method() === 'POST');
    await page.getByRole('button', { name: 'Save changes', exact: true }).click();
    expect((await invalidEdit).status()).toBe(422);
    await expect(page.getByRole('alert')).toBeVisible();
    await expect(page.getByLabel('Task name', { exact: true })).toHaveValue('Browser workflow draft');
    await expect(page.getByRole('combobox', { name: 'Context persistence', exact: true })).toBeVisible();
    await page.getByRole('link', { name: 'Back to tasks', exact: true }).click();
    await sample.getByRole('button', { name: 'Run once', exact: true }).click();
    await page.waitForLoadState('load');
    await expect.poll(async () => {
      await page.reload();
      return sample.getByRole('link', { name: 'View latest result', exact: true }).count();
    }).toBe(1);
    await sample.getByRole('link', { name: 'View latest result', exact: true }).click();
    await expect(page.locator('.agent-run[open]')).toContainText('Synthetic execution; no provider was contacted');
    const selectedRun = page.url();
    await page.getByRole('link', { name: 'Refresh status', exact: true }).click();
    await expect(page).toHaveURL(selectedRun);
    await expect(page.locator('.agent-run[open]')).toContainText('Synthetic execution; no provider was contacted');
    await page.locator('header').getByRole('link', { name: 'Templates', exact: true }).click();
    await expect(page.getByText(/^Repository work/)).toHaveCount(0);
    await expect(page.getByRole('link', { name: /^Repair failing checks/ })).toHaveCount(0);
    await page.getByRole('link', { name: /^Check backup health/ }).click();
    await expect(page.getByLabel('Working directory', { exact: true })).toHaveValue(home);
    await expect(page.getByRole('combobox', { name: 'Execution mode', exact: true })).toHaveValue('workspace');
    await expect(page.getByLabel('Allow temporary file writes', { exact: false })).not.toBeChecked();

    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme });
      for (const route of ['/agents', '/agents?view=tasks', '/agents?view=new', '/agents?view=templates', '/agents?template=backups']) {
        await page.goto(dev.url + route);
        await page.setViewportSize({ width: 320, height: 900 });
        await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${colorScheme}: ${route}`).toBe(true);
        // Actions within a task must fit without an internal horizontal scroller.
        for (const card of await page.locator('.agent-task').all())
          expect(await card.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      }
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(dev.url + '/agents?view=tasks');
    await page.screenshot({ path: info.outputPath('agents-desktop-dark.png'), fullPage: true });
    await page.goto('about:blank');
  });
});

test.describe('runner inspection', () => {
  test.use({ developmentSurface: 'panel', developmentHttps: true, javaScriptEnabled: false });
  test('runner registration keeps each destination distinct and recovers from a rejected sample token', async ({ page, developmentServer: dev, diagnostics }, info) => {
    await page.goto(dev.url + '/github-runner');
    const load = page.getByRole('button', { name: 'Load runner status' });
    await expect(page.locator('input[name=token]')).toHaveCount(0);
    await load.click();
    await expect(page.locator('input[name=token]')).toHaveCount(1);
    await page.screenshot({ path: info.outputPath('runner-desktop.png'), fullPage: true });
    await page.setViewportSize({ width: 375, height: 800 });
    await page.emulateMedia({ colorScheme: 'dark' });
    await page.screenshot({ path: info.outputPath('runner-mobile.png'), fullPage: true });
    const target = name => page.getByRole('region', { name: 'example/' + name, exact: true });
    const first = target('private-project');
    const second = target('second-project');
    const third = target('third-project');
    await first.getByText('Configuration and allowed users').click();
    await expect(first.getByText('operator, maintainer')).toBeVisible();
    await first.locator('.runner-history summary').focus();
    await page.keyboard.press('Enter');
    await expect(first.locator('.runner-history li')).toHaveCount(2);
    await expect(first.locator('.runner-history li').first()).toContainText('actor-denied');
    await expect(first.locator('.runner-history time').first()).toHaveText('2026-01-01 09:00:00 UTC');
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await page.getByRole('link', { name: 'Register example/second-project' }).click();
    await expect(second.locator('#registration')).toBeFocused();
    await expect(third.locator('form')).toHaveCount(0);
    await page.screenshot({ path: info.outputPath('runner-enlarged.png'), fullPage: true });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    const token = page.getByLabel('One-time registration token');
    const submit = page.getByRole('button', { name: 'Register runner', exact: true });
    const endpoint = dev.url + '/actions/github-runner/register';
    diagnostics.allowed.add(endpoint);
    diagnostics.expectedConsole.push('the server responded with a status of 422');
    await token.fill('reject-sample-runner-token');
    const rejection = page.waitForResponse(endpoint);
    await submit.click();
    expect((await rejection).status()).toBe(422);
    await expect(page.getByRole('alert')).toBeFocused();
    await expect(token).toHaveValue('');
    expect(await page.content()).not.toContain('reject-sample-runner-token');
    diagnostics.allowed.delete(endpoint);
    for (const runner of [second, third]) {
      await expect(runner.locator('form')).toHaveCount(1);
      await token.fill('sample-runner-registration-token');
      const accepted = page.waitForResponse(endpoint);
      await submit.click();
      expect((await accepted).status()).toBe(303);
      await expect(runner.getByText('Registered', { exact: true })).toBeVisible();
      await expect(runner.locator('form')).toHaveCount(0);
    }
    await page.reload();
    await expect(token).toHaveCount(0);
    await expect(page.getByText('Registered', { exact: true })).toHaveCount(3);
    await switchPanelScenario(page, dev, 'degraded');
    await page.goto(dev.url + '/github-runner?load=1');
    await expect(first.getByRole('status')).toContainText('Synthetic runner inspection incomplete');
    await expect(first.locator('dd').first()).toHaveText('failed');
    await page.goto('about:blank');
  });
});

test.describe('host inspection', () => {
  test.use({ developmentSurface: 'panel', javaScriptEnabled: false });
  test('local services link to the selected unit without loading its logs', async ({ page, developmentServer: dev }, info) => {
    await page.setViewportSize({width: 375, height: 850});
    await page.goto(dev.url + '/services');
    await page.getByRole('button', {name: 'Load local service status'}).click();
    const service = page.locator('.service-records .metric').filter({hasText: 'Synthetic web service'});
    await expect(service.getByRole('link', {name: 'Prepare agent review'})).toHaveAttribute('href', /service=nginx\.service/);
    await page.screenshot({path: info.outputPath('services-mobile.png'), fullPage: true});
    const filter = page.getByRole('checkbox', {name: 'Hide active services'});
    await filter.focus();
    await page.keyboard.press('Space');
    await expect(service).toBeHidden();
    await expect(page.locator('.service-clear')).toBeVisible();
    await page.keyboard.press('Space');
    await expect(service).toBeVisible();
    await page.setViewportSize({width: 320, height: 900});
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await service.getByRole('link', {name: 'Inspect service'}).click();
    await expect(page.locator('#service-filter')).toHaveValue('nginx.service');
    await expect(page.getByText(/No log query has run yet/)).toBeVisible();
    await page.getByRole('link', {name: /Check current service status/}).click();
    await expect(service).toBeFocused();
    await page.goto(dev.url + '/logs?service=homebox.service');
    await expect(page.locator('#service-filter option:checked')).toHaveText('HomeBox (historical logs)');
    await expect(page.getByRole('link', {name: 'View installed services'})).toHaveAttribute('href', '/services?load=1');
    await expect(page.locator('[href*="#service-homebox.service"]')).toHaveCount(0);
    await page.goto('about:blank');
  });

  test('jobs and logs load on request, preserve filters and explain incomplete results', async ({ page, developmentServer: dev }, info) => {
    test.setTimeout(90000);
    await page.goto(dev.url + '/jobs');
    await expect(page.getByText('Select Load scheduled jobs to inspect maintenance timers and their last runs.', { exact: true })).toBeVisible();
    await expect(page.locator('.job-card')).toHaveCount(0);
    await page.getByRole('button', { name: 'Load scheduled jobs', exact: true }).focus();
    await page.keyboard.press('Enter');
    await expect(page.locator('.job-card')).toHaveCount(3);
    await page.screenshot({ path: info.outputPath('jobs-desktop.png'), fullPage: true });
    await page.setViewportSize({ width: 375, height: 800 });
    await page.screenshot({ path: info.outputPath('jobs-compact.png'), fullPage: true });
    const inactiveJob = page.getByRole('region', { name: 'System cleanup', exact: true });
    await expect(page.getByText('3 installed jobs · 2 need attention')).toBeVisible();
    await page.getByText('Jump to a job').click();
    await page.getByRole('link', { name: 'System cleanup Timer inactive', exact: true }).click();
    await expect(inactiveJob).toBeFocused();
    await expect(inactiveJob).toBeInViewport();
    await page.setViewportSize({width: 320, height: 900});
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.setViewportSize({ width: 1440, height: 900 });
    const failedJob = page.getByRole('region', { name: 'Package updates', exact: true });
    await expect(failedJob.getByText('Last run failed', { exact: true })).toBeVisible();
    await failedJob.getByRole('link', {name: /Load errors/}).click();
    await expect(page.locator('#priority-filter')).toHaveValue('3');
    await expect(page.locator('#diagnostic-results')).toBeVisible();
    await page.getByRole('link', {name: /Check timer and last run/}).click();
    await expect(failedJob).toBeFocused();
    await expect(failedJob).toContainText('In about 45 minutes');
    await expect(inactiveJob.getByText('Last run succeeded', { exact: true })).toBeVisible();
    await expect(inactiveJob.getByText('Timer inactive', { exact: true })).toBeVisible();
    await expect(inactiveJob).toContainText('Timer is not active');
    await expect(page.getByRole('region', { name: 'Security monitoring', exact: true })).toContainText('Last run succeeded');
    await expect(failedJob.getByText('exit-code', { exact: true })).not.toBeVisible();
    await failedJob.locator('summary').focus();
    await page.keyboard.press('Enter');
    await expect(failedJob.getByText('exit-code', { exact: true })).toBeVisible();
    await expect(failedJob.locator('dl > div').filter({ has: page.getByText('Process exit status', { exact: true }) }).locator('dd')).toHaveText('1');
    await failedJob.getByRole('link', { name: 'Inspect job logs', exact: true }).click();
    await expect(page.getByLabel('Service', { exact: true })).toHaveValue('auto-update-apt.service');
    await expect(page.getByLabel('Time window', { exact: true })).toHaveValue('24h');
    await expect(page.getByLabel('Severity', { exact: true })).toHaveValue('7');
    await expect(page.getByText('Choose a service and select Load diagnostics. No log query has run yet.', { exact: true })).toBeVisible();
    await expect(page.locator('.journal-entry')).toHaveCount(0);
    expect(new URL(page.url()).searchParams.has('load')).toBe(false);

    const search = 'upstream "probe" <tag> & connection';
    await page.setViewportSize({ width: 375, height: 800 });
    await page.getByLabel('Time window', { exact: true }).selectOption('boot');
    await page.getByLabel('Severity', { exact: true }).selectOption('3');
    await page.getByLabel('Message contains', { exact: true }).fill(search);
    await page.getByRole('button', { name: 'Load diagnostics', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Recent journal entries', exact: true })).toBeVisible();
    await expect(page.getByLabel('Message contains', { exact: true })).toHaveValue(search);
    const filters = new URL(page.url()).searchParams;
    expect(Object.fromEntries(filters)).toEqual({ service: 'auto-update-apt.service', window: 'boot', priority: '3', search, load: '1' });
    // Collectors return fixed synthetic events; assert the real form/link
    // contract here, rather than claiming to qualify journal filtering.
    await expect(page.locator('.journal-entry')).toHaveCount(1);
    await expect(page.locator('.journal-entry')).toContainText('Synthetic upstream connection refused');
    await expect(page.locator('.journal-entry').getByText('Error', { exact: true })).toBeVisible();
    await expect(page.locator('#diagnostic-results')).toBeInViewport();
    await page.screenshot({ path: info.outputPath('diagnostics-compact.png'), fullPage: true });
    await page.getByRole('link', { name: 'Jump to entries' }).click();
    await expect(page.locator('#journal-heading')).toBeInViewport();
    await page.getByRole('link', { name: 'Runtime', exact: true }).click();
    await expect(page.locator('#runtime-heading')).toBeInViewport();
    await page.getByRole('link', { name: 'Edit filters' }).click();
    await expect(page.locator('#service-filter')).toBeFocused();
    await page.setViewportSize({ width: 1280, height: 850 });
    await page.screenshot({ path: info.outputPath('diagnostics-desktop.png'), fullPage: true });
    await page.locator('#service-filter').selectOption('nginx.service');
    await page.locator('#message-filter').fill('new, unsubmitted query');
    await expect(page.locator('.journal-scope')).toContainText('auto-update-apt.service · Current boot · Errors only');
    await expect(page.locator('.journal-scope code')).toHaveText(search);
    await expect(page.locator('.journal-scope tag')).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'Prepare agent log review' })).toHaveAttribute('href', /service=auto-update-apt\.service&window=boot&priority=3$/);
    await page.getByRole('link', { name: 'Show all priorities', exact: true }).click();
    await expect(page.getByLabel('Severity', { exact: true })).toHaveValue('7');
    await expect(page.getByLabel('Time window', { exact: true })).toHaveValue('boot');
    await expect(page.getByLabel('Service', { exact: true })).toHaveValue('auto-update-apt.service');
    await expect(page.getByLabel('Message contains', { exact: true })).toHaveValue(search);
    await page.getByRole('link', { name: 'Search last 24 hours', exact: true }).click();
    await expect(page.getByLabel('Time window', { exact: true })).toHaveValue('24h');
    await expect(page.getByLabel('Message contains', { exact: true })).toHaveValue(search);
    await expect(page.getByRole('link', { name: 'Show all priorities', exact: true })).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'Search last 24 hours', exact: true })).toHaveCount(0);
    const ssh = page.locator('details').filter({ has: page.getByText('Continue inspection over SSH', { exact: true }) });
    await page.getByRole('link', { name: 'SSH command' }).click();
    await expect(ssh.locator('summary')).toBeFocused();
    await page.keyboard.press('Enter');
    const command = ssh.locator('pre code');
    await expect(command).toContainText('--unit=auto-update-apt.service');
    await expect(command).toContainText('--priority=7');
    await expect(command).toContainText('--since=-24h');
    await expect(command).toContainText('--grep=upstream');
    await expect(command).toContainText('<tag>');
    await expect(ssh.locator('tag')).toHaveCount(0);
    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme });
      await page.setViewportSize({ width: 320, height: 900 });
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${colorScheme}: diagnostics`).toBe(true);
      await expect(page.getByRole('button', { name: 'Load diagnostics', exact: true })).toBeVisible();
    }
    await page.screenshot({ path: info.outputPath('diagnostics-mobile-dark.png'), fullPage: true });
    await page.getByRole('link', { name: 'Search last 7 days' }).click();
    await expect(page.locator('.journal-scope')).toContainText('Last 7 days');
    await expect(page.locator('.journal-scope code')).toHaveText(search);
    await page.getByRole('link', { name: 'Clear message filter' }).click();
    await expect(page.locator('#message-filter')).toHaveValue('');
    await expect(page.locator('.journal-scope')).toHaveText('auto-update-apt.service · Last 7 days · All priorities');
    await expect(page.getByRole('navigation', { name: 'Adjust journal filters' })).toHaveCount(0);
    await expect(command).toContainText('--since=-168h');
    await expect(command).not.toContainText('--grep=');
    await page.getByRole('link', { name: 'Back to filters' }).click();
    await expect(page.locator('#service-filter')).toBeInViewport();

    for (const scenario of ['empty', 'degraded']) {
      await switchPanelScenario(page, dev, scenario);
      await page.goto(dev.url + '/jobs');
      await expect(page.locator('.job-card')).toHaveCount(0);
      await page.getByRole('button', { name: 'Load scheduled jobs', exact: true }).click();
      if (scenario === 'empty') {
        await expect(page.locator('.job-card')).toHaveCount(0);
        await expect(page.getByText('No supported maintenance timers are installed.', { exact: true })).toBeVisible();
        await expect(page.locator('.audit-issues')).toHaveCount(0);
      } else {
        await expect(page.locator('.job-card')).toHaveCount(3);
        await expect(page.locator('.audit-issues')).toContainText('Synthetic timer collection incomplete');
        await expect(failedJob.getByText('Last run failed', { exact: true })).toBeVisible();
      }
      await page.goto(dev.url + '/logs');
      await expect(page.locator('.journal-entry')).toHaveCount(0);
      await expect(page.getByText('Choose a service and select Load diagnostics. No log query has run yet.', { exact: true })).toBeVisible();
      await page.getByRole('button', { name: 'Load diagnostics', exact: true }).click();
      if (scenario === 'empty') {
        await expect(page.locator('.journal-entry')).toHaveCount(0);
        await expect(page.getByText('No matching entries were returned for these filters.', { exact: false })).toBeVisible();
        await expect(page.getByText('No runtime details were reported for this service.')).toBeVisible();
        await expect(page.locator('.audit-issues')).toHaveCount(0);
        await expect(page.getByRole('link', { name: 'Show all priorities', exact: true })).toBeVisible();
      } else {
        await expect(page.locator('.audit-issues')).toContainText('Synthetic journal access restricted');
        await expect(page.locator('.journal-entry')).toContainText('Synthetic upstream connection refused');
      }
    }
    await page.goto('about:blank');
  });
});

test.describe('Shares & Data', () => {
  test.use({ developmentSurface: 'panel', developmentHttps: true, javaScriptEnabled: false });
  test('searches accept 200 Unicode characters and reject longer input without JavaScript', async ({ page, developmentServer: dev }) => {
    await page.goto(dev.url + '/shares-data?view=scrubs');
    const supplementary = '🧪'.repeat(200);
    for (const [label, button, parameter] of [
      ['File path contains', 'Filter findings', 'q'],
      ['Scrub root contains', 'Filter tasks', 'task'],
    ]) {
      const input = page.getByLabel(label, { exact: true });
      for (const value of ['x'.repeat(200), supplementary, 'x'.repeat(100) + '🧪'.repeat(100)]) {
        await input.fill(value);
        await expect(input).toHaveValue(value);
        expect(await input.evaluate(element => element.validity.valid)).toBe(true);
      }
      for (const value of ['x'.repeat(201), 'x'.repeat(199) + '🧪'.repeat(2)]) {
        await input.fill(value);
        await expect(input).toHaveValue(value);
        expect(await input.evaluate(element => element.validity.patternMismatch)).toBe(true);
        const previous = page.url();
        await page.getByRole('button', { name: button, exact: true }).click();
        expect(page.url()).toBe(previous);
      }
      await input.fill(supplementary);
      const [response] = await Promise.all([
        page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
        page.getByRole('button', { name: button, exact: true }).click(),
      ]);
      expect(response.status()).toBe(200);
      expect(new URL(page.url()).searchParams.get(parameter)).toBe(supplementary);
      await expect(input).toHaveValue(supplementary);
    }
    expect(new URL(page.url()).searchParams.get('q')).toBe(supplementary);
    await page.goto('about:blank');
  });

  test('inventory, findings filters and recovery guidance work without JavaScript', async ({ page, developmentServer: dev, diagnostics }, info) => {
    test.setTimeout(90000);
    await page.goto(dev.url + '/admin?view=activity');
    await page.locator('.admin-tools').getByRole('link', { name: 'Shares & Data', exact: true }).focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('heading', { name: 'Shares & Data', exact: true })).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Data overview', exact: true })).toBeVisible();
    await page.getByRole('navigation', { name: 'Shares and data views', exact: true })
      .getByRole('link', { name: 'Samba shares', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'projects_write', exact: true })).toBeVisible();
    await expect(page.locator('.data-list').first()).toContainText('operator, maintainer');
    await expect(page.locator('.data-list').first()).toContainText('archive_read');
    const accounts = page.getByRole('region', { name: 'Samba accounts', exact: true });
    await expect(accounts.getByRole('heading', { name: 'operator', exact: true })).toBeVisible();
    await expect(accounts.getByRole('button', { name: 'Review enable Samba login', exact: true })).toHaveCount(1);
    await expect(accounts.getByRole('button', { name: 'Review disable Samba login', exact: true })).toHaveCount(1);
    await accounts.getByRole('button', { name: 'Review disable Samba login', exact: true }).focus();
    await page.keyboard.press('Enter');
    const sambaReview = page.locator('.data-review');
    await expect(sambaReview).toContainText('preserves the password');
    await sambaReview.getByLabel('Type operator to confirm', { exact: true }).fill('wrong');
    diagnostics.allowed.add(dev.url + '/actions/samba/submit');
    diagnostics.expectedConsole.push('the server responded with a status of 409');
    await sambaReview.getByRole('button', { name: 'Create Samba approval request', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('could not be confirmed');
    diagnostics.allowed.delete(dev.url + '/actions/samba/submit');
    await accounts.getByRole('button', { name: 'Review disable Samba login', exact: true }).click();
    await sambaReview.getByLabel('Type operator to confirm', { exact: true }).fill('operator');
    await sambaReview.getByRole('button', { name: 'Create Samba approval request', exact: true }).click();
    const sambaActivity = page.getByRole('region', { name: 'Samba activity', exact: true });
    await expect(sambaActivity).toContainText('pending');
    await expect(sambaActivity.getByRole('link', { name: 'Open Samba approval', exact: false })).toBeVisible();
    await expect(accounts.locator('form')).toHaveCount(0);
    await sambaActivity.getByRole('button', { name: 'Cancel Samba request', exact: true }).click();
    await expect(sambaActivity).toContainText('cancelled');
    await expect(accounts.locator('form')).toHaveCount(6);
    await accounts.getByRole('button', { name: 'Reset Samba password', exact: true }).first().click();
    await expect(sambaReview).toContainText('Change only the Samba password');
    const samplePassword = 'fixture-reset-password-123';
    await sambaReview.getByLabel('New Samba password', { exact: true }).fill(samplePassword);
    await sambaReview.getByLabel('Repeat new password', { exact: true }).fill(samplePassword);
    await sambaReview.getByLabel('Type operator to confirm', { exact: true }).fill('operator');
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.screenshot({ path: info.outputPath('shares-data-password-mobile.png'), fullPage: true });
    await page.setViewportSize({ width: 1440, height: 900 });
    await sambaReview.getByRole('button', { name: 'Create Samba approval request', exact: true }).click();
    await expect(sambaActivity).toContainText('Reset Samba password: operator');
    await expect(sambaActivity).toContainText('pending');
    expect(await page.content()).not.toContain(samplePassword);
    await sambaActivity.getByRole('button', { name: 'Cancel Samba request', exact: true }).click();
    await expect(accounts.locator('form')).toHaveCount(6);
    await page.screenshot({ path: info.outputPath('shares-data-accounts-desktop.png'), fullPage: true });
    await page.getByRole('link', { name: 'Edit access and users', exact: false }).first().click();
    const editor = page.getByRole('region', { name: 'Edit share: projects', exact: true });
    await expect(editor.getByLabel('operator', { exact: true })).toBeChecked();
    await editor.getByLabel('maintainer (login disabled)', { exact: true }).uncheck();
    await editor.getByLabel('Access', { exact: true }).selectOption('read');
    await editor.getByLabel('operator', { exact: true }).uncheck();
    await editor.getByLabel('Directory', { exact: true }).fill('/srv/../draft');
    diagnostics.allowed.add(dev.url + '/actions/shares/review');
    diagnostics.expectedConsole.push('the server responded with a status of 409');
    await editor.getByRole('button', { name: 'Review share change', exact: true }).click();
    await expect(page.getByRole('alert')).toBeVisible();
    await expect(editor.getByLabel('Directory', { exact: true })).toHaveValue('/srv/../draft');
    await expect(editor.getByLabel('Access', { exact: true })).toHaveValue('read');
    await expect(editor.getByLabel('operator', { exact: true })).not.toBeChecked();
    await expect(editor.getByLabel('maintainer (login disabled)', { exact: true })).not.toBeChecked();
    diagnostics.allowed.delete(dev.url + '/actions/shares/review');
    await editor.getByLabel('Directory', { exact: true }).fill('/srv/projects');
    await editor.getByLabel('operator', { exact: true }).check();
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.screenshot({ path: info.outputPath('shares-data-editor-mobile.png'), fullPage: true });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
    await editor.getByRole('button', { name: 'Review share change', exact: true }).focus();
    await page.keyboard.press('Enter');
    const shareReview = page.getByRole('region', { name: 'Review: Update share', exact: true });
    await expect(shareReview).toContainText('projects_write');
    await expect(shareReview).toContainText('projects_read');
    await expect(shareReview).toContainText('operator, maintainer');
    const shareTicket = await shareReview.locator('input[name=ticket]').inputValue();
    await shareReview.getByLabel('Type projects to confirm', { exact: true }).fill('wrong');
    diagnostics.allowed.add(dev.url + '/actions/shares/submit');
    await shareReview.getByRole('button', { name: 'Create share approval request', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('exact share name');
    await expect(shareReview.locator('input[name=ticket]')).toHaveValue(shareTicket);
    await expect(shareReview).toContainText('projects_read');
    diagnostics.allowed.delete(dev.url + '/actions/shares/submit');
    await shareReview.getByLabel('Type projects to confirm', { exact: true }).fill('projects');
    await page.screenshot({ path: info.outputPath('shares-data-share-review-desktop.png'), fullPage: true });
    await shareReview.getByRole('button', { name: 'Create share approval request', exact: true }).click();
    const shareActivity = page.getByRole('region', { name: 'Share activity', exact: true });
    await expect(shareActivity).toContainText('pending');
    await expect(accounts.locator('form')).toHaveCount(0);
    await shareActivity.getByRole('button', { name: 'Cancel share request', exact: true }).click();
    await expect(shareActivity).toContainText('cancelled');
    await page.getByRole('link', { name: 'Edit access and users', exact: false }).first().click();
    await editor.getByText('Remove this share', { exact: true }).click();
    await editor.getByRole('button', { name: 'Review share removal', exact: true }).click();
    const removal = page.getByRole('region', { name: 'Review: Remove share', exact: true });
    await expect(removal).toContainText('Not published');
    await removal.getByRole('link', { name: 'Cancel review', exact: true }).click();
    await page.getByRole('link', { name: 'Add a share', exact: false }).click();
    const createShare = page.getByRole('region', { name: 'Add a share', exact: true });
    await createShare.getByLabel('Share name', { exact: true }).fill('new-documents');
    await createShare.getByLabel('Directory', { exact: true }).fill('/srv/documents');
    await createShare.getByLabel('operator', { exact: true }).check();
    await createShare.getByRole('button', { name: 'Review share change', exact: true }).click();
    await expect(page.getByRole('region', { name: 'Review: Create share', exact: true })).toContainText('new-documents_read');
    await page.locator('.data-review').getByRole('link', { name: 'Cancel review', exact: true }).click();
    const tabs = page.getByRole('navigation', { name: 'Shares and data views', exact: true });
    await tabs.getByRole('link', { name: 'Backups & sync', exact: true }).click();
    await expect(page.locator('.data-list')).toContainText('/srv/backups/projects');
    await expect(page.locator('.data-list')).toContainText('/mnt/replica/archive');
    await expect(page.locator('.data-list')).toContainText('Backup');
    await tabs.getByRole('link', { name: 'Scrubs & findings', exact: true }).click();
    await expect(page.locator('.data-finding')).toHaveCount(3);
    const health = page.getByRole('region', { name: 'Task health', exact: true });
    await expect(health).toContainText('Showing 1–1 of 1 matching scrub tasks');
    await health.getByLabel('Scrub root contains', { exact: true }).fill('no-matching-root');
    await health.getByRole('button', { name: 'Filter tasks', exact: true }).click();
    await expect(health).toContainText('No scrub tasks match');
    await expect(page.locator('.data-finding')).toHaveCount(3);
    await health.getByLabel('Scrub root contains', { exact: true }).fill('ARCHIVE');
    await health.getByRole('button', { name: 'Filter tasks', exact: true }).click();
    await expect(health).toContainText('Unresolved findings');
    await health.getByRole('link', { name: 'Browse this task’s findings', exact: false }).focus();
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/[?&]scope=[a-f0-9]{64}(?:&|#|$)/);
    const scope = new URL(page.url()).searchParams.get('scope');
    expect(scope).toMatch(/^[a-f0-9]{64}$/);
    const selectedTask = page.getByRole('region', { name: 'Selected scrub task', exact: true });
    await expect(selectedTask).toContainText('/srv/archive');
    await expect(selectedTask).toContainText('/srv/parity/archive');
    await expect(health.getByLabel('Scrub root contains', { exact: true })).toHaveValue('ARCHIVE');
    await page.getByLabel('Category', { exact: true }).selectOption('repairable');
    await page.getByLabel('File path contains', { exact: true }).fill('holiday');
    await page.getByRole('button', { name: 'Filter findings', exact: true }).click();
    await expect(page.locator('.data-finding')).toHaveCount(1);
    await expect(page.locator('.data-finding')).toContainText('holiday.jpg');
    await page.getByRole('link', { name: 'Refresh snapshot', exact: true }).click();
    await expect(page.getByLabel('Category', { exact: true })).toHaveValue('repairable');
    await expect(page.getByLabel('File path contains', { exact: true })).toHaveValue('holiday');
    await expect(health.getByLabel('Scrub root contains', { exact: true })).toHaveValue('ARCHIVE');
    expect(new URL(page.url()).searchParams.get('scope')).toBe(scope);
    await health.getByRole('link', { name: 'Clear task filter', exact: true }).click();
    await expect(health.getByLabel('Scrub root contains', { exact: true })).toHaveValue('');
    await expect(page.locator('.data-finding')).toHaveCount(1);
    expect(new URL(page.url()).searchParams.get('scope')).toBe(scope);
    await health.getByLabel('Scrub root contains', { exact: true }).fill('ARCHIVE');
    await health.getByRole('button', { name: 'Filter tasks', exact: true }).click();
    await page.getByRole('link', { name: 'Clear finding filters', exact: true }).click();
    await expect(page.locator('.data-finding')).toHaveCount(3);
    await expect(selectedTask).toBeVisible();
    await expect(health.getByLabel('Scrub root contains', { exact: true })).toHaveValue('ARCHIVE');
    await page.getByLabel('Category', { exact: true }).selectOption('repairable');
    await page.getByLabel('File path contains', { exact: true }).fill('holiday');
    await page.getByRole('button', { name: 'Filter findings', exact: true }).click();
    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme });
      await page.setViewportSize({ width: 320, height: 900 });
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${colorScheme}: selected task`).toBe(true);
    }
    await page.screenshot({ path: info.outputPath('shares-data-selected-task-mobile.png'), fullPage: true });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
    await page.getByRole('link', { name: 'All scrub tasks', exact: true }).focus();
    await page.keyboard.press('Enter');
    await expect(page).not.toHaveURL(/[?&]scope=/);
    await expect(selectedTask).toHaveCount(0);
    await expect(page.locator('.data-finding')).toHaveCount(1);
    await expect(page.getByLabel('Category', { exact: true })).toHaveValue('repairable');
    await expect(page.getByLabel('File path contains', { exact: true })).toHaveValue('holiday');
    await expect(health.getByLabel('Scrub root contains', { exact: true })).toHaveValue('ARCHIVE');
    const finding = page.locator('.data-finding');
    await finding.getByText('Evidence', { exact: true }).focus();
    await page.keyboard.press('Enter');
    await expect(finding.locator('pre')).toContainText('basaltw scrub inspect');
    await expect(finding.locator('pre')).toContainText('--database /srv/parity/archive');
    await page.screenshot({ path: info.outputPath('shares-data-desktop.png'), fullPage: true });

    await finding.getByText('Other recovery options', { exact: true }).click();
    await finding.getByRole('button', { name: 'Review accepting current content', exact: true }).click();
    const review = page.locator('.data-review');
    await expect(review).toContainText('Only accept content you have independently confirmed is correct');
    await expect(review).toContainText('/srv/archive/photos/holiday.jpg');
    const acceptContent = review.getByRole('button', { name: 'Accept current content', exact: true });
    const recoveryTicket = await review.locator('input[name=ticket]').inputValue();
    await review.getByLabel('Type ACCEPT CURRENT CONTENT to confirm', { exact: true }).fill('wrong');
    diagnostics.allowed.add(dev.url + '/actions/data/submit');
    diagnostics.expectedConsole.push('the server responded with a status of 409');
    const refused = page.waitForResponse(response => response.url() === dev.url + '/actions/data/submit');
    await acceptContent.click();
    expect((await refused).status()).toBe(409);
    await expect(page.getByRole('alert')).toContainText('could not be confirmed');
    await expect(review.locator('input[name=ticket]')).toHaveValue(recoveryTicket);
    await review.getByLabel('Type ACCEPT CURRENT CONTENT to confirm', { exact: true }).fill('ACCEPT CURRENT CONTENT');
    diagnostics.allowed.delete(dev.url + '/actions/data/submit');
    await acceptContent.click();
    const activity = page.getByRole('region', { name: 'Recovery activity', exact: true });
    const recovery = activity.getByRole('article').filter({
      has: page.getByRole('heading', { name: 'Accept current content', exact: true }),
    });
    await expect(recovery).toContainText('succeeded');
    await expect(page.locator('.data-finding').filter({ hasText: 'holiday.jpg' })).toContainText('Parity baseline updated');
    const notes = page.locator('.data-finding').filter({ hasText: 'notes.txt' });
    await notes.getByRole('button', { name: 'Compare versions', exact: true }).click();
    const comparison = page.locator('#scrub-comparison');
    await expect(comparison).toContainText('Meeting notes · December');
    await expect(comparison).toContainText('Meeting notes · November');
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), 'Alternate copy picker with enlarged text').toBe(true);
    const alternate = comparison.getByLabel('Alternate copy', { exact: true });
    await alternate.selectOption({ label: 'Mirror copy · /srv/backups/archive/documents/notes.txt' });
    await comparison.getByRole('button', { name: 'Compare selected copy', exact: true }).focus();
    await page.keyboard.press('Enter');
    await expect(alternate).toHaveValue('b'.repeat(64));
    await expect(comparison).toContainText('Meeting notes · October');
    await expect(comparison).not.toContainText('Meeting notes · November');
    await page.setViewportSize({ width: 1440, height: 900 });
    await comparison.getByRole('button', { name: 'Review restoring this copy', exact: true }).click();
    await expect(review).toContainText('/srv/backups/archive/documents/notes.txt');
    await review.getByRole('link', { name: 'Cancel review', exact: true }).click();
    await notes.getByRole('button', { name: 'Verify against parity', exact: true }).click();
    await expect(activity.getByRole('heading', { name: 'Verify file', exact: true })).toBeVisible();
    await expect(activity).toContainText('succeeded');
    for (const [action, phrase, button, reviewButton] of [
      ['quarantine', 'CHANGE FILE', 'Quarantine corrupt files', 'Review quarantine'],
      ['delete', 'DELETE 1 FILES', 'Permanently delete files', 'Review permanent deletion'],
    ]) {
      await page.goto(dev.url + '/shares-data?view=scrubs&scope=' + scope);
      await page.locator('.data-finding').filter({ has: page.getByRole('checkbox') }).first().getByRole('checkbox').check();
      if (action === 'delete') await page.getByText('Permanent deletion', { exact: true }).click();
      await page.getByRole('button', { name: reviewButton, exact: true }).click();
      await review.getByLabel('Type ' + phrase + ' to confirm', { exact: true }).fill(phrase);
      await review.getByRole('button', { name: button, exact: true }).click();
      await expect(activity.getByRole('heading', { name: button, exact: true })).toBeVisible();
      await expect(activity.getByRole('list', { name: 'Per-file outcomes' })).toContainText('completed · ' + action);
    }
    await page.screenshot({ path: info.outputPath('recovery-activity-desktop.png'), fullPage: true });
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), 'Recovery activity with enlarged text').toBe(true);
    await page.screenshot({ path: info.outputPath('recovery-activity-mobile.png'), fullPage: true });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(dev.url + '/shares-data?view=scrubs');
    const draftFinding = page.locator('.data-finding').filter({ has: page.getByText('Other recovery options', { exact: true }) }).first();
    await draftFinding.getByText('Other recovery options', { exact: true }).click();
    await draftFinding.getByText('Restore from backup', { exact: true }).click();
    await draftFinding.getByLabel('Absolute path to the backup on this host', { exact: true }).fill('relative copy path');
    diagnostics.allowed.add(dev.url + '/actions/data/review');
    diagnostics.expectedConsole.push('the server responded with a status of 422');
    await draftFinding.getByRole('button', { name: 'Review restore', exact: true }).click();
    const recoveryInputs = page.getByRole('region', { name: 'Correct recovery inputs', exact: true });
    await expect(recoveryInputs.getByLabel('Absolute path to the backup on this host', { exact: true })).toHaveValue('relative copy path');
    await recoveryInputs.getByLabel('Absolute path to the backup on this host', { exact: true }).fill('/srv/backup/independent copy');
    diagnostics.allowed.delete(dev.url + '/actions/data/review');
    await recoveryInputs.getByRole('button', { name: 'Review restore', exact: true }).click();
    await expect(page.locator('.data-review')).toContainText('/srv/backup/independent copy');
    await page.locator('.data-review').getByRole('link', { name: 'Cancel review', exact: true }).click();

    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme });
      for (const view of ['shares', 'routines', 'scrubs']) {
        await page.goto(dev.url + '/shares-data?view=' + view);
        for (const width of [1440, 780, 320]) {
          await page.setViewportSize({ width, height: 900 });
          await page.evaluate(() => {
            document.documentElement.style.fontSize = '200%';
            for (const details of document.querySelectorAll('details')) details.open = true;
          });
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${colorScheme}, ${view}, ${width}px`).toBe(true);
          await expect(tabs.getByRole('link', { name: view === 'shares' ? 'Samba shares' : view === 'routines' ? 'Backups & sync' : 'Scrubs & findings', exact: true }))
            .toHaveAttribute('aria-current', 'page');
        }
      }
    }
    await page.screenshot({ path: info.outputPath('shares-data-mobile-dark.png'), fullPage: true });
    for (const scenario of ['empty', 'degraded']) {
      await switchPanelScenario(page, dev, scenario);
      await page.goto(dev.url + '/shares-data?view=scrubs');
      if (scenario === 'empty') await expect(page.getByText('No scrub tasks configured.', { exact: true })).toBeVisible();
      else await expect(page.getByText('Report unavailable', { exact: true })).toBeVisible();
    }
    await page.goto('about:blank');
  });

  test('routine editors, schedule controls and one-time reviews work without JavaScript', async ({ page, developmentServer: dev, diagnostics }, info) => {
    test.setTimeout(90000);
    await page.goto(dev.url + '/shares-data?view=routines');
    const card = kind => page.locator('.data-list > li').filter({ has: page.getByText(kind, { exact: true }) });
    const review = page.locator('#routine-review').locator('..');
    const activity = page.getByRole('region', { name: 'Routine activity', exact: true });
    await expect(card('Sync mirror')).toContainText('Paused');
    await expect(card('Backup')).toContainText('Last completed copy');
    await card('Backup').getByRole('link', { name: 'Edit routine', exact: false }).focus();
    await page.keyboard.press('Enter');
    const editor = page.getByRole('region', { name: 'Edit backup', exact: true });
    await editor.getByLabel('Destination directory', { exact: true }).fill('/srv/projects/nested-backup');
    diagnostics.allowed.add(dev.url + '/actions/routines/review');
    diagnostics.expectedConsole.push('the server responded with a status of 422');
    await editor.getByRole('button', { name: 'Review routine change', exact: true }).click();
    await expect(page.getByRole('alert')).toBeVisible();
    await expect(editor.getByLabel('Destination directory', { exact: true })).toHaveValue('/srv/projects/nested-backup');
    await editor.getByLabel('Destination directory', { exact: true }).fill('/mnt/backup/旅行 & literal $HOME %n');
    await editor.getByLabel('Interval', { exact: true }).selectOption('monthly');
    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme });
      await page.setViewportSize({ width: 320, height: 900 });
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), colorScheme).toBe(true);
      expect(await editor.getByLabel('Destination directory', { exact: true }).evaluate(input => input.getBoundingClientRect().right <= innerWidth + 1)).toBe(true);
    }
    await page.screenshot({ path: info.outputPath('routine-editor-mobile-dark.png'), fullPage: true });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
    await editor.getByRole('button', { name: 'Review routine change', exact: true }).click();
    await expect(review).toContainText('Current');
    await expect(review).toContainText('Proposed');
    await expect(review).toContainText('/mnt/backup/旅行 & literal $HOME %n');
    await expect(review).toContainText('do not copy files or run PAR2 now');
    await review.getByLabel('Type SAVE ROUTINE to confirm', { exact: true }).fill('wrong');
    diagnostics.allowed.add(dev.url + '/actions/routines/submit');
    diagnostics.expectedConsole.push('the server responded with a status of 409');
    await review.getByRole('button', { name: 'Create routine approval request', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('exact confirmation');
    await expect(review).toContainText('/mnt/backup/旅行 & literal $HOME %n');
    await review.getByLabel('Type SAVE ROUTINE to confirm', { exact: true }).fill('SAVE ROUTINE');
    await page.screenshot({ path: info.outputPath('routine-review-desktop.png'), fullPage: true });
    await review.getByRole('button', { name: 'Create routine approval request', exact: true }).click();
    await expect(activity).toContainText('pending');
    await expect(activity.getByRole('link', { name: 'Open routine approval', exact: false })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Run once', exact: true })).toHaveCount(0);
    // Routine approval also excludes single-file recovery on the other tab.
    await page.goto(dev.url + '/shares-data?view=scrubs');
    await expect(page.getByRole('button', { name: 'Review recovery', exact: true })).toHaveCount(0);
    await activity.getByRole('button', { name: 'Cancel routine request', exact: true }).click();
    await expect(activity).toContainText('cancelled');

    await card('Sync mirror').getByRole('button', { name: 'Run once', exact: true }).click();
    await expect(review).toContainText('Paused');
    await expect(review).toContainText("Ignore this routine's cadence and retry delay");
    await expect(review).toContainText('replacement and deletion');
    await review.getByLabel('Type RUN ROUTINE to confirm', { exact: true }).fill('RUN ROUTINE');
    await review.getByRole('button', { name: 'Create routine approval request', exact: true }).click();
    await expect(activity).toContainText('Run routine once');
    await activity.getByRole('button', { name: 'Cancel routine request', exact: true }).click();
    await card('Sync mirror').getByRole('button', { name: 'Resume schedule', exact: true }).click();
    await expect(review.getByRole('heading', { name: 'Review: Resume routine', exact: true })).toBeVisible();
    await review.getByRole('link', { name: 'Cancel review', exact: true }).click();
    await card('Backup').getByRole('button', { name: 'Pause schedule', exact: true }).click();
    await expect(review.getByRole('heading', { name: 'Review: Pause routine', exact: true })).toBeVisible();
    await review.getByRole('link', { name: 'Cancel review', exact: true }).click();
    await card('Backup').getByText('Remove routine', { exact: true }).click();
    await card('Backup').getByRole('button', { name: 'Review routine removal', exact: true }).click();
    await expect(review.getByRole('heading', { name: 'Review: Remove routine', exact: true })).toBeVisible();
    await review.getByRole('link', { name: 'Cancel review', exact: true }).click();
    for (const kind of ['backup', 'sync mirror']) {
      await page.getByRole('link', { name: 'Add ' + kind, exact: false }).click();
      await page.getByLabel('Source directory', { exact: true }).fill('/srv/new-source');
      await page.getByLabel('Destination directory', { exact: true }).fill('/mnt/new-destination');
      await expect(page.getByLabel('Schedule', { exact: true })).toHaveValue('1');
      await page.getByRole('button', { name: 'Review routine change', exact: true }).click();
      await expect(review).toContainText('Review: Create routine');
      await review.getByRole('link', { name: 'Cancel review', exact: true }).click();
    }

    await page.goto(dev.url + '/shares-data?view=scrubs');
    await expect(card('Scrub task')).toContainText('A scan cadence marker can record initial deferral');
    await card('Scrub task').getByRole('link', { name: 'Edit routine', exact: false }).click();
    await page.getByLabel('Parity redundancy', { exact: true }).fill('15%');
    await page.getByLabel('Full scan interval', { exact: true }).selectOption('biweekly');
    await page.getByRole('button', { name: 'Review routine change', exact: true }).click();
    await expect(review).toContainText('15%');
    await expect(review).toContainText('biweekly');
    await review.getByRole('link', { name: 'Cancel review', exact: true }).click();
    await card('Scrub task').getByRole('button', { name: 'Run once', exact: true }).click();
    await expect(review).toContainText('full verification and staged repair');
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await expect(review.getByLabel('Type RUN ROUTINE to confirm', { exact: true })).toBeVisible();
    await page.screenshot({ path: info.outputPath('scrub-run-review-mobile-dark.png'), fullPage: true });
    await review.getByRole('link', { name: 'Cancel review', exact: true }).click();
    await page.getByRole('link', { name: 'Add scrub task', exact: false }).click();
    await page.getByLabel('Scrub root', { exact: true }).fill('/srv/new-scrub');
    await page.getByLabel('Parity directory', { exact: true }).fill('/srv/new-parity');
    await page.getByLabel('Parity redundancy', { exact: true }).fill('0%');
    await page.getByRole('button', { name: 'Review routine change', exact: true }).click();
    await expect(page.getByRole('alert')).toBeVisible();
    await expect(page.getByLabel('Scrub root', { exact: true })).toHaveValue('/srv/new-scrub');
    await expect(page.getByLabel('Parity redundancy', { exact: true })).toHaveValue('0%');
    await page.getByLabel('Parity redundancy', { exact: true }).fill('10%');
    await page.getByRole('button', { name: 'Review routine change', exact: true }).click();
    await review.getByLabel('Type SAVE ROUTINE to confirm', { exact: true }).fill('SAVE ROUTINE');
    await review.getByRole('button', { name: 'Create routine approval request', exact: true }).click();
    await expect(activity).toContainText('Create routine: /srv/new-scrub');
    await activity.getByRole('button', { name: 'Cancel routine request', exact: true }).click();
    await expect(activity).toContainText('cancelled');
    await expect(activity.getByRole('button', { name: 'Cancel routine request', exact: true })).toHaveCount(0);
    await page.goto('about:blank');
  });

  test('Samba creation distinguishes Unix identities and retains password reviews after input errors', async ({ page, developmentServer: dev, diagnostics }, info) => {
    await page.goto(dev.url + '/shares-data?view=shares');
    const accounts = page.getByRole('region', { name: 'Samba accounts', exact: true });
    const review = page.locator('.data-review');
    const activity = page.getByRole('region', { name: 'Samba activity', exact: true });
    await accounts.getByText('Add a Samba user', { exact: true }).focus();
    await page.keyboard.press('Enter');
    await accounts.getByLabel('New username', { exact: true }).fill('new-reader');
    await accounts.getByRole('button', { name: 'Review new Samba user', exact: true }).click();
    await expect(review).toContainText('locked Unix password');
    await expect(review).toContainText('No share access is granted');
    const ticket = await review.locator('input[name=ticket]').inputValue();
    await review.getByLabel('New Samba password', { exact: true }).fill('sample-new-password-123');
    await review.getByLabel('Repeat new password', { exact: true }).fill('sample-wrong-password');
    await review.getByLabel('Type new-reader to confirm', { exact: true }).fill('new-reader');
    diagnostics.allowed.add(dev.url + '/actions/samba/submit');
    diagnostics.expectedConsole.push('the server responded with a status of 409');
    await review.getByRole('button', { name: 'Create Samba approval request', exact: true }).click();
    await expect(page.getByRole('alert')).toContainText('passwords do not match');
    await expect(review.locator('input[name=ticket]')).toHaveValue(ticket);
    await expect(review.getByLabel('New Samba password', { exact: true })).toHaveValue('');
    await expect(activity).toContainText('No Samba account changes requested');
    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme });
      await page.setViewportSize({ width: 320, height: 900 });
      await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    }
    await page.screenshot({ path: info.outputPath('samba-create-review-mobile.png'), fullPage: true });
    for (const label of ['New Samba password', 'Repeat new password'])
      await review.getByLabel(label, { exact: true }).fill('sample-new-password-123');
    await review.getByLabel('Type new-reader to confirm', { exact: true }).fill('new-reader');
    await review.getByRole('button', { name: 'Create Samba approval request', exact: true }).click();
    await expect(activity).toContainText('Create Samba and Unix account: new-reader');
    expect(await page.content()).not.toContain('sample-new-password-123');
    await activity.getByRole('button', { name: 'Cancel Samba request', exact: true }).click();
    await accounts.getByText('Add a Samba user', { exact: true }).click();
    await accounts.getByLabel('Existing Unix account', { exact: true }).selectOption('editor');
    await accounts.getByRole('button', { name: 'Review adding Samba login', exact: true }).click();
    await expect(review).toContainText('reviewed existing local Unix account');
    await expect(review).toContainText('Preserve its Unix password, shell, home and groups');
    await review.getByRole('link', { name: 'Cancel review', exact: true }).click();
    await expect(accounts.getByRole('button', { name: 'Review Samba login removal', exact: true })).toHaveCount(0);
    await expect(accounts).toContainText('first remove the user from every managed share');
    await page.goto('about:blank');
  });
});

test('responsive Access columns grow and descriptions align', async ({ page }) => {
  await page.goto(urls.panel);
  const row = page.locator('.access-list li').first();
  await expect(row).toBeVisible();
  await expect(row.locator('strong')).toHaveText('SMB share: long_name_write');
  const widths = [];
  for (const width of [1024, 2560]) {
    await page.setViewportSize({ width, height: 900 });
    widths.push(await row.locator('strong').evaluate(element => element.getBoundingClientRect().width));
    const positions = await row.evaluate(element => [element.querySelector('code'), element.querySelector('span')].map(child => child.getBoundingClientRect().left));
    expect(Math.abs(positions[0] - positions[1])).toBeLessThan(1);
  }
  expect(widths[1]).toBeGreaterThan(widths[0]);
  expect(widths[1]).toBeGreaterThan(300);
  for (const colorScheme of ['light', 'dark']) {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width: 320, height: 900 });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  }
  await page.goto('about:blank');
});
test.describe('integration layout and data overview', () => {
  test.use({ developmentSurface: 'panel', javaScriptEnabled: false });
  test('Shares and Data overview templates navigate to paused forms and empty tabs hide', async ({ page, developmentServer: dev }) => {
    await page.goto(dev.url + '/shares-data');
    const tabs = page.getByRole('navigation', { name: 'Shares and data views', exact: true });
    await expect(tabs.getByRole('link', { name: 'Overview', exact: true })).toHaveAttribute('aria-current', 'page');
    await page.getByRole('navigation', {name: 'Data needing attention'}).getByRole('link', {name: /open findings/}).click();
    await expect(page.getByRole('complementary', {name: 'Recovery steps'})).toBeVisible();
    await tabs.getByRole('link', { name: 'Overview', exact: true }).click();
    const templates = page.locator('.data-templates article');
    await expect(templates).toHaveCount(4);
    for (let index = 0; index < 4; index++) {
      await templates.nth(index).getByRole('link', { name: 'Use template', exact: false }).focus();
      await page.keyboard.press('Enter');
      await expect(page.getByLabel('Schedule', { exact: true })).toHaveValue('1');
      await expect(page.getByRole('button', { name: 'Review routine change', exact: true })).toBeVisible();
      await page.getByRole('link', { name: 'Cancel edit', exact: true }).click();
      await tabs.getByRole('link', { name: 'Overview', exact: true }).click();
    }
    await switchPanelScenario(page, dev, 'empty');
    await page.goto(dev.url + '/shares-data');
    await expect(tabs.getByRole('link', { name: 'Backups & sync', exact: true })).toHaveCount(0);
    await expect(tabs.getByRole('link', { name: 'Scrubs & findings', exact: true })).toHaveCount(0);
    await expect(templates).toHaveCount(4);
    await page.goto('about:blank');
  });
});

test.describe('Proxmox inventory', () => {
  test.use({ developmentSurface: 'panel', javaScriptEnabled: false });
  test('filter, refresh and reset guests and navigate the inventory at narrow widths', async ({ page, developmentServer: dev }) => {
    await page.goto(dev.url);
    await switchPanelScenario(page, dev, 'proxmox');
    const inventory = page.getByRole('navigation', { name: 'Proxmox inventory' });
    const filters = page.getByRole('form', { name: 'Proxmox filters' });
    const query = filters.getByLabel('Search name or VMID');
    const guests = page.getByRole('table', { name: 'VMs, containers and templates' });
    await inventory.getByRole('link', { name: 'Guests' }).click();
    await query.fill('BUILD');
    await filters.getByRole('button', { name: 'Apply filters' }).click();
    await expect(page).toHaveURL(/#pve-guests$/);
    await expect(guests.locator('tbody tr')).toHaveCount(1);
    await expect(guests).toContainText('build-agent');
    await page.getByRole('link', { name: 'Refresh dashboard' }).click();
    await expect(query).toHaveValue('BUILD');
    await query.fill('unmatched');
    await filters.getByRole('button', { name: 'Apply filters' }).click();
    await expect(page.getByText('No VMs or containers match these filters.')).toBeVisible();
    await filters.getByRole('link', { name: 'Reset' }).click();
    await expect(guests.locator('tbody tr')).toHaveCount(7);
    for (const width of [1440, 920, 375, 320]) {
      await page.setViewportSize({ width, height: 900 });
      if (width === 320) await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
      await expect(guests.locator('tbody tr').first()).toHaveCSS('display', width === 1440 ? 'table-row' : 'grid');
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), String(width)).toBe(true);
    }
    await inventory.getByRole('link', { name: 'Tasks' }).click();
    await expect(page.locator('#pve-tasks')).toBeInViewport();
    await page.goto('about:blank');
  });
});

test.describe('storage dashboard', () => {
  test.use({ developmentSurface: 'panel', javaScriptEnabled: false });
  test('storage project review can be cancelled or confirmed without JavaScript', async ({page, developmentServer: dev, diagnostics}, info) => {
    await page.goto(dev.url + '/storage?view=projects');
    const button = name => page.getByRole('button', {name, exact: true});
    const runCleanup = async name => {
      const response = page.waitForResponse(dev.url + '/actions/storage-cleanup');
      await button(name).click();
      expect((await response).status()).toBe(303);
      await expect(page).toHaveURL(dev.url + '/storage?view=cleanup');
      // Without polling, the first GET can still show an active worker.
      await expect.poll(async () => {
        if (await button('Inspect cleanup candidates').isEnabled()) return true;
        await page.getByRole('link', {name: 'Reload cleanup'}).click();
        return false;
      }).toBe(true);
    };
    await button('Run diagnostic').click();
    await expect(page.locator('.storage-table')).toBeVisible();
    await expect(page.getByRole('link', {name: 'Projects', exact: true})).toHaveAttribute('aria-current', 'page');
    await page.getByRole('link', {name: /Inspect generated output/}).click();
    await expect(page.locator('#cleanup-start')).toBeFocused();
    await expect(page.locator('.cleanup-project')).toHaveCount(0);
    await runCleanup('Inspect cleanup candidates');
    const project = page.locator('.cleanup-project > summary').filter({hasText: 'sample-game'});
    await project.click();
    await runCleanup('Preview removal');
    const review = page.getByRole('region', {name: 'Review generated output'});
    await expect(review).toContainText('sample-game/out');
    await expect(review).toContainText('256.0 MiB');
    await page.screenshot({path: info.outputPath('cleanup-review.png'), fullPage: true});
    await page.setViewportSize({width: 320, height: 900});
    await page.emulateMedia({colorScheme: 'dark'});
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await page.screenshot({path: info.outputPath('cleanup-narrow.png'), fullPage: true});
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await expect(review.getByText(/Review expires at/)).toBeVisible();
    await runCleanup('Cancel review');
    await expect(page.getByRole('status')).toContainText('Review cancelled. No files were removed.');
    await expect(button('Remove reviewed output')).toHaveCount(0);
    await page.getByRole('link', {name: 'Project output', exact: true}).click();
    await expect(page.locator('#project-output')).toBeInViewport();
    await project.click();
    await runCleanup('Preview removal');
    const confirmation = review.getByLabel('Type REMOVE OUTPUT');
    await confirmation.fill('wrong');
    diagnostics.allowed.add(dev.url + '/actions/storage-cleanup');
    diagnostics.expectedConsole.push('the server responded with a status of 400');
    await button('Remove reviewed output').click();
    await expect(page.getByRole('alert')).toBeFocused();
    await expect(confirmation).toHaveValue('');
    await confirmation.fill('REMOVE OUTPUT');
    await runCleanup('Remove reviewed output');
    const outcome = page.getByRole('region', {name: 'Generated output removed'});
    await expect(outcome.locator('li')).toHaveCount(1);
    await expect(outcome.locator('li')).toContainText('Removed · 256.0 MiB before cleanup');
    await expect(outcome.getByRole('link', {name: 'Run another Storage diagnostic'})).toHaveAttribute('href', '/storage?view=projects');
    await page.screenshot({path: info.outputPath('cleanup-outcome.png'), fullPage: true});
    await expect(button('Remove reviewed output')).toHaveCount(0);
    await page.goto('about:blank');
  });

  test('storage diagnostic, alternate views, partial coverage and responsive charts', async ({ page, developmentServer: dev }, info) => {
    await page.goto(dev.url + '/storage');
    await expect(page.getByRole('heading', { name: 'Storage', exact: true })).toBeVisible();
    await expect(page.getByRole('status')).toContainText('Ready to inspect');
    await expect(page.locator('.storage-ring')).toHaveCount(0);
    const response = page.waitForResponse(response => response.url() === dev.url + '/actions/storage-scan');
    await page.getByRole('button', { name: 'Run diagnostic', exact: true }).focus();
    await page.keyboard.press('Enter');
    expect((await response).status()).toBe(303);
    await expect(page.getByRole('status')).toContainText('Diagnostic complete');
    await expect(page.locator('[data-panel-results]')).toBeHidden();
    await expect(page.getByRole('img', { name: /Root filesystem:/ })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'Allocated', exact: true })).toBeVisible();
    const depth = page.getByRole('combobox', { name: 'Scan depth', exact: true });
    await expect(depth).toHaveValue('quick');
    await depth.selectOption('extended');
    const extended = page.waitForResponse(response => response.url() === dev.url + '/actions/storage-scan');
    await page.getByRole('button', { name: 'Run again', exact: true }).click();
    const extendedResponse = await extended;
    expect(extendedResponse.status()).toBe(303);
    expect(new URLSearchParams(extendedResponse.request().postData()).get('mode')).toBe('extended');
    await expect(depth).toHaveValue('extended');
    await expect(page.locator('.storage-notes')).toContainText('60 seconds and 2,000,000 entries');
    for (const [view, label] of [['Services', 'T3 Code'], ['Projects', 'infra-tools'], ['Host areas', 'Home directories']]) {
      await page.getByRole('navigation', { name: 'Storage breakdown' }).getByRole('link', { name: view, exact: true }).click();
      await expect(page.locator('.storage-table')).toContainText(label);
      await expect(page.locator('#breakdown-heading')).toBeInViewport();
    }
    await page.screenshot({ path: info.outputPath('storage-desktop.png'), fullPage: true });
    for (const colorScheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme });
      for (const width of [1440, 780, 320]) {
        await page.setViewportSize({ width, height: 900 });
        await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${colorScheme}, ${width}px`).toBe(true);
        await expect(page.getByRole('button', { name: 'Run again', exact: true })).toBeVisible();
        await expect(depth).toBeVisible();
        await expect(page.locator('.storage-table tbody tr').first()).toHaveCSS('display', 'grid');
        expect(await page.locator('.storage-table-wrap').evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
        expect(await depth.evaluate(element => element.getBoundingClientRect().right <= innerWidth + 1)).toBe(true);
      }
    }
    await page.screenshot({ path: info.outputPath('storage-mobile-dark.png'), fullPage: true });
    await switchPanelScenario(page, dev, 'degraded');
    await page.goto(dev.url + '/storage');
    await page.getByRole('button', { name: 'Run diagnostic', exact: true }).click();
    await expect(page.getByRole('status')).toContainText('Partial estimate');
    await expect(page.locator('.storage-notes')).toContainText('Synthetic permission restriction');
    await expect(page.locator('.storage-table')).toContainText('≥ 8.8 GiB');
    await page.goto('about:blank');
  });
});

for (const surface of ['pairing', 'approval', 'desktop', 'console']) {
  const guacamole = ['desktop', 'console'].includes(surface);
  test.describe(`${surface} development`, () => {
    test.use({ developmentSurface: guacamole && !process.env.BASALTW_BROWSER_GUACAMOLE_ASSETS ? null : surface });
    test(`${guacamole ? 'Guacamole ' : ''}specialized development ${surface} forms, scenarios and reload`, async ({ page, developmentServer: dev, diagnostics }) => {
      test.skip(guacamole && !process.env.BASALTW_BROWSER_GUACAMOLE_ASSETS, 'Pinned Guacamole assets missing');
      test.setTimeout(90000);
      const entry = dev.url + dev.entry;
      const toolbar = page.locator('#panel-development');
      const waitForGeneration = async () => {
        await expect(toolbar).toHaveAttribute('data-generation', dev.generation());
        await page.waitForLoadState('load');
      };
      const reload = async () => {
        await dev.restart(() => fs.writeFileSync(dev.watched, crypto.randomUUID()));
        await expect(page.locator('#panel-reload')).toBeVisible();
        await page.locator('#panel-reload').click();
        await waitForGeneration();
      };
      const scenario = async name => {
        await toolbar.getByLabel('Scenario').selectOption(name);
        await dev.restart(() => toolbar.getByRole('button', { name: 'Switch scenario' }).click());
        await waitForGeneration();
        await expect(toolbar.getByLabel('Scenario')).toHaveValue(name);
      };
      await page.goto(entry);
      await expect(toolbar).toBeVisible();
      await page.setViewportSize({ width: 390, height: 900 });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      await page.setViewportSize({ width: 1440, height: 900 });
      if (surface === 'pairing') {
        const workspace = page.getByRole('link', { name: 'Open T3 Code ↗', exact: true });
        await expect(workspace).toHaveAttribute('href', dev.url + '/');
        await expect(workspace).toHaveAttribute('target', '_blank');
        await expect(workspace).toHaveAttribute('rel', 'noopener noreferrer');
        await expect(page.locator('pre')).toContainText('t3 connect link');
        await expect(page.locator('pre')).toContainText('t3 service restart');
        await expect(page.locator('form[action="/connect/t3code"]')).toHaveCount(0);
        await page.getByRole('button', { name: 'Pair another T3 Code client' }).click();
        await page.waitForLoadState('load');
        await expect(page.getByRole('heading', { name: 'Continue in T3 Code' })).toBeVisible();
        const pairingUrl = dev.url + '/pair#token=synthetic-only';
        const link = page.getByLabel('One-time pairing link');
        await expect(link).toHaveValue(pairingUrl);
        await expect(link).toHaveAttribute('readonly', '');
        const deepLink = await page.getByRole('link', { name: /Open in the T3 Code app/, includeHidden: true }).getAttribute('href');
        expect(new URL(deepLink).searchParams.get('pairingUrl')).toBe(pairingUrl);
        await expect(page.locator('a[href*="#token="]')).toHaveCount(0);
        await page.setViewportSize({ width: 320, height: 640 });
        expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
        await page.getByRole('link', { name: /Back to device pairing/ }).click();
        await page.getByRole('button', { name: 'Pair this browser' }).click();
        await page.getByRole('link', { name: 'Pair this browser with T3 Code' }).click();
        await page.setViewportSize({ width: 1440, height: 900 });
        await expect(page).toHaveURL(dev.url + '/pair#token=synthetic-only');
        await expect(page.getByRole('heading', { name: 'Synthetic destination' })).toBeVisible();
        await page.goto(dev.url + '/');
        await expect(page).toHaveURL(dev.url + '/pair#token=synthetic-only');
        await page.goto(entry);
      } else if (surface === 'approval') {
        await page.getByRole('link', { name: 'development-only' }).first().click();
        await page.getByRole('checkbox', { name: 'I reviewed this request', exact: true }).check();
        await page.getByRole('button', { name: 'Approve once', exact: true }).click();
        await expect(page.locator('.approval-state')).toHaveText('Status: approved');
        await dev.restart(() => fs.writeFileSync(dev.watched, 'approved'));
        await expect.poll(() => toolbar.getAttribute('data-generation')).toBe(dev.generation());
        await expect(page.locator('.approval-state')).toHaveText('Status: approved');
      } else {
        const sent = [];
        page.on('websocket', socket => socket.on('framesent', frame => sent.push(String(frame.payload))));
        if (surface === 'desktop') {
          await page.getByRole('button', { name: 'Check desktop status' }).click();
          await expect(page.locator('#desktop-status')).toContainText('running');
          diagnostics.expectedConsole.push(dev.url.replace(/^http/, 'ws') + '/desktop/ws?attachment=');
          await page.getByLabel('Unix account password').fill('reject-sample-password');
          await page.getByRole('button', { name: 'Connect to desktop', exact: true }).click();
          await expect(page.locator('#status')).toContainText('Unix password');
          await expect(page.locator('#password')).toBeEnabled();
          await expect(page.locator('#password')).toHaveValue('');
          await expect(page.getByRole('button', { name: 'Connect to desktop', exact: true })).toBeEnabled();
        }
        await page.getByLabel('Unix account password').fill('synthetic-no-login');
        await page.getByRole('button', { name: `Connect to ${surface}`, exact: true }).click();
        await expect(page.locator('#screen canvas').first()).toBeVisible();
        await expect(page.locator('#password')).toHaveValue('');
        await expect.poll(() => page.locator('#screen canvas').first().evaluate(canvas =>
          Array.from(canvas.getContext('2d').getImageData(10, 10, 1, 1).data))).toEqual([64, 128, 192, 255]);
        if (surface === 'desktop') {
          await page.getByRole('button', { name: 'Take control', exact: true }).click();
          await expect(page.getByRole('button', { name: 'You have control' })).toHaveAttribute('aria-pressed', 'true');
        }
        for (const id of ['screen', `${surface}-keyboard`]) {
          const target = page.locator('#' + id);
          if (id !== 'screen')
            await page.getByRole('button', { name: 'Keyboard', exact: true }).click();
          await target.focus();
          await page.keyboard.press('Tab');
          await expect(target).toBeFocused(); // Tab still reaches the remote application.
          if (id === 'screen') await page.keyboard.down('a');
          await page.keyboard.press('Control+Alt+Shift');
          await expect(page.getByRole('button', { name: 'Keyboard', exact: true })).toBeFocused();
          if (id === 'screen') {
            await expect.poll(() => sent.join('').includes('3.key,2.97,1.0;')).toBe(true);
            await page.keyboard.up('a');
          }
          await page.keyboard.press('Tab');
          await expect(page.getByRole('button', { name: 'Keyboard', exact: true })).not.toBeFocused();
        }
        if (surface === 'desktop') {
          await page.getByRole('button', { name: 'Observe only', exact: true }).click();
        }
        await page.getByRole('button', { name: surface === 'desktop' ? 'Disconnect browser session' : 'Disconnect', exact: true }).click();
        await expect(page.locator('#screen')).toBeEmpty();
        await reload();
      }
      await dev.restart(() => toolbar.getByRole('button', { name: 'Reset sample data' }).click());
      await waitForGeneration();
      if (surface === 'approval') {
        await page.getByRole('link', { name: 'development-only' }).first().click();
        await expect(page.getByRole('button', { name: 'Approve once', exact: true })).toBeVisible();
      }
      for (const name of ['minimal', 'empty']) {
        await scenario(name);
        if (surface === 'approval' && name === 'empty') await expect(page.getByRole('link', { name: 'development-only' })).toHaveCount(0);
      }
      if (surface === 'approval') diagnostics.allowed.add(entry);
      await scenario('degraded');
      if (surface === 'pairing') {
        diagnostics.allowed.add(dev.url + '/pair/t3code');
        await page.getByRole('button', { name: 'Pair another T3 Code client' }).click();
        await expect(page.getByRole('heading', { name: 'Could not create pairing link' })).toBeVisible();
      } else if (surface === 'approval') {
        await expect(page.getByText('Request unavailable. No approval was submitted.')).toBeVisible();
      } else {
        diagnostics.allowed.add(dev.url + `/${surface}/session`);
        if (surface === 'console') diagnostics.expectedConsole.push(dev.url.replace(/^http/, 'ws') + '/console/ws?attachment=');
        await page.getByLabel('Unix account password').fill('synthetic-no-login');
        await page.getByRole('button', { name: `Connect to ${surface}`, exact: true }).click();
        if (surface === 'console') await expect(page.locator('#status')).toContainText('Console connection failed');
        else await expect(page.locator('#status')).toContainText('unavailable');
      }
      await page.goto('about:blank');
    });
  });
}
