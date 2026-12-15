const readingDefaults = Object.freeze({
  enabled: true, font: 'serif', paper: 'white', size: 19, leading: 1.55, width: 840,
  inset: 0, paragraphs: 0.6,
  sidebar: 'hidden', rail: true, streams: true, ads: true, comments: true
});
const choices = {
  font: ['serif','times','sans','original'],
  paper: ['white','warm','native'],
  sidebar: ['hidden','links','all']
};
const ranges = {
  size: [14,30,1], leading: [1.2,2,0.05], width: [540,1440,10],
  inset: [0,48,2], paragraphs: [0,2,0.1]
};

function valid(key, value) {
  if (!Object.hasOwn(readingDefaults, key)) return false;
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

function parseSettings(text, base) {
  let obj;
  try { obj=JSON.parse(text.trim().replace(/^```(?:json)?\s*([\s\S]*?)\s*```$/i,'$1')); }
  catch { throw Error('Проверьте синтаксис JSON. Вставьте только объект настроек.'); }
  if (!obj || Array.isArray(obj) || typeof obj !== 'object' || !Object.keys(obj).length)
    throw Error('Нужен непустой объект JSON.');
  for (const [key,value] of Object.entries(obj)) {
    if (!Object.hasOwn(readingDefaults,key)) throw Error('Неизвестный параметр «'+key.slice(0,40)+'».');
    if (valid(key,value)) continue;
    const range=ranges[key];
    const hint=range ? range[0]+'–'+range[1]+', шаг '+range[2] : choices[key]?.join(', ') || 'true или false';
    throw Error('Для «'+key+'» допустимы '+hint+'.');
  }
  return {...base,...obj};
}

function agentGuide(settings) {
  return [
    'Помоги настроить расширение «ЖЖ · Чтение» по моему описанию. Верни один корректный объект JSON без разметки, комментариев и пояснений. Сохрани остальные значения. Не добавляй ключи, CSS, JS или ссылки. Числа без единиц, дробная часть через точку. Если цель не указана, сначала уточни её.',
    'enabled включает оформление. Ширина колонки равна доступной ширине окна до width (пиксели). Затем колонка центрируется. inset задаёт минимальное свободное поле с каждой стороны в пикселях. Для одной колонки на всю ширину до лимита задай sidebar="hidden", rail=true, inset=0.',
    'font задаёт шрифт записей: serif — Georgia, times — Times New Roman, sans — Arial, original — шрифт сайта. paper задаёт фон: white — белый, warm — тёплый, native — фон сайта.',
    'size — размер текста в пикселях, leading — множитель высоты строки, paragraphs — отступ между абзацами в em. comments распространяет параметры текста на комментарии.',
    'sidebar управляет левым меню: hidden — скрыть, links — убрать потоки, all — оставить. rail=true скрывает правую колонку и фильтры. streams=true скрывает рекомендации. ads=true скрывает баннеры. На узком экране боковые колонки скрыты. Логические значения только true/false.',
    ...Object.entries(ranges).map(([key,[min,max,step]])=>key+' от '+min+' до '+max+', шаг '+step+'.'),
    'Текущие настройки', JSON.stringify(settings,null,2)
  ].join('\n');
}
