"use strict";

// Passed to node -e by run_in_chromium. No URLs or project selectors on argv.
const { chromium } = require(process.argv[1]);
const plan = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const origin = new URL(plan.url).origin;
const report = { engine: "chromium", runs: [], errors: {} };
const roles = new Set([
  "button",
  "link",
  "textbox",
  "searchbox",
  "combobox",
  "listbox",
  "checkbox",
  "radio",
  "switch",
  "slider",
  "spinbutton",
  "tab",
  "menuitem",
]);

// Only return bounded diagnostics, never DOM text, input values, URLs or selectors.
function inspectDocument() {
  const issues = {};
  const root = document.documentElement;
  if (!root.lang.trim()) issues.missing_language = 1;
  if (!document.title.trim()) issues.missing_title = 1;
  const overflow = root.scrollWidth - root.clientWidth;
  if (overflow > 1) issues.horizontal_overflow = 1;
  const ids = new Set();
  for (const element of document.querySelectorAll("[id]")) {
    if (!element.id) continue;
    if (ids.has(element.id)) issues.duplicate_id = (issues.duplicate_id || 0) + 1;
    ids.add(element.id);
  }
  const images = [...document.querySelectorAll("img:not([alt])")].filter(
    (img) =>
      img.getClientRects().length &&
      !img.closest('[aria-hidden="true"]') &&
      !img.matches('[role="presentation"],[role="none"],[aria-label],[aria-labelledby]'),
  );
  if (images.length) issues.missing_image_text = images.length;
  return { issues, overflow: Math.max(0, overflow) };
}

async function check(browser, scenario, width) {
  const row = {
    name: scenario.name,
    width,
    steps_completed: 0,
    checks: 0,
    overflow_px: 0,
    findings: [],
  };
  report.runs.push(row);
  let step = 0;
  const seen = new Set();
  function note(issue, count = 1) {
    if (seen.has(issue)) return;
    seen.add(issue);
    report.errors[issue] = (report.errors[issue] || 0) + 1;
    row.findings.push({ issue, step, count });
  }
  const context = await browser.newContext({
    viewport: { width, height: 800 },
    serviceWorkers: "block",
  });
  let phase = "navigation";
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(plan.wait);
    const client = await context.newCDPSession(page);
    await page.route("**/*", (route) => {
      const request = route.request();
      if (
        request.isNavigationRequest() &&
        request.frame() === page.mainFrame() &&
        new URL(request.url()).origin !== origin
      ) {
        note("origin_changed");
        return route.abort();
      }
      return route.continue();
    });
    page.on("pageerror", () => note("page_exception"));
    page.on("response", (response) => {
      if (response.status() >= 400) note("http_error");
    });
    page.on("requestfailed", () => note("request_failed"));
    await page.addInitScript(() => {
      window.__bwResourceFailure = false;
      addEventListener(
        "error",
        (event) => {
          if (event.target instanceof HTMLScriptElement || event.target instanceof HTMLLinkElement)
            window.__bwResourceFailure = true;
        },
        true,
      );
    });
    const locate = (selector) => page.locator("css=" + selector);
    async function inspect() {
      phase = "inspection";
      if (new URL(page.url()).origin !== origin) {
        note("origin_changed");
        throw new Error();
      }
      await page.evaluate(async () => {
        await document.fonts.ready;
        await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      });
      const { issues, overflow } = await page.evaluate(inspectDocument);
      row.overflow_px = Math.max(row.overflow_px, overflow);
      for (const [issue, count] of Object.entries(issues)) note(issue, count);
      if (await page.evaluate(() => window.__bwResourceFailure)) note("resource_error");
      const { nodes } = await client.send("Accessibility.getFullAXTree");
      const missing = nodes.filter(
        (node) =>
          !node.ignored && roles.has(node.role?.value) && !String(node.name?.value ?? "").trim(),
      );
      if (missing.length) note("unnamed_control", missing.length);
      row.checks++;
    }
    await page.goto(plan.url, { timeout: 15000 });
    phase = "readiness";
    await locate(scenario.ready).waitFor({ state: "visible" });
    await inspect();
    for (const action of scenario.steps || []) {
      step++;
      phase = "action";
      if (new URL(page.url()).origin !== origin) {
        note("origin_changed");
        break;
      }
      const target = action.visible ?? action.hidden ?? action.focused;
      const expected = action.visible ? "visible" : action.hidden ? "hidden" : "focused";
      async function matches() {
        if (expected === "focused")
          return page.evaluate(
            (css) => document.querySelector(css) === document.activeElement,
            target,
          );
        const visible = await locate(target).isVisible();
        return expected === "visible" ? visible : !visible;
      }
      if (await matches()) {
        note("outcome_already_met");
        break;
      }
      if (action.click) await locate(action.click).click();
      else await page.keyboard.press(action.press);
      phase = "outcome";
      if (expected === "focused") {
        await page.waitForFunction(
          (css) => document.querySelector(css) === document.activeElement,
          target,
        );
      } else {
        await locate(target).waitFor({ state: expected });
      }
      row.steps_completed++;
      await inspect();
    }
  } catch (error) {
    note(phase + (error.name === "TimeoutError" ? "_timeout" : "_failed"));
  } finally {
    await context.close();
    row.ok = !row.findings.length;
  }
}

(async () => {
  const browser = await chromium.launch({
    headless: true,
    executablePath: chromium.executablePath(),
  });
  try {
    report.browser_version = browser.version();
    for (const scenario of plan.cases)
      for (const width of plan.widths) await check(browser, scenario, width);
  } finally {
    await browser.close();
  }
})()
  .catch(() => {
    report.failed_stage = "browser";
  })
  .finally(() => process.stdout.write(JSON.stringify(report)));
