'use strict';

// Deliberately separate from the synthetic suite. Never record traces or
// screenshots of an installed panel. The password arrives only over stdin.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
const {strict: assert} = require('node:assert');
const config = JSON.parse(fs.readFileSync(0, 'utf8'));
const playwright = require(config.module);
const {origin} = new URL(config.url);

async function check(engine) {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'profile-'));
  const profile = path.join(home, 'browser');
  const db = engine === 'firefox' ? profile : path.join(home, '.pki/nssdb');
  fs.mkdirSync(db, {recursive: true, mode: 0o700});
  execFileSync('certutil', ['-N', '--empty-password', '-d', 'sql:' + db]);
  execFileSync('certutil', ['-A', '-d', 'sql:' + db, '-n', 'Test panel', '-t', 'C,,', '-i', config.ca]);
  const context = await playwright[engine].launchPersistentContext(profile, {
    env: {...process.env, HOME: home}, chromiumSandbox: true, serviceWorkers: 'block',
    firefoxUserPrefs: {'security.enterprise_roots.enabled': false},
    httpCredentials: {origin, username: config.username, password: config.password},
  });
  let step = 'dashboard';
  try {
    await context.route('**/*', route => {
      const request = route.request();
      const allowed = new URL(request.url()).origin === origin && request.method() === 'GET';
      return allowed ? route.continue() : route.abort();
    });
    const page = await context.newPage();
    page.setDefaultTimeout(12000);
    let errors = 0;
    page.on('pageerror', () => errors++);
    const visit = async target => {
      step = target;
      const response = await page.goto(origin + target);
      assert.equal(response.status(), 200);
      assert.equal(page.url(), origin + target);
      await page.locator('main h1').first().waitFor();
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    };

    await visit('/');
    step = 'versioned script and host refresh';
    const script = page.locator('script[src^="/assets/panel-refresh.js"]');
    assert.equal(await script.getAttribute('src'), config.script);
    const host = page.locator('[data-panel-resource="host"]');
    const pause = host.locator('[data-panel-pause]');
    await pause.click();
    assert.equal(await pause.textContent(), 'Resume updates');
    const [reading] = await Promise.all([
      page.waitForResponse(origin + '/api/panel/v1/host'),
      host.locator('[data-panel-refresh]').click(),
    ]);
    assert([200, 304].includes(reading.status()));
    await pause.click();
    assert.equal(await pause.textContent(), 'Pause updates');

    await page.setViewportSize({width: 375, height: 812});
    for (const target of ['/services', '/storage', ...(config.publishing ?
      ['/credentials', '/publishing', '/publishing/github-project'] : [])]) {
      // Leave room for live reads on the rate-limited HTTPS proxy.
      await page.waitForTimeout(1500);
      await visit(target);
    }
    if (config.publishing) {
      step = 'repository discovery and manual entry';
      const repo = page.locator('input[name="github_repository"]');
      await repo.fill('example/sample');
      await page.locator('[data-github-retry]:enabled').waitFor({timeout: 35000});
      assert.equal(await repo.inputValue(), 'example/sample');
      assert(await page.locator('[data-github-results-status]').textContent());
    }
    assert.equal(errors, 0);
    console.log(engine, context.browser().version(), 'passed');
  } catch {
    throw new Error(engine + ' failed at ' + step);
  } finally {
    await context.close();
  }
}

(async () => {
  for (const engine of ['chromium', 'firefox']) await check(engine);
})().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
