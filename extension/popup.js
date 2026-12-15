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
    if (input.type === 'checkbox') input.checked = value;
    else input.value = value;
  }
  refresh();
}

let settings, draft;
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
  if(!await save(keep?{...draft,readingDraft:null}:{readingDraft:null}))return;
  if(keep)settings=draft;
  draft=null;
  show(settings);
  panel('controls');
}
chrome.storage.local.get({...readingDefaults, readingDraft:null}).then(saved=>{
  settings=readSettings(saved);
  show(settings);
  if(saved.readingDraft){
    draft=readSettings(saved.readingDraft);
    panel('trial');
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
    if(await save(readingDefaults)){
      settings={...readingDefaults};
      show(settings);
    }
  };
  byId('agent').onclick=edit;
  byId('back').onclick=()=>panel('controls');
  byId('copy-guide').onclick=()=>copy(agentGuide(settings));
  byId('copy-json').onclick=()=>copy(JSON.stringify(settings,null,2));
  byId('json').onfocus=()=>byId('json').select();
  byId('json').oninput=()=>message();
  byId('preview-json').onclick=async()=>{
    try {
      draft=parseSettings(byId('json').value,settings);
      if(await save({readingDraft:draft})){
        show(draft);
        panel('trial');
        byId('accept').focus();
      }
    } catch(e){message(e.message,true);}
  };
  byId('reject').onclick=()=>finish(false);
  byId('accept').onclick=()=>finish(true);
}).catch(()=>message('Не удалось открыть настройки.',true));
