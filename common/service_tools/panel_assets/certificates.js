"use strict";
(() => {
    const panel = document.querySelector('[data-trust-installer]');
    if (!(panel instanceof HTMLElement))
        return;
    const platform = panel.querySelector('[data-trust-platform]');
    const shell = panel.querySelector('[data-trust-shell]');
    const method = panel.querySelector('[data-trust-method]');
    const browser = panel.querySelector('[data-trust-browser]');
    const output = panel.querySelector('[data-trust-output]');
    const status = panel.querySelector('[data-trust-status]');
    const title = panel.querySelector('[data-trust-title]');
    const methodNote = panel.querySelector('[data-trust-method-note]');
    const copy = panel.querySelector('[data-trust-copy]');
    const controls = panel.querySelector('[data-trust-controls]');
    const selectedPanel = panel.querySelector('[data-trust-selected]');
    const fallback = panel.querySelector('[data-trust-fallback]');
    if (!(platform instanceof HTMLSelectElement) || !(shell instanceof HTMLSelectElement) ||
        !(method instanceof HTMLSelectElement) || (browser !== null && !(browser instanceof HTMLSelectElement)) ||
        !(output instanceof HTMLTextAreaElement) || !(status instanceof HTMLElement) ||
        !(title instanceof HTMLElement) || !(methodNote instanceof HTMLElement) || !(copy instanceof HTMLElement) ||
        !(controls instanceof HTMLElement) || !(selectedPanel instanceof HTMLElement) ||
        !(fallback instanceof HTMLElement))
        return;
    const templates = [...panel.querySelectorAll('template[data-platform]')];
    const shellLabel = shell.closest('label');
    const browserLabel = browser?.closest('label');
    const disclosure = panel.closest('details');
    const methodNotes = new Map([
        ['http', 'Allow TCP port 8442 from this device for first enrollment.'],
        ['https', 'Use this when your terminal already trusts the HTTPS endpoint. Each download attempt requires valid TLS.'],
        ['file', 'Transfer basaltwater-ca.crt through SSH or another trusted channel. Run this script in the folder containing the file, or set its path in the script.'],
    ]);
    const clientNavigator = navigator;
    const os = clientNavigator.userAgentData?.platform || navigator.platform || '';
    if (/Mac/i.test(os))
        platform.value = 'macos';
    if (/Win/i.test(os))
        platform.value = 'windows';
    const update = () => {
        const windows = platform.value === 'windows';
        const linux = !windows && platform.value !== 'macos';
        const terminal = windows ? 'powershell' : shell.value;
        const client = linux ? browser?.value || 'system' : 'system';
        const selected = templates.find(item => item.dataset.platform === platform.value && item.dataset.method === method.value &&
            item.dataset.shell === terminal && (item.dataset.browser || 'system') === client);
        const script = selected?.content.textContent;
        const note = methodNotes.get(method.value);
        if (!script || !note)
            return false;
        if (shellLabel)
            shellLabel.hidden = windows;
        if (browserLabel)
            browserLabel.hidden = !linux;
        output.value = script;
        const titleParts = [platform.selectedOptions[0]?.textContent];
        if (!windows)
            titleParts.push(shell.selectedOptions[0]?.textContent);
        if (linux && browser)
            titleParts.push(browser.selectedOptions[0]?.textContent);
        title.textContent = titleParts.join(' · ');
        methodNote.textContent = note;
        if (panel.dataset.trustIpFallback && method.value !== 'file') {
            methodNote.textContent += ' If the first download fails, the script retries using the server IP.';
        }
        status.textContent = '';
        return true;
    };
    if (!update())
        return;
    platform.addEventListener('change', () => {
        shell.value = platform.value === 'arch' ? 'fish' : 'posix';
        update();
    });
    shell.addEventListener('change', update);
    method.addEventListener('change', update);
    browser?.addEventListener('change', update);
    for (const button of document.querySelectorAll('[data-trust-preset]')) {
        if (!(button instanceof HTMLElement))
            continue;
        const [platformValue, terminal, client] = button.dataset.trustPreset?.split(':') ?? [];
        if (!platformValue || !terminal || !client)
            continue;
        button.addEventListener('click', () => {
            platform.value = platformValue;
            shell.value = terminal;
            if (browser)
                browser.value = client;
            // Preserve the chosen source, including a locally transferred certificate.
            update();
            if (disclosure)
                disclosure.open = true;
            output.focus();
        });
    }
    for (const group of document.querySelectorAll('[data-trust-presets]')) {
        if (group instanceof HTMLElement)
            group.hidden = false;
    }
    copy.addEventListener('click', async () => {
        const copied = output.value;
        try {
            await navigator.clipboard.writeText(copied);
            status.textContent = output.value === copied
                ? 'Script copied. Paste it into your local terminal.'
                : 'Selection changed; copy the current script again.';
        }
        catch {
            output.focus();
            output.select();
            status.textContent = 'Script selected. Use your device’s Copy command (Ctrl+C or ⌘C).';
        }
    });
    controls.hidden = false;
    selectedPanel.hidden = false;
    fallback.hidden = true;
    const openLinkedHelp = () => {
        if (location.hash === '#trust' && disclosure)
            disclosure.open = true;
    };
    window.addEventListener('hashchange', openLinkedHelp);
    openLinkedHelp();
})();
