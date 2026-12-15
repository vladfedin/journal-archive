const readingDefaults = Object.freeze({
  enabled: true, font: 'serif', paper: 'white', size: 19, leading: 1.55, width: 760,
  sidebar: 'hidden', rail: true, streams: true, ads: true, comments: true
});

function readSettings(saved) {
  const values = {...readingDefaults};
  for (const [key, value] of Object.entries(readingDefaults)) {
    if (typeof saved[key] === typeof value) values[key] = saved[key];
  }
  return values;
}
