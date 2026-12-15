(() => {
  function render(saved) {
    const root = document.documentElement;
    const prefs = readSettings(saved.readingDraft || saved);
    const flags = ['rail', 'streams', 'ads', 'comments'].filter(key => prefs[key]);
    if (prefs.enabled) {
      root.dataset.ljReading = [prefs.font, prefs.paper, 'side-' + prefs.sidebar, ...flags].join(' ');
      root.style.setProperty('--ljr-size', prefs.size + 'px');
      root.style.setProperty('--ljr-leading', prefs.leading);
      root.style.setProperty('--ljr-width', prefs.width + 'px');
      root.style.setProperty('--ljr-inset', prefs.inset + 'px');
      root.style.setProperty('--ljr-paragraphs', prefs.paragraphs + 'em');
    } else {
      delete root.dataset.ljReading;
      for (const key of ['size', 'leading', 'width', 'inset', 'paragraphs']) root.style.removeProperty('--ljr-' + key);
    }
  }

  function load() {
    chrome.storage.local.get({...readingDefaults, readingDraft: null}, render);
  }
  chrome.storage.local.onChanged.addListener(load);
  window.addEventListener('pageshow', event => { if (event.persisted) load(); });
  load();
})();
