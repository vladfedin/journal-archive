const byId = id => document.getElementById(id);
const fontStacks = {
  serif: 'Georgia, "Times New Roman", serif', times: '"Times New Roman", serif',
  sans: 'Arial, sans-serif', original: 'system-ui, sans-serif'
};

function refresh() {
  byId('options').disabled = !byId('enabled').checked;
  const preview = byId('preview');
  preview.style.fontFamily = fontStacks[byId('font').value];
  preview.style.backgroundColor = {warm: '#fbf7ee', white: '#fff', native: '#edf4fc'}[byId('paper').value];
  preview.style.fontSize = byId('size').value + 'px';
  preview.style.lineHeight = byId('leading').value;
  for (const output of document.querySelectorAll('output')) {
    const input = byId(output.htmlFor[0]);
    output.value = input.value.replace('.', ',') + (input.id === 'leading' ? '' : ' px');
  }
}

function show(settings) {
  for (const [id, value] of Object.entries(settings)) {
    const input = byId(id);
    if (input.type === 'checkbox') input.checked = value;
    else input.value = value;
  }
  refresh();
}

async function save(values) {
  try {
    await chrome.storage.local.set(values);
    byId('status').textContent = '';
  } catch {
    byId('status').textContent = 'Ошибка сохранения';
  }
}

chrome.storage.local.get(readingDefaults).then(saved => {
  show(readSettings(saved));
  document.addEventListener('input', ({target}) => {
    if (!Object.hasOwn(readingDefaults, target.id)) return;
    const value = target.type === 'checkbox' ? target.checked :
      target.type === 'range' ? target.valueAsNumber : target.value;
    refresh();
    save({[target.id]: value});
  });
  byId('reset').onclick = () => {
    show(readingDefaults);
    save(readingDefaults);
  };
});
