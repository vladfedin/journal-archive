"""Documents shared by library search and the portable archive."""
import re
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from .legacy_text import subject_value, readable
from .comment_state import comment_view
from .entries import author, is_repost
from .personal import preference_rows, profile_fields
from .storage import atomic_write, dumps
from .social import social_lists

JOURNAL_PARTS = tuple(f'journal-{i}' for i in range(8))
PARTS = (*JOURNAL_PARTS, 'personal', 'materials')
WORDS = re.compile(r'[^\W_]+')


def fold(text):
    return text.lower().replace('ё', 'е')
ACCESS = {'private': 'Личная', 'usemask': 'Для друзей / группы', 'restricted': 'Ограниченный доступ'}


class VisibleText(HTMLParser):
    blocks = {'p', 'div', 'br', 'li', 'td', 'tr', 'blockquote', 'section', 'lj-cut', 'hr', 'ol', 'ul', 'th', 'table', 'pre', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'figure', 'figcaption'}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden = True
        elif tag in self.blocks:
            self.parts.append('\n')
        elif tag == 'lj' and not self.hidden:
            self.parts.append(' ' + (dict(attrs).get('user') or '') + ' ')

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.hidden = False
        elif tag in self.blocks:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def visible(value, *, keep_lines=False):
    value = readable(value)
    if not isinstance(value, str):
        return ''
    if '<' in value or '&' in value:
        parser = VisibleText()
        try:
            parser.feed(value)
            parser.close()
            value = ''.join(parser.parts)
        except (ValueError, AssertionError):
            pass
    if keep_lines:
        return '\n'.join(' '.join(line.split()) for line in value.splitlines() if line.strip())
    return ' '.join(value.split())


def reaction_names(item):
    authors = ((item.get('reactions') or {}).get('authors') or {}).get('users') or []
    names = [a['username'] for a in authors if isinstance(a, dict) and a.get('username')]
    return 'Отреагировали: ' + ', '.join(names) if names else ''


def doc(kind, href, title, text, *, who='', date='', access='', context='', tags=''):
    fields = dict(kind=kind, href=href, title=title, text=text, author=who, date=date,
                  access=access, context=context, tags=tags)
    # Legacy XML-RPC binary fields remain in archive.json; index only readable text.
    return {key: value if isinstance(value, str) else '' for key, value in fields.items()}


def vocabulary_fields(record, kind, body, user, source):
    from .statistics import date_of
    from .entries import author_id
    if not body or record.get('source_status') == 'hidden_from_reader':
        return None
    group = source.get('type') == 'community' or source.get('is_community')
    login = author(record) if kind == 'post' else record.get('user')
    uid = author_id(record) if kind == 'post' else record.get('posterid')
    if uid and source.get('id'):
        owner = str(uid) == str(source['id'])
    elif login:
        owner = login.lower().replace('-', '_') == user.lower().replace('-', '_')
    else:
        owner = kind == 'post' and not uid
    owner = owner and not group
    role = 'owner' if owner else 'others' if login or uid else 'unknown'
    day = date_of(record, 'eventtime' if kind == 'post' else 'date')
    # JS slices strings in UTF-16 units. Exclude appended reaction names and metadata.
    return {'year': str(day.year) if day else 'unknown', 'role': role,
            'length': len(body.encode('utf-16-le', errors='surrogatepass')) // 2}


def journal_docs(user, entries, comments, *, vocabulary_source=None):
    from .render import CURRENT
    parents = {}
    for entry in entries:
        eid = int(entry['itemid'])
        title = visible(subject_value(entry)) or 'Без заголовка'
        access = ACCESS.get(entry.get('security'), '')
        props = entry.get('props') or {}
        tags = props.get('taglist') or ''
        if isinstance(tags, list):
            tags = ', '.join(tag for tag in tags if isinstance(tag, str))
        parents[eid] = title, access, is_repost(entry)
        body = [visible(entry.get('event'), keep_lines=vocabulary_source is not None)]
        body.extend(visible(props[key]) for key, _ in CURRENT if props.get(key))
        body.append(reaction_names(entry))
        item = doc('post', f'entries/{eid}.html', title, ' · '.join(filter(None, body)),
                  who=author(entry, user), date=entry.get('eventtime', ''), access=access, tags=tags)
        if vocabulary_source is not None and not is_repost(entry):
            item['prose'] = vocabulary_fields(entry, 'post', body[0], user, vocabulary_source)
        yield item
    for c in comments:
        eid = int(c.get('jitemid') or 0)
        title, access, repost = parents.get(eid, (f'Запись №{eid}', '', False))
        if repost:
            continue
        label = comment_view(c)['state_label']
        body = visible(c.get('body'), keep_lines=vocabulary_source is not None)
        item = doc('comment', f'entries/{eid}.html#comment-{int(c["id"])}', visible(subject_value(c)),
                  ' · '.join(filter(None, (body, reaction_names(c)))), who=c.get('identity_display') or c.get('user') or 'Аноним', date=c.get('date') or '',
                  context=title, access=' · '.join(filter(None, (access, label))))
        if vocabulary_source is not None:
            item['prose'] = vocabulary_fields(c, 'comment', body, user, vocabulary_source)
        yield item


def personal_docs(user, data, *, ordered_messages=None):
    sections = data.get('sections', {})
    profile = sections.get('profile', {}).get('data') or {}
    fields = profile_fields(sections)
    if fields or profile:
        yield doc('profile', 'account.html', profile.get('fullname') or user,
                  ' '.join(f"{r['label']} {r['value']}" for r in fields), who=user)
    friends = sections.get('friends', {}).get('data') or {}
    for group in social_lists(sections):
        for person in group['users'] or []:
            yield doc('profile', 'account.html#' + group['id'], person.get('username') or '',
                      person.get('fullname') or '', context=group['label'])
    for key, rows in preference_rows(sections).items():
        for row in rows:
            yield doc('profile', 'account.html#'+key, row['label'], str(row['value']), who=user)
    for key, items in [('Группы друзей', friends.get('friendgroups', profile.get('friendgroups', []))),
                       ('Метки', (sections.get('tags', {}).get('data') or {}).get('tags', []))]:
        names = [str(i['name']) for i in items if isinstance(i, dict) and i.get('name')]
        if names:
            yield doc('profile', 'account.html', key, ', '.join(names), who=user)
    if ordered_messages is None:
        ordered_messages = sorted(data.get('messages', []), key=lambda m: (m.get('when', 0), m.get('qid', 0)), reverse=True)
    for n, m in enumerate(ordered_messages):
        page = n // 100 + 1
        path = 'messages.html' if page == 1 else f'messages-{page}.html'
        yield doc('message', f'{path}#message-{int(m["qid"])}', visible(m.get('subject')),
                  visible(m.get('body')), who=m.get('from') or (user if m.get('type') != 18 else ''),
                  context=' → '.join(filter(None,(m.get('from'),m.get('to')))),
                  date=datetime.fromtimestamp(m['when'], timezone.utc).isoformat(), access='Переписка', tags=m.get('to') or '')


def material_docs(rows, entries, comments, user):
    parents = {int(e['itemid']): (ACCESS.get(e.get('security'), ''), author(e, user)) for e in entries}
    states = {int(c['id']): comment_view(c)['state_label'] for c in comments if c.get('state') != 'A'}
    for row in rows:
        url = row['url']
        filename = unquote(urlsplit(url).path.split('/')[-1]) if row.get('source_href') else ''
        for ref in row['references'] or [{}]:
            access, owner = parents.get(ref.get('entry_id'), ('', ''))
            title = row.get('title') if row.get('title') != ref.get('title') else ''
            caption = ref.get('caption') or title or filename or 'Материал'
            who = (ref.get('author') or 'Аноним') if ref.get('comment_id') else (owner or user)
            yield doc('material', ref.get('href') or 'account.html', caption,
                      ' '.join(filter(None,(filename, url, row.get('path')))), who=who,
                      date=ref.get('date', ''), context=ref.get('title', ''), tags=', '.join(ref.get('tags', [])),
                      access=' · '.join(filter(None, (access, states.get(ref.get('comment_id'))))))


def write_part(folder, part, docs):
    from .data import json_file
    postings = defaultdict(list)
    path = folder / 'assets' / f'fulltext-{part}.js'
    with json_file(path, newline=False, keep_identical=True, mode=0o666) as stream:
        stream.write('window.searchPart({"docs":[')
        for i, document in enumerate(docs):
            if i:
                stream.write(',')
            stream.write(dumps(document).replace('<', '\\u003c'))
            text = ' '.join(document[k] or '' for k in ('title', 'text', 'author', 'tags'))
            for word in sorted(set(WORDS.findall(fold(text)))):
                postings[word].append(i)
        stream.write('],"postings":{')
        for i, (word, indices) in enumerate(postings.items()):
            if i:
                stream.write(',')
            stream.write(dumps(word).replace('<', '\\u003c') + ':' + dumps(indices))
        stream.write('}});')


def write_journal(store, entries, changed):
    from .sources import stored_source
    journal_source = stored_source(store) or {}
    shard_count = len(JOURNAL_PARTS)
    dirty = set(range(shard_count)) if changed is None else {eid % shard_count for eid in changed}
    for i, part in enumerate(JOURNAL_PARTS):
        if i in dirty or not (store.folder/'assets'/f'fulltext-{part}.js').exists():
            posts = [e for e in entries if int(e['itemid']) % shard_count == i]
            replies = store.iter_comments(shard=(i, shard_count))
            write_part(store.folder, part, journal_docs(store.get('username') or store.folder.name, posts, replies, vocabulary_source=journal_source))


def write_page(folder, report):
    from .render import ENV, ROOT
    shutil.copyfile(ROOT / 'static/fulltext.js', folder / 'assets/fulltext.js')
    atomic_write(folder/'search.html', ENV.get_template('search.html').render(user=report['username'], report=report, parts=PARTS))
