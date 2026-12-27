const form = document.querySelector('form');
const note = document.querySelector('textarea');
const save = form.querySelector('button');
const status = document.querySelector('[role=status]');
const details = document.querySelector('#details');
const base = new URL('.', document.baseURI);
const key = 'field-notes:' + base.pathname;
let generation = 0;
let pending;
try {
  note.value = sessionStorage.getItem(key + ':draft') ?? localStorage.getItem(key) ?? '';
} catch {
  status.textContent = 'Browser storage is unavailable. Copy your text before leaving.';
}
save.disabled = false;
note.addEventListener('input', () => {
  try {
    sessionStorage.setItem(key + ':draft', note.value);
    status.textContent = 'Draft in this tab';
  } catch {
    status.textContent = 'Storage is full or unavailable. Copy your text before leaving.';
  }
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (pending) return;
  const snapshot = note.value;
  const request = pending = new AbortController();
  const timer = setTimeout(() => request.abort(), 10000);
  save.setAttribute('aria-disabled', 'true');
  status.textContent = 'Checking the API…';
  try {
    // This example saves locally. Never send the contents of a note.
    const reply = await fetch('/api/echo?message=ready', {signal: request.signal, cache: 'no-store'});
    if (!reply.ok || !(await reply.json()).revision) throw Error();
    if (pending !== request) return;
    localStorage.setItem(key, snapshot);
    if (note.value === snapshot) {
      sessionStorage.removeItem(key + ':draft');
      status.textContent = 'Saved on this device.';
    } else {
      status.textContent = 'Earlier version saved. Save again to include your latest edits.';
    }
    save.textContent = 'Save';
  } catch {
    if (pending !== request) return;
    status.textContent = 'Could not save. Your draft is still here.';
    save.textContent = 'Retry';
  } finally {
    clearTimeout(timer);
    if (pending === request) {
      save.removeAttribute('aria-disabled');
      pending = null;
    }
  }
});

async function render(moveFocus) {
  const current = ++generation;
  const main = document.querySelector('main');
  delete main.dataset.ready;
  const viewing = location.pathname === base.pathname + 'details';
  form.hidden = viewing;
  details.hidden = !viewing;
  if (!viewing) {
    main.dataset.ready = 'true';
    if (moveFocus) note.focus();
    return;
  }
  details.textContent = 'Opening details…';
  try {
    const {showDetails} = await import('./details-8f25d183fbbb.js');
    if (current !== generation) return;
    showDetails(details, note.value);
    main.dataset.ready = 'true';
  } catch {
    if (current !== generation) return;
    const reload = document.createElement('button');
    reload.textContent = 'Reload';
    reload.onclick = () => location.reload();
    const edit = document.createElement('a');
    edit.href = './';
    edit.textContent = 'Continue editing';
    edit.dataset.route = '';
    details.replaceChildren('Details could not load. Copy any unsaved text before reloading. ', edit, ' ', reload);
    edit.focus();
  }
}

document.addEventListener('click', event => {
  const link = event.target.closest('a[data-route]');
  if (!link || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  history.pushState(null, '', link.href);
  render(true);
});
addEventListener('popstate', () => render(true));
render(false);
