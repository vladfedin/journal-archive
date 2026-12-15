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
    output.value = input.value.replace('.', ',') + (input.id === 'leading' ? '' : input.id === 'paragraphs' ? ' em' : ' px');
  }
}

function show(settings) {
  for (const [id, value] of Object.entries(settings)) {
    const input = byId(id);
    if (!input) continue;
    if (input.type === 'checkbox') input.checked = value;
    else input.value = value;
  }
  refresh();
}

let settings, draft, guide = '';
function fileNote(state, error) {
  const note = byId('file-note');
  note.textContent = error ? 'settings.json не применён. ' + error :
    state === 'waiting' ? 'settings.json применится, когда вы оставите или отмените примерку.' : '';
  note.classList.toggle('error', Boolean(error));
  note.hidden = !note.textContent;
}
async function checkFile() {
  const state = await applyAgentFile().catch(() => 'current');
  const {agentFileError} = await chrome.storage.local.get({agentFileError: null});
  fileNote(state, agentFileError);
  return state;
}
const statusLine = byId('status');
function message(text='', error=false) {
  statusLine.textContent=text;
  statusLine.classList.toggle('error',error);
}
function panel(id) {
  for (const section of ['controls','editor','trial']) byId(section).hidden=section!==id;
  byId('enabled').disabled=id!=='controls';
  message();
}
async function save(values) {
  try {
    await chrome.storage.local.set(values);
    message();
    return true;
  } catch {
    message('Не удалось сохранить настройки.',true);
    return false;
  }
}
function edit() {
  byId('json').value=JSON.stringify(settings,null,2);
  panel('editor');
}
async function copy(text) {
  // Chrome closes the popup when the reader switches to the agent.
  // Remember where to return, without retaining any clipboard data.
  chrome.storage.session.set({returnToEditor: true});
  try {
    await navigator.clipboard.writeText(text);
    message('Скопировано');
    byId('json').select();
  } catch {
    byId('json').value=text;
    byId('json').select();
    message('Текст выделен. Скопируйте его с клавиатуры.');
  }
}
async function finish(keep) {
  // Store only what the preview changed, so untouched settings keep following the defaults.
  const changes=keep?Object.fromEntries(Object.entries(draft).filter(([key,value])=>value!==settings[key])):{};
  if(!await save({...changes,readingDraft:null}))return;
  draft=null;
  if(await checkFile()==='applied'||keep)
    settings=readSettings(await chrome.storage.local.get(readingDefaults));
  show(settings);
  panel('controls');
}
migrateSettings().catch(() => {}).then(checkFile).then(() => Promise.all([
  chrome.storage.local.get({...readingDefaults, readingDraft:null}),
  chrome.storage.session.get('returnToEditor'),
  fetch('AGENT.md').then(response => response.text()).catch(() => '')
])).then(([saved, session, text]) => {
  guide=text;
  settings=readSettings(saved);
  draft = saved.readingDraft ? readSettings(saved.readingDraft) : null;
  show(draft || settings);
  if (draft) {
    panel('trial');
  } else if (session.returnToEditor) {
    edit();
    byId('json').select();
  }
  document.addEventListener('input', ({target})=>{
    if(!Object.hasOwn(readingDefaults,target.id))return;
    const value=target.type==='checkbox'?target.checked:
      target.type==='range'?target.valueAsNumber:target.value;
    refresh();
    settings[target.id]=value;
    save({[target.id]:value});
  });
  byId('reset').onclick=async()=>{
    try {
      // Without stored values every setting follows the defaults of the installed version.
      await chrome.storage.local.remove(Object.keys(readingDefaults));
      settings={...readingDefaults};
      show(settings);
      message();
    } catch {
      message('Не удалось сохранить настройки.',true);
    }
  };
  byId('agent').onclick=edit;
  byId('back').onclick = () => {
    chrome.storage.session.remove('returnToEditor');
    panel('controls');
  };
  byId('copy-guide').onclick=()=>copy(agentRequest(guide,settings));
  byId('copy-json').onclick = () => copy(byId('json').value);
  byId('json').onfocus=()=>byId('json').select();
  byId('json').oninput=()=>message();
  byId('preview-json').onclick=async()=>{
    try {
      draft=parseSettings(byId('json').value,settings);
      if(await save({readingDraft:draft})){
        chrome.storage.session.remove('returnToEditor');
        show(draft);
        panel('trial');
        byId('accept').focus();
      }
    } catch(e){message(e.message,true);}
  };
  byId('reject').onclick=()=>finish(false);
  byId('accept').onclick=()=>finish(true);
}).catch(()=>message('Не удалось открыть настройки.',true));
