"""Progressive enhancement for the public CA enrollment instructions."""

from __future__ import annotations

import base64
import hashlib


PRESET_BUTTONS = '''<div class="trust-presets" data-trust-presets hidden aria-label="Common certificate setups">
<button type="button" data-trust-preset="arch:fish:chromium">CachyOS · Chrome</button>
<button type="button" data-trust-preset="arch:fish:firefox">CachyOS · Firefox</button>
<button type="button" data-trust-preset="windows:posix:system">Windows · Edge / Chrome</button>
<button type="button" data-trust-preset="macos:posix:system">macOS · Safari</button>
</div>'''


STYLE = """
.trust-presets { display: flex; flex-wrap: wrap; gap: 8px; }
.trust-presets button { min-height: 44px; white-space: normal; }
.trust-picker { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px;
  padding: 14px; margin: 16px 0; border: 1px solid var(--line); border-radius: 10px; }
.trust-picker label { min-width: 0; font-weight: 650; font-size: .85rem; }
.trust-picker small { display: block; margin-top: 6px; color: var(--muted); font-weight: 400; }
.trust-script-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
.trust-script-head h3 { margin: 0; font-size: 1rem; }
.trust-script-head button { min-height: 44px; }
.trust-script-output { display: block; width: 100%; height: 24rem; margin: 12px 0;
  padding: 14px; border: 1px solid var(--line); border-radius: 8px; resize: vertical;
  background: var(--bg); color: var(--text); font: .8rem/1.6 "DejaVu Sans Mono", monospace;
  white-space: pre; overflow: auto; }
.trust-copy-status { min-height: 1.5em; color: var(--muted); font-size: .85rem; margin: 0; }
.trust-next { padding: 12px 14px; border-left: 3px solid var(--sea); background: var(--sea-soft); }
[hidden] { display: none !important; }
@media (max-width: 650px) { .trust-picker { grid-template-columns: 1fr; gap: 12px; }
  .trust-script-head { align-items: stretch; flex-direction: column; }
  .trust-script-output { height: 22rem; } }
""".strip()

SCRIPT = r"""(() => {
  const panel = document.querySelector('[data-trust-installer]');
  if (!panel) return;
  const platform = panel.querySelector('[data-trust-platform]');
  const shell = panel.querySelector('[data-trust-shell]');
  const method = panel.querySelector('[data-trust-method]');
  const browser = panel.querySelector('[data-trust-browser]');
  const output = panel.querySelector('[data-trust-output]');
  const status = panel.querySelector('[data-trust-status]');
  const templates = [...panel.querySelectorAll('template[data-platform]')];
  const os = navigator.userAgentData?.platform || navigator.platform || '';
  if (/Mac/i.test(os)) platform.value = 'macos';
  if (/Win/i.test(os)) platform.value = 'windows';
  function update() {
    const windows = platform.value === 'windows';
    const linux = !windows && platform.value !== 'macos';
    shell.closest('label').hidden = windows;
    if (browser) browser.closest('label').hidden = !linux;
    const client = linux ? browser?.value || 'system' : 'system';
    const selected = templates.find(item => item.dataset.platform === platform.value &&
      item.dataset.method === method.value && item.dataset.shell === (windows ? 'powershell' : shell.value) &&
      (item.dataset.browser || 'system') === client);
    output.value = selected.content.textContent;
    panel.querySelector('[data-trust-title]').textContent =
      platform.selectedOptions[0].textContent + (windows ? '' : ' · ' + shell.selectedOptions[0].textContent) +
      (linux && browser ? ' · ' + browser.selectedOptions[0].textContent : '');
    panel.querySelector('[data-trust-method-note]').textContent = {
      http: 'Allow TCP port 8442 from this device for first enrollment.',
      https: 'Use this when your terminal already trusts the HTTPS endpoint. Each download attempt requires valid TLS.',
      file: 'Transfer basaltwater-ca.crt through SSH or another trusted channel. Run this script in the folder containing the file, or set its path in the script.'
    }[method.value];
    if (panel.dataset.trustIpFallback && method.value !== 'file') {
      panel.querySelector('[data-trust-method-note]').textContent +=
        ' If the first download fails, the script retries using the server IP.';
    }
    status.textContent = '';
  }
  platform.addEventListener('change', () => {
    shell.value = platform.value === 'arch' ? 'fish' : 'posix';
    update();
  });
  shell.addEventListener('change', update);
  method.addEventListener('change', update);
  browser?.addEventListener('change', update);
  document.querySelectorAll('[data-trust-preset]').forEach(button => {
    button.addEventListener('click', () => {
      const [os, terminal, client] = button.dataset.trustPreset.split(':');
      platform.value = os;
      shell.value = terminal;
      if (browser) browser.value = client;
      // Preserve the chosen source, including a locally transferred certificate.
      update();
      const disclosure = panel.closest('details');
      if (disclosure) disclosure.open = true;
      output.focus();
    });
  });
  document.querySelectorAll('[data-trust-presets]').forEach(group => { group.hidden = false; });
  panel.querySelector('[data-trust-copy]').addEventListener('click', async () => {
    const copied = output.value;
    try {
      await navigator.clipboard.writeText(copied);
      status.textContent = output.value === copied ? 'Script copied. Paste it into your local terminal.' : 'Selection changed; copy the current script again.';
    } catch {
      output.focus();
      output.select();
      status.textContent = 'Script selected. Use your device’s Copy command (Ctrl+C or ⌘C).';
    }
  });
  panel.querySelector('[data-trust-controls]').hidden = false;
  panel.querySelector('[data-trust-selected]').hidden = false;
  panel.querySelector('[data-trust-fallback]').hidden = true;
  update();
  function openLinkedHelp() {
    const disclosure = panel.closest('details');
    if (location.hash === '#trust' && disclosure) disclosure.open = true;
  }
  window.addEventListener('hashchange', openLinkedHelp);
  openLinkedHelp();
})();""".strip()

SCRIPT_CSP = "'sha256-" + base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode() + "'"
