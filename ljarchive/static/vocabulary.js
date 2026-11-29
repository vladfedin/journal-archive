(() => {
  'use strict';
  const root = document.getElementById('vocabulary');
  const year = document.getElementById('words-year'), role = document.getElementById('words-role');
  const status = document.getElementById('words-status'), results = document.getElementById('words-results');
  const retry = document.getElementById('words-retry');
  const parts = root.dataset.parts.split(' ');
  const stop = new Set(('а без более бы был была были было быть будет будут буду будем будете будешь бывать меня нас ему нам ним вами нами этим этом этих эту моя мои твой ваши в вам вас ведь весь во вот все всего всех вы где да даже для до его ее если есть еще же за здесь и из или им их к как какой ко когда кто ли либо мне может мы на над надо наш не него нее ней нельзя нет ни них но ну об обо он она они оно от очень по под после потом потому при про раз с сам свое себя со так такой там те тем то того тоже только том тот тут ты у уже чем через что чтоб чтобы эта эти это этот я the and for from are was with that this you not of to is in').split(' '));
  let revision = 0, running = false;
  const number = n => n.toLocaleString('ru');
  const node = (tag, text) => {
    const value = document.createElement(tag);
    if (text !== undefined) value.textContent = text;
    return value;
  };
  function bucket() { return {documents:0, words:new Map(), pairs:new Map()}; }
  function add(map, term, doc) {
    let item = map.get(term);
    if (!item) { item = {term, count:0, documents:0, examples:[], last:null}; map.set(term, item); }
    item.count++;
    if (item.last !== doc.href) {
      item.last = doc.href; item.documents++;
      if (item.examples.length < 3) item.examples.push({url:doc.href, label:doc.context || doc.title || doc.author || 'Текст', kind:doc.kind});
    }
  }
  function collect(group, doc) {
    group.documents++;
    const text = doc.text.slice(0, doc.prose.length).toLowerCase().replaceAll('ё', 'е');
    let previous = '', end = 0;
    for (const match of text.matchAll(/[\p{L}\p{N}]+/gu)) {
      const word = match[0], valid = word.length > 1 && /^\p{L}+$/u.test(word) && !stop.has(word);
      if (valid) {
        add(group.words, word, doc);
        if (previous && /^[^\S\r\n]+$/u.test(text.slice(end, match.index))) add(group.pairs, previous + ' ' + word, doc);
      }
      previous = valid ? word : ''; end = match.index + word.length;
    }
  }
  async function readPart(part) {
    const script = document.createElement('script');
    let docs;
    window.searchPart = chunk => { docs = chunk.docs; };
    script.src = 'assets/fulltext-' + part + '.js';
    try {
      await new Promise((ok, fail) => {script.onload = ok; script.onerror = fail; document.head.append(script);});
      if (!Array.isArray(docs)) throw new Error(part);
      return docs;
    } finally { script.remove(); delete window.searchPart; }
  }
  function section(title, list) {
    const section = node('section'); section.append(node('h2', title));
    const top = list.sort((a,b) => b.count - a.count || a.term.localeCompare(b.term, 'ru')).slice(0, 20);
    if (!top.length) section.append(node('p', 'Нет совпадений'));
    for (const item of top) {
      const detail = node('details'), label = node('summary', item.term + ' · ' + number(item.count));
      detail.append(label);
      const examples = node('ul');
      for (const ref of item.examples) {
        const li = node('li'), a = node('a', (ref.kind === 'comment' ? 'Комментарий · ' : '') + ref.label);
        a.href = ref.url; li.append(a); examples.append(li);
      }
      detail.append(examples); section.append(detail);
    }
    results.append(section);
  }
  function show(current, prior, selected) {
    status.textContent = current.documents ? 'Текстов за выбранный период: ' + number(current.documents) : 'За этот период нет сохранённых текстов';
    if (!current.documents) return;
    section('Частые слова', [...current.words.values()]);
    section('Повторяющиеся сочетания', [...current.pairs.values()].filter(t => t.documents >= 2));
    if (selected === 'unknown') return;
    const before = String(Number(selected) - 1);
    if (!prior.documents) {
      results.append(node('p', 'Нет текстов за ' + before + ' год для сравнения.')); return;
    }
    function differences(a, b) {
      return [...a.words.values(), ...a.pairs.values()].filter(t => t.documents >= 2 && !b.words.has(t.term) && !b.pairs.has(t.term));
    }
    section('Появились в ' + selected, differences(current, prior));
    section('Были в ' + before + ', отсутствуют в ' + selected, differences(prior, current));
  }
  async function refresh() {
    revision++;
    results.replaceChildren(); retry.hidden = true;
    if (running) return;
    running = true;
    try {
      let observed;
      do {
        observed = revision;
        const selected = year.value, who = role.value, current = bucket(), prior = bucket();
        for (const [i, part] of parts.entries()) {
          status.textContent = 'Читаем тексты · ' + (i + 1) + ' / ' + parts.length;
          const docs = await readPart(part);
          if (observed !== revision) break;
          for (let index = 0; index < docs.length; index++) {
            const doc = docs[index], prose = doc.prose;
            if (prose && (who === 'all' || who === prose.role)) {
              if (prose.year === selected) collect(current, doc);
              else if (selected !== 'unknown' && Number(prose.year) === Number(selected) - 1) collect(prior, doc);
            }
            if (index % 150 === 149) {
              await new Promise(resolve => setTimeout(resolve, 0));
              if (observed !== revision) break;
            }
          }
          if (observed !== revision) break;
        }
        if (observed === revision) show(current, prior, selected);
      } while (observed !== revision);
    } catch {
      status.textContent = 'Не удалось прочитать локальный поисковый индекс.'; retry.hidden = false;
    } finally { running = false; }
  }
  year.onchange = role.onchange = retry.onclick = refresh;
  refresh();
})();
