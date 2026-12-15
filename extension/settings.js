const readingDefaults = Object.freeze({
  enabled: true, font: 'serif', paper: 'white', buttons: 'ink', size: 19, leading: 1.55, width: 840,
  inset: 0, paragraphs: 0.6,
  sidebar: 'links', rail: true, streams: true, ads: true, comments: true, css: ''
});
const choices = {
  font: ['serif','times','sans','original'],
  paper: ['white','warm','native'],
  buttons: ['ink','native'],
  sidebar: ['hidden','links','all']
};
const ranges = {
  size: [14,30,1], leading: [1.2,2,0.05], width: [540,1440,10],
  inset: [0,48,2], paragraphs: [0,2,0.1]
};
const cssLimit = 20000;
const cssBlockedText = 'url(), @import, @font-face, image-set(), src(), expression(), javascript: и обратной косой черты';
// Own rules must not load anything from the network or hide a URL behind an escape.
const cssBlocked = /@import|@font-face|url\s*\(|src\s*\(|image-set\s*\(|expression\s*\(|javascript:|\\/i;

function valid(key, value) {
  if (!Object.hasOwn(readingDefaults, key)) return false;
  if (key === 'css') return typeof value === 'string' && value.length <= cssLimit && !cssBlocked.test(value);
  if (choices[key]) return choices[key].includes(value);
  if (!ranges[key]) return typeof value === 'boolean';
  const [min,max,step] = ranges[key];
  const steps = (value-min)/step;
  return Number.isFinite(value) && value>=min && value<=max && Math.abs(steps-Math.round(steps))<1e-7;
}

function readSettings(saved) {
  const values = {...readingDefaults};
  for (const key of Object.keys(values)) {
    if (valid(key,saved[key])) values[key] = saved[key];
  }
  return values;
}

function hint(key) {
  if (key === 'css') return 'строка до '+cssLimit+' знаков без '+cssBlockedText;
  const range=ranges[key];
  return range ? range[0]+'–'+range[1]+', шаг '+range[2] : choices[key]?.join(', ') || 'true или false';
}

// Returns only the settings present in the text. "note" lets an agent mark each edit of settings.json,
// so the same values are applied again. An empty object is allowed for the file.
function parseChanges(text, allowEmpty=false) {
  let obj;
  try { obj=JSON.parse(text.trim().replace(/^```(?:json)?\s*([\s\S]*?)\s*```$/i,'$1')); }
  catch { throw Error('Проверьте синтаксис JSON. Вставьте только объект настроек.'); }
  if (!obj || Array.isArray(obj) || typeof obj !== 'object')
    throw Error('Нужен объект JSON.');
  const changes = {};
  for (const [key,value] of Object.entries(obj)) {
    if (key === 'note') {
      if (typeof value !== 'string' || value.length > 300) throw Error('«note» — строка до 300 знаков.');
      continue;
    }
    if (!Object.hasOwn(readingDefaults,key)) throw Error('Неизвестный параметр «'+key.slice(0,40)+'».');
    if (!valid(key,value)) throw Error('Для «'+key+'» допустимы: '+hint(key)+'.');
    changes[key] = value;
  }
  if (!allowEmpty && !Object.keys(changes).length) throw Error('Нужен непустой объект JSON.');
  return changes;
}

function parseSettings(text, base) {
  return {...base,...parseChanges(text)};
}

// An agent with access to the extension folder writes the wanted changes to settings.json.
// The file is applied once per edit, so later changes made in the popup stay in place.
// Only the listed keys are stored; the rest keep following the defaults.
// Returns 'current', 'applied', 'error' or 'waiting' (a preview in the popup is not settled yet).
async function applyAgentFile() {
  const saved = await chrome.storage.local.get({agentFile: null, agentFileError: null, readingDraft: null});
  let text = null;
  try {
    const response = await fetch(chrome.runtime.getURL('settings.json'), {cache: 'no-store'});
    if (response.ok) text = await response.text();
  } catch {}
  let changes;
  try {
    if (text === null || text === saved.agentFile) throw null;
    changes = parseChanges(text, true);
  } catch (error) {
    if (error) {
      await chrome.storage.local.set({agentFileError: error.message});
      return 'error';
    }
    if (saved.agentFileError) await chrome.storage.local.set({agentFileError: null});
    return 'current';
  }
  if (saved.readingDraft) {
    if (saved.agentFileError) await chrome.storage.local.set({agentFileError: null});
    return 'waiting';
  }
  await chrome.storage.local.set({...changes, agentFile: text, agentFileError: null});
  return 'applied';
}

// Up to 1.1 the left menu was hidden by default, and «Сбросить» or «Оставить» stored that default.
// Since 1.2 the menu keeps «Новый пост» and the main sections, so the stored old default is dropped once.
async function migrateSettings() {
  const {settingsVersion, sidebar} = await chrome.storage.local.get(['settingsVersion', 'sidebar']);
  if (settingsVersion >= 2) return;
  if (sidebar === 'hidden') await chrome.storage.local.remove('sidebar');
  await chrome.storage.local.set({settingsVersion: 2});
}

function agentRequest(guide, settings) {
  return guide.trim() + '\n\n## Текущие настройки\n\n' + JSON.stringify(settings, null, 2);
}
