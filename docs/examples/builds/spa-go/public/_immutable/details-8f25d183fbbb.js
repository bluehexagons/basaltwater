export function showDetails(container, text) {
  const words = text.trim().match(/\S+/g) || [];
  const title = document.createElement('h2');
  title.textContent = 'Draft details';
  title.tabIndex = -1;
  const summary = document.createElement('p');
  summary.textContent = words.length + (words.length === 1 ? ' word' : ' words') +
    ' · ' + Array.from(text).length + ' characters';
  const preview = document.createElement('blockquote');
  preview.textContent = text || 'Your draft is empty.';
  const edit = document.createElement('a');
  edit.href = './';
  edit.textContent = 'Continue editing';
  edit.dataset.route = '';
  container.replaceChildren(title, summary, preview, edit);
  title.focus();
}
