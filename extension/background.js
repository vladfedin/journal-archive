importScripts('settings.js');

// Apply settings.json after the reader reloads the extension or restarts the browser.
async function prepare() {
  await migrateSettings();
  await applyAgentFile();
}
chrome.runtime.onInstalled.addListener(prepare);
chrome.runtime.onStartup.addListener(prepare);
