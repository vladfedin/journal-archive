(() => {
  const root = document.documentElement;

  // Rules written by the reader or an agent. They are removed together with the reading style.
  function ownStyle(css) {
    let style = document.getElementById('ljr-own-style');
    if (!css) {
      style?.remove();
      return;
    }
    if (!style) {
      style = document.createElement('style');
      style.id = 'ljr-own-style';
    }
    if (style.textContent !== css) style.textContent = css;
    (document.head || root).append(style);
  }

  function render(saved) {
    const prefs = readSettings(saved.readingDraft || saved);
    const flags = ['rail', 'streams', 'ads', 'comments'].filter(key => prefs[key]);
    if (prefs.buttons === 'ink') flags.push('ink');
    if (prefs.enabled) {
      root.dataset.ljReading = [prefs.font, prefs.paper, 'side-' + prefs.sidebar, ...flags].join(' ');
      root.style.setProperty('--ljr-size', prefs.size + 'px');
      root.style.setProperty('--ljr-leading', prefs.leading);
      root.style.setProperty('--ljr-width', prefs.width + 'px');
      root.style.setProperty('--ljr-inset', prefs.inset + 'px');
      root.style.setProperty('--ljr-paragraphs', prefs.paragraphs + 'em');
      ownStyle(prefs.css);
    } else {
      delete root.dataset.ljReading;
      for (const key of ['size', 'leading', 'width', 'inset', 'paragraphs']) root.style.removeProperty('--ljr-' + key);
      ownStyle('');
    }
  }

  function load() {
    chrome.storage.local.get({...readingDefaults, readingDraft: null}, render);
  }

  // LiveJournal keeps "New post" in the left menu and in the narrow-screen menu. When the menu
  // is hidden, the header gets a copy that leads to the same address.
  function journalAddress(url) {
    try {
      const {protocol, hostname, href} = new URL(url);
      return protocol === 'https:' && (hostname === 'livejournal.com' || hostname.endsWith('.livejournal.com')) ? href : null;
    } catch {
      return null;
    }
  }

  function addNewPost() {
    if (document.querySelector('.ljr-new-post')) return true;
    const actions = document.querySelector('.rb-header__actions');
    const source = document.querySelector('.rb-sidebar__new-post, .rb-fullscreen-menu__new-post');
    if (!actions || !source) return false;
    // Icon titles inside LiveJournal's button are not part of its label.
    const words = [];
    const walker = document.createTreeWalker(source, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) if (!walker.currentNode.parentElement.closest('svg')) words.push(walker.currentNode.data);
    const label = words.join(' ').replace(/\s+/g, ' ').trim().slice(0, 40) || 'Новый пост';
    const address = source.hasAttribute('href') && journalAddress(source.href);
    let button;
    if (address) {
      button = document.createElement('a');
      button.href = address;
    } else {
      button = document.createElement('button');
      button.type = 'button';
      button.addEventListener('click', () => source.click());
    }
    button.className = 'ljr-new-post';
    button.title = label;
    button.setAttribute('aria-label', label);
    const svg = 'http://www.w3.org/2000/svg';
    const icon = document.createElementNS(svg, 'svg');
    icon.setAttribute('viewBox', '0 0 20 20');
    icon.setAttribute('aria-hidden', 'true');
    const pen = document.createElementNS(svg, 'path');
    pen.setAttribute('d', 'M4 16l.9-3.6 7.7-7.7a1.6 1.6 0 0 1 2.3 0l.4.4a1.6 1.6 0 0 1 0 2.3L7.6 15.1zM11.4 6l2.6 2.6');
    icon.append(pen);
    const text = document.createElement('span');
    text.textContent = label;
    button.append(icon, text);
    actions.prepend(button);
    return true;
  }

  function onPageReady() {
    load();
    if (addNewPost()) return;
    const observer = new MutationObserver(() => { if (addNewPost()) observer.disconnect(); });
    observer.observe(root, {childList: true, subtree: true});
    setTimeout(() => observer.disconnect(), 10000);
  }

  chrome.storage.local.onChanged.addListener(load);
  window.addEventListener('pageshow', event => { if (event.persisted) load(); });
  load();
  migrateSettings().catch(() => {});
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', onPageReady, {once: true});
  else onPageReady();
})();
