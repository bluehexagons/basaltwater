"use strict";
(() => {
    for (const button of document.querySelectorAll('[data-pve-copy]')) {
        if (!(button instanceof HTMLButtonElement))
            continue;
        const row = button.parentElement;
        const field = row?.querySelector('[data-pve-address]');
        const status = row?.querySelector('[data-pve-copy-status]');
        if (!(field instanceof HTMLInputElement) || !(status instanceof HTMLElement))
            continue;
        button.addEventListener('click', async () => {
            try {
                await navigator.clipboard.writeText(field.value);
                status.textContent = 'Address copied.';
            }
            catch {
                field.focus();
                field.select();
                status.textContent = 'Address selected. Use your device’s Copy command.';
            }
        });
        button.hidden = false;
    }
})();
