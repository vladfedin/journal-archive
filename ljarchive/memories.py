"""The account's memories (LJ «Избранное»): the list, each entry's full text and its discussion.

Memories mostly point to other journals. They are kept apart from the archived journal, keyed by journal and
display ID. A saved copy stays when LJ stops listing or returning an entry, and its page says so.
"""
import json
import re
from html.parser import HTMLParser
from urllib.parse import unquote

from .client import (APIError, APIRateLimited, AuthenticationRequired, Cancelled, ExportError, HTTPError, HTTPRateLimited, IncompleteData,
                     RequestLimitReached, username)
from .sources import journal_base
from .comment_state import DELETED, merge_comment
from .gaps import ATTEMPTS, RETRIES, closed, fail, reopen
from .storage import dumps

PAGE_SIZE = 20  # memories.get_feed_items answers with at most 20 items.
UNCATEGORIZED = '*'
# LJ protocol faults that answer for one entry. A missing journal or a rejected ID is a counted attempt; a refusal
# concerns the account's rights, is not a gap and is asked again in the next task. Any other fault sets the entry
# aside for the rest of the run and counts once per run; a gap closed that way is final only for this task, and
# the next task gives it one more look. After several such faults in a row the owner's latest entry is read: if LJ
# gives no answer to that either, LJ is down, the step stops and nothing of that run is counted. A lost connection
# stops the step too.
GONE = {100, 203, 206, 209, 307}
DENIED = {300, 301, 305, 308, 309}


def answered(exc):
    return isinstance(exc, IncompleteData) or (isinstance(exc, APIError) and exc.code in GONE | DENIED)


def denied(exc):
    return ((isinstance(exc, APIError) and exc.code in DENIED)
            or (isinstance(exc, AuthenticationRequired) and exc.status == 403))


class _Keywords(HTMLParser):
    """Options of the keyword filter on /memories/; the same list may appear twice for mobile and desktop."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inside, self.option, self.keywords = False, None, {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'select' and 'userfilter' in (attrs.get('ng-model') or '').lower():
            self.inside = True
        elif tag == 'option' and self.inside:
            value = unquote(attrs.get('value') or '')
            self.option = [value, ''] if value else None

    def handle_data(self, data):
        if self.option is not None:
            self.option[1] += data

    def handle_endtag(self, tag):
        if tag == 'option' and self.option is not None:
            value, label = self.option
            self.keywords.setdefault(value, ' '.join(label.split()) or value)
            self.option = None
        elif tag == 'select':
            self.inside = False


def memories_page(raw):
    text = raw.decode('utf-8', errors='replace')
    remote = None
    match = re.search(r'\bSite\.remote\s*=\s*(\{)', text)
    if match:
        try:
            data = json.JSONDecoder().raw_decode(text[match.start(1):])[0]
            remote = data.get('username') if isinstance(data, dict) else None
        except ValueError:
            pass
    token = re.search(r'"auth_token"\s*:\s*("(?:[^"\\]|\\.)*")', text)
    parser = _Keywords()
    parser.feed(text)
    parser.close()
    return {'remote': remote, 'token': json.loads(token[1]) if token else None,
            'keywords': [[value, 'Без ключевого слова' if value == UNCATEGORIZED else label]
                         for value, label in parser.keywords.items()]}


def memory_id(journal, ditemid):
    return f'{journal}:{int(ditemid)}'


def page_name(record):
    return f"memories/{record['journal']}-{record['ditemid']}.html"


class Memories:
    """One pass: list, keywords, texts, discussions. Each step checkpoints and resumes within the same task."""

    def __init__(self, exporter):
        self.exporter, self.store, self.client = exporter, exporter.store, exporter.client
        self.cycle = self.store.get('started_at')
        # Per run: entries set aside, the kind of gap each is waiting in, and the current run of unanswered faults.
        self.skipped, self.faulted, self.streak = set(), {}, []

    # Records

    def record(self, mid):
        row = self.store.db.execute('SELECT payload FROM memories WHERE id=?', (mid,)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, record):
        self.store.db.execute('INSERT OR REPLACE INTO memories VALUES (?,?)', (record['id'], dumps(record)))

    def checkpoint(self, state):
        with self.store.db:
            self.store.set('memories_job', state)

    def update(self, message):
        self.exporter.update('personal', 'Избранное · ' + message)

    # Steps

    def run(self):
        state = self.store.get('memories_job') or {}
        if state.get('cycle') != self.cycle:
            state = {'cycle': self.cycle, 'phase': 'list', 'skip': 0, 'listed': [], 'keyword': 0, 'keyword_skip': 0, 'labels': {}}
        state.pop('error', None)
        if state['phase'] == 'done':
            # Resuming the same task: entries set aside or still open get their next attempt; nothing else is asked.
            state['phase'] = 'texts'
        self.checkpoint(state)
        try:
            if state['phase'] in ('list', 'keywords'):
                self.update('список')
                page = self.client.memories_page()
                state.setdefault('keywords', page['keywords'])
                if state['phase'] == 'list':
                    self.list_all(page, state)
                self.list_keywords(page, state)
                self.finish_list(state)
            self.texts(state)
            self.discussions(state)
        except (Cancelled, RequestLimitReached, HTTPRateLimited, APIRateLimited):
            raise  # These stop the whole task, as everywhere else.
        except ExportError as exc:
            # The memories stay as saved; resuming this task continues from the checkpoint.
            state['error'] = str(exc)
            self.checkpoint(state)
        self.settle()

    def answered_read(self):
        self.streak = []

    def settle(self):
        """Count each entry set aside in this run once; such a gap closes for this task only."""
        with self.store.db:
            for mid, kind in self.faulted.items():
                record = self.record(mid)
                gap = record.setdefault('text_gap' if kind == 'text' else 'discussion', {})
                fail(gap)
                gap['fault_cycle'] = self.cycle
                self.save(record)
        self.faulted = {}

    def due(self, gap):
        """Open, or closed by faults in an earlier task: then it gets one more look in this one."""
        if closed(gap) and gap.get('fault_cycle') not in (None, self.cycle):
            gap.update(closed=False, attempts=ATTEMPTS - 1, fault_cycle=self.cycle)
            gap.pop('closed_at', None)
        return not closed(gap)

    def items(self, page, state, skip_key, keyword=None):
        """Read a feed from the saved offset; yield each page's items, then checkpoint the next offset."""
        while True:
            self.client.check()
            items = self.client.memories_feed(page, state[skip_key], keyword)
            if not items:
                return
            # The same page again, or a keyword list longer than the whole list, means LJ ignores the offset.
            ids = sorted(f"{i.get('journal_username')}:{i.get('itemid')}" for i in items)
            longest = len(state['listed']) + state.get('invalid', 0) + PAGE_SIZE
            if ids == state.get(skip_key + '_page') or (keyword is not None and state[skip_key] > longest):
                raise IncompleteData('ЖЖ повторяет страницу избранного. Сохранено до этого места.')
            yield items
            state[skip_key] += len(items)
            state[skip_key + '_page'] = ids
            self.checkpoint(state)
            if len(items) < PAGE_SIZE:
                return

    def list_all(self, page, state):
        listed = state['listed']
        for items in self.items(page, state, 'skip'):
            fresh = invalid = 0
            with self.store.db:
                for item in items:
                    record = self.listed(item)
                    if record is None:
                        invalid += 1
                    elif record['id'] not in listed:
                        listed.append(record['id'])
                        fresh += 1
            # An item without a journal or ID cannot be saved or asked for again; the report counts it.
            state['invalid'] = state.get('invalid', 0) + invalid
            self.update(f'список · {len(listed)}')
        state.update(phase='keywords', keyword=0, keyword_skip=0)
        self.checkpoint(state)

    def listed(self, item):
        try:
            journal = username(item.get('journal_username') or '')
            ditemid = item['itemid']
            if type(ditemid) is not int or ditemid <= 0:
                raise ValueError()
        except (ExportError, KeyError, ValueError):
            return None
        mid = memory_id(journal, ditemid)
        record = self.record(mid) or {'id': mid, 'journal': journal, 'ditemid': ditemid}
        old = record.get('listing') or {}
        # A later, thinner listing never erases what an earlier one gave.
        record['listing'] = {key: item.get(key) if item.get(key) not in (None, '', []) else old.get(key)
                             for key in ('subject', 'body', 'time', 'tags', 'reply_count', 'security', 'poster_username', 'sorttime')}
        record['listed_cycle'] = self.cycle
        record.pop('removed_cycle', None)
        self.save(record)
        return record

    def list_keywords(self, page, state):
        keywords = state.get('keywords') or []
        while state['keyword'] < len(keywords):
            value, label = keywords[state['keyword']]
            self.update(f'ключевое слово «{label}»')
            for items in self.items(page, state, 'keyword_skip', value):
                for item in items:
                    record_key = None
                    try:
                        record_key = memory_id(username(item.get('journal_username') or ''), item['itemid'])
                    except (ExportError, KeyError, TypeError, ValueError):
                        continue
                    names = state['labels'].setdefault(record_key, [])
                    if label not in names:
                        names.append(label)
            state.update(keyword=state['keyword'] + 1, keyword_skip=0, keyword_skip_page=None)
            self.checkpoint(state)

    def finish_list(self, state):
        listed = set(state['listed'])
        with self.store.db:
            for row in self.store.db.execute('SELECT payload FROM memories').fetchall():
                record = json.loads(row[0])
                if record['id'] in listed:
                    record['keywords'] = state['labels'].get(record['id'], [])
                elif not record.get('removed_cycle') and not state.get('invalid'):
                    # No longer in the list: keep the copy and say so. With unrecognised items the removal is unconfirmed.
                    record['removed_cycle'] = self.cycle
                self.save(record)
            state['phase'] = 'texts'
            self.store.set('memories_job', state)
            self.store.set('memories_listed_at', self.cycle)

    def pending(self, state, test):
        for mid in state['listed']:
            record = self.record(mid)
            if record and test(record):
                yield record

    def passes(self, state, test):
        """Like the journal's own gaps: a few immediate passes; each answered failure counts toward closing."""
        for attempt in range(ATTEMPTS):
            pending = list(self.pending(state, test))
            if not pending:
                return
            if attempt:
                self.exporter.update('retrying', f'Повторяем недополученное: избранное · повтор {attempt} из {RETRIES}')
            for record in pending:
                if record['id'] in self.skipped:
                    continue
                self.client.check()
                yield record

    def attempt(self, record, gap, exc, kind):
        """Count an answer at once. Set an entry with any other fault aside for this run; settle() may count it."""
        if answered(exc):
            self.answered_read()
            gap.pop('fault_cycle', None)  # LJ's own answer: a closed gap stays closed.
            return fail(gap)
        self.skipped.add(record['id'])
        self.faulted[record['id']] = kind
        self.streak.append(record['id'])
        if len(self.streak) >= ATTEMPTS:
            if not self.probe():
                # LJ is down, not these entries. Nothing of this run counts.
                self.faulted = {}
                raise ExportError('ЖЖ не отвечает на запросы записей. Загрузка избранного продолжится при следующем запуске.')
            self.streak = []
        return gap

    def probe(self):
        """Read the owner's latest entry: any answer from LJ shows the faults belong to those entries.

        foreign=True keeps this check out of the archived journal's recorded capabilities."""
        try:
            if getattr(self.client, 'web', None):
                self.client.web.read('/')
                return True
            self.client.call('getevents', foreign=True, usejournal=self.client.user, selecttype='lastn', howmany=1,
                             lineendings='unix', noprops=1, truncate=1)
        except (Cancelled, RequestLimitReached, HTTPRateLimited, APIRateLimited):
            raise
        except (APIError, IncompleteData) as exc:
            return answered(exc)
        except ExportError:
            return False  # No answer at all, including a lost connection.
        return True

    def texts(self, state):
        if state['phase'] != 'texts':
            return
        for record in self.passes(state, lambda r: r.get('text') != 'saved' and self.due(r.setdefault('text_gap', {}))
                                  and r.get('denied_cycle') != self.cycle):
            self.update(f"текст записи {record['journal']} #{record['ditemid']}")
            self.fetch_text(record)
        state['phase'] = 'discussions'
        self.checkpoint(state)

    def fetch_text(self, record):
        jitemid = record['ditemid'] // 256
        gap = record.get('text_gap') or {}
        try:
            if getattr(self.client, 'web', None):
                post, _ = self.client.web.post(record['ditemid'], False, record['journal'])
                result = {'events': [post]}
            else:
                result = self.client.call('getevents', foreign=True, usejournal=record['journal'], selecttype='one',
                                      itemid=jitemid, lineendings='unix', noprops=0, truncate=0)
            self.answered_read()
            events = result.get('events')
            if not isinstance(events, list) or len(events) > 1:
                raise IncompleteData('ЖЖ вернул некорректный ответ на запрос записи.')
            if not events:
                record['text'] = 'not_returned'
                record['text_reason'] = 'ЖЖ не вернул запись: она удалена или закрыта для вашего аккаунта.'
                gap.pop('fault_cycle', None)
                record['text_gap'] = fail(gap)
            else:
                event = events[0]
                anum = event.get('anum')
                if event.get('itemid') != jitemid or (type(anum) is int and jitemid * 256 + anum != record['ditemid']):
                    raise IncompleteData('ЖЖ вернул другую запись вместо записи из избранного.')
                record.update(entry=event, text='saved', text_reason=None, text_gap=reopen(gap))
                record.pop('denied_cycle', None)
        except (IncompleteData, APIError, HTTPError, AuthenticationRequired) as exc:
            if isinstance(exc, AuthenticationRequired) and not denied(exc):
                raise
            if denied(exc):
                self.answered_read()
                record.update(text='denied', denied_cycle=self.cycle,
                              text_reason='ЖЖ не разрешил вашему аккаунту читать эту запись.')
            else:
                record.update(text='error', text_reason=str(exc), text_gap=self.attempt(record, gap, exc, 'text'))
        with self.store.db:
            self.save(record)

    def discussions(self, state):
        if state['phase'] != 'discussions':
            return
        test = lambda r: (r.get('text') == 'saved' and not (r.get('discussion') or {}).get('done')
                          and self.due(r.setdefault('discussion', {})) and r['discussion'].get('denied_cycle') != self.cycle)
        for record in self.passes(state, test):
            self.fetch_discussion(record)
        state['phase'] = 'done'
        self.checkpoint(state)

    def comments(self, mid):
        return [json.loads(row[0]) for row in self.store.db.execute(
            'SELECT payload FROM memory_comments WHERE memory=? ORDER BY id', (mid,))]

    def save_comments(self, record, items, users):
        with self.store.db:
            for item in items:
                if item.get('is_show') in (False, 0, '0') and item.get('state') not in DELETED:
                    item = {**item, 'source_status': 'hidden_from_reader'}
                    item.pop('body', None)
                if users.get(item.get('posterid')):
                    item['user'] = users[item['posterid']]
                row = self.store.db.execute('SELECT payload FROM memory_comments WHERE memory=? AND id=?',
                                            (record['id'], item['id'])).fetchone()
                item = merge_comment(json.loads(row[0]) if row else None, item)
                self.store.db.execute('INSERT OR REPLACE INTO memory_comments VALUES (?,?,?)',
                                      (record['id'], item['id'], dumps(item)))

    def fetch_discussion(self, record):
        from .exporter import normalize_thread as normalize
        def normalize_thread(nodes, jitemid):
            try:
                return normalize(nodes, jitemid)
            except ExportError as exc:
                raise IncompleteData(str(exc)) from None
        def read(page, thread=None):
            if getattr(self.client, 'web', None):
                did = record['ditemid']
                query = f'thread={thread}' if thread else ('view=comments' if page == 1 else f'page={page}')
                doc = self.client.web.read(f'/{did}.html?{query}', record['journal'])
                return doc.discussion(did, page, thread)
            return self.client.call('getcomments', page=page, **({'dtalkid': thread} if thread else {}), **request)

        status = record.setdefault('discussion', {})
        jitemid = record['ditemid'] // 256
        request = dict(foreign=True, journal=record['journal'], itemid=jitemid, page_size=500,
                       expand_strategy='expand_all', format='thread', extra=1)
        try:
            page = max(1, int(status.get('next_page', 1)))
            while True:
                self.update(f"комментарии к записи {record['journal']} #{record['ditemid']} · страница {page}")
                response = read(page)
                self.answered_read()
                nodes = response.get('comments')
                if not isinstance(nodes, list):
                    raise IncompleteData('ЖЖ не вернул список комментариев.')
                items, users = normalize_thread(nodes, jitemid)
                self.save_comments(record, items, users)
                status['seen_ids'] = sorted(set(status.get('seen_ids', [])) | {c['id'] for c in items})
                try:
                    pages = int(response.get('pages', 0) or 0)
                except (TypeError, ValueError):
                    raise IncompleteData('ЖЖ не сообщил число страниц комментариев.') from None
                if page >= pages:
                    break
                page += 1
                status['next_page'] = page
                with self.store.db:
                    self.save(record)
            seen = set(status['seen_ids'])
            for item in self.comments(record['id']):
                if (item['id'] in seen and item.get('state') not in DELETED and item.get('dtalkid')
                        and item.get('source_status') != 'hidden_from_reader'
                        and ('body' not in item or item.get('source_status') == 'body_not_returned')):
                    expanded = read(1, item['dtalkid'])
                    if not isinstance(expanded.get('comments'), list):
                        raise IncompleteData('ЖЖ не вернул развёрнутую ветку комментариев.')
                    more, users = normalize_thread(expanded['comments'], jitemid)
                    self.save_comments(record, more, users)
            saved = [c for c in self.comments(record['id']) if c['id'] in seen]
            missing = sum(c.get('state') not in DELETED and c.get('source_status') != 'hidden_from_reader'
                          and ('body' not in c or c.get('source_status') == 'body_not_returned') for c in saved)
            expected = int((record.get('entry') or {}).get('reply_count') or (record.get('listing') or {}).get('reply_count') or 0)
            if missing or len(seen) < expected:
                raise IncompleteData(f'ЖЖ отдал не все комментарии: получено {len(seen)} из {expected}.'
                                     if len(seen) < expected else f'ЖЖ не отдал тексты комментариев: {missing}.')
            record['discussion'] = {'done': True, 'seen_ids': sorted(seen)}
        except (IncompleteData, APIError, HTTPError, AuthenticationRequired) as exc:
            if isinstance(exc, AuthenticationRequired) and not denied(exc):
                raise
            # A partial answer keeps what was saved; the next pass starts the discussion again.
            if denied(exc):
                self.answered_read()
                status.update(denied_cycle=self.cycle)
                message = 'ЖЖ не разрешил вашему аккаунту читать комментарии к этой записи.'
            else:
                self.attempt(record, status, exc, 'discussion')
                message = str(exc)
            status.update(done=False, error=message, next_page=1, seen_ids=[])
        with self.store.db:
            self.save(record)


def memory_records(store):
    names = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'memories' not in names:
        return [], {}
    records = [json.loads(r[0]) for r in store.db.execute('SELECT payload FROM memories')]
    comments = {}
    for row in store.db.execute('SELECT memory,payload FROM memory_comments'):
        comments.setdefault(row[0], []).append(json.loads(row[1]))
    return records, comments


def memories_summary(store):
    records, comments = memory_records(store)
    job = store.get('memories_job') or {}
    cycle = job.get('cycle')
    current = [r for r in records if not r.get('removed_cycle')]
    talk = lambda r: r.get('discussion') or {}
    final = lambda gap: closed(gap) and (gap or {}).get('fault_cycle') in (None, cycle)
    # Only entries listed in this task can be asked again; an unconfirmed removal is not a gap.
    listed = [r for r in current if r.get('listed_cycle') == cycle]
    # Closed gaps and this task's refusals are final for this task: reported, not waited for.
    open_text = [r for r in listed if r.get('text') != 'saved' and not final(r.get('text_gap')) and r.get('denied_cycle') != cycle]
    open_talk = [r for r in listed if r.get('text') == 'saved' and not talk(r).get('done') and not final(talk(r))
                 and talk(r).get('denied_cycle') != cycle]
    complete_list = job.get('phase') in ('texts', 'discussions', 'done')
    summary = {'requested': bool(store.get('memories_requested')), 'total': len(listed) if complete_list else len(current),
               'removed': len(records) - len(current),
               'texts_saved': sum(r.get('text') == 'saved' for r in current),
               'texts_missing': sum(r.get('text') != 'saved' for r in current),
               'discussions_partial': sum(r.get('text') == 'saved' and not talk(r).get('done') for r in current),
               'comments_saved': sum(len(v) for v in comments.values()),
               'list_complete': job.get('phase') in ('texts', 'discussions', 'done'),
               'invalid': job.get('invalid', 0), 'open': len(open_text) + len(open_talk), 'error': job.get('error')}
    summary['incomplete'] = summary['requested'] and (cycle != store.get('started_at') or job.get('phase') != 'done'
                                                      or bool(summary['open'] or summary['error']))
    return summary


def render_memories(store, report):
    """memories.html and one page per saved memory. Without saved memories nothing is written."""
    from .comment_state import comment_view
    from .media import Media
    from .render import ENV, excerpt, plain, safe_content, threaded, text_value
    from .storage import atomic_write
    import threading
    records, comments = memory_records(store)
    summary = memories_summary(store)
    report['memories'] = summary
    issue = 'Избранное сохранено не полностью. Можно докачать пропуски.'
    report['issues'] = [text for text in report.get('issues', []) if text != issue]
    if summary['incomplete']:
        if report.get('status') == 'complete':
            report['status'] = 'partial'
        report['issues'].append(issue)
    if not records:
        return
    keyword_names = {}
    for record in records:
        listing = record.get('listing') or {}
        entry = record.get('entry') or {}
        record['title'] = plain(entry.get('subject') or listing.get('subject')) or 'Без заголовка'
        record['date'] = text_value(entry.get('eventtime') or listing.get('time'))
        record['author'] = entry.get('poster') or listing.get('poster_username') or record['journal']
        record['original'] = f"{journal_base(record['journal'])}/{record['ditemid']}.html"
        record['page'] = page_name(record)
        record['excerpt'] = excerpt(plain(entry.get('event') if entry else listing.get('body')))
        record['comment_count'] = len(comments.get(record['id'], []))
        discussion = record.get('discussion') or {}
        record['marks'], record['notes'] = [], []
        if record.get('removed_cycle'):
            record['marks'].append('Убрано из избранного')
            record['notes'].append('Запись больше не в избранном. Показана сохранённая копия.')
        if not entry:
            record['marks'].append('Только начало текста' if listing.get('body') else 'Текст не получен')
            if record.get('text_reason'):
                record['notes'].append(record['text_reason'] + (' Показано начало текста из списка избранного.' if listing.get('body') else ''))
        elif record.get('text') != 'saved':
            record['marks'].append('Ранее сохранённая версия')
            record['notes'].append((record.get('text_reason') or 'ЖЖ больше не отдаёт эту запись.') + ' Показана сохранённая версия.')
        elif not discussion.get('done'):
            record['marks'].append('Комментарии не все')
        for name in record.get('keywords') or []:
            keyword_names.setdefault(name, []).append(record)
    order = lambda r: (r.get('removed_cycle') is None, int((r.get('listing') or {}).get('sorttime') or 0), r['ditemid'])
    records.sort(key=order, reverse=True)
    groups = sorted(keyword_names.items(), key=lambda item: (item[0] == 'Без ключевого слова', item[0].lower()))
    for _, group in groups:
        group.sort(key=order, reverse=True)
    keyword_pages = {name: index for index, (name, _) in enumerate(groups, 1)}
    folder = store.folder
    media = Media(folder, False, threading.Event())
    media.mapping = store.get('media', {})
    try:
        (folder / 'memories').mkdir(exist_ok=True)
        for record in records:
            entry = record.get('entry') or {}
            listing = record.get('listing') or {}
            original = record['original']
            content = safe_content(entry.get('event') if entry else listing.get('body') or '', original, {}, media, set(),
                                   expand_cuts=True)
            thread = threaded(comments.get(record['id'], []))
            discussion = record.get('discussion') or {}
            settled = closed(discussion)
            authors = {int(item['id']): item.get('user') for item in thread}
            for item in thread:
                item['user'] = item.get('user') or (f"Пользователь #{item['posterid']}" if item.get('posterid') else 'Аноним')
                item.update(comment_view(item, settled=settled))
                item['parent_user'] = authors.get(int(item.get('parentid') or 0))
                item['html'] = safe_content(item['display_body'], original, {}, media, set(), thread_id=item.get('dtalkid'))
                item['subject_text'] = plain(item.get('subject'))
            note = None
            if entry and not discussion.get('done'):
                note = (discussion.get('error') or 'Комментарии ещё не получены.') + (
                    '' if settled or discussion.get('denied_cycle') else ' Повторный запуск продолжит загрузку.')
            atomic_write(folder / record['page'], ENV.get_template('memory.html').render(
                user=report['username'], report=report, record=record, content=content, comments=thread,
                discussion=discussion, discussion_note=note, keyword_pages=keyword_pages))
        pages = [('memories.html', None, records)] + [(f'memories-{index}.html', name, group)
                                                      for index, (name, group) in enumerate(groups, 1)]
        for path, keyword, shown in pages:
            atomic_write(folder / path, ENV.get_template('memories.html').render(
                user=report['username'], report=report, shown=shown, keyword=keyword, groups=groups, summary=summary))
        # A keyword that left the list leaves no stale page behind.
        for stale in set(folder.glob('memories-*.html')) - {folder / path for path, _, _ in pages}:
            stale.unlink()
    finally:
        media.close()
