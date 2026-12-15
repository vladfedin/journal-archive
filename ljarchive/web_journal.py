"""Read the same journal, entry and discussion documents as the LJ website."""
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from .client import AccountChanged, AuthenticationRequired, HTTPError, IncompleteData, JournalNotFound, username
from .sources import journal_base


def flag(value):
    return value in (True, 1, '1')


def count(value):
    if not isinstance(value, (str, int)) or not re.fullmatch(r'[0-9]{1,10}', str(value)):
        raise IncompleteData('ЖЖ вернул некорректный счётчик.')
    return int(value)


def timestamp(value):
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    except (ValueError, TypeError, OSError, OverflowError):
        raise IncompleteData('ЖЖ не указал дату публикации.') from None


def site_data(soup):
    data = {}
    for script in soup.find_all('script', src=False):
        text = script.string or ''
        for m in re.finditer(r'^\s*Site\.(journal|remote|page|entry)\s*=\s*(?=\{)', text, re.M):
            try:
                obj, _ = json.JSONDecoder().raw_decode(text, m.end())
            except (ValueError, RecursionError):
                raise IncompleteData('Не удалось прочитать данные страницы ЖЖ.') from None
            if m[1] in data and data[m[1]] != obj:
                raise IncompleteData('ЖЖ вернул неоднозначные данные страницы.')
            data[m[1]] = obj
    return data


SCRIPT = re.compile(r'<script\b([^>]*)>(.*?)</script\s*>', re.S | re.I)
SITE_ASSIGNMENT = re.compile(r'^\s*Site\.(journal|remote|page|entry)\s*=\s*', re.M)


def page_account(raw):
    """The account a LiveJournal page was rendered for, read like site_data(): only assignments at the
    start of a line in inline scripts count, never authored titles or texts.
    None: not a LiveJournal page (JSON, feeds, XML). '': a page for a signed-out visitor (Site.remote = null)."""
    text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
    site, names = False, set()
    for attributes, body in SCRIPT.findall(text):
        if re.search(r'\bsrc\s*=', attributes, re.I):
            continue
        for found in SITE_ASSIGNMENT.finditer(body):
            site = True
            if found[1] != 'remote':
                continue
            if body.startswith('null', found.end()):
                names.add('')
                continue
            try:
                remote, _ = json.JSONDecoder().raw_decode(body, found.end())
            except (ValueError, RecursionError):
                raise IncompleteData('Не удалось прочитать данные страницы ЖЖ.') from None
            name = remote.get('username') if isinstance(remote, dict) else None
            names.add(name if isinstance(name, str) else '')
    if not site:
        return None
    if len(names) > 1:
        raise IncompleteData('ЖЖ вернул неоднозначные данные страницы.')
    return next(iter(names), '')


def verify_account(site, account):
    actual = site.get('remote', {}).get('username')
    if account and isinstance(actual, str) and actual and actual != account:
        raise AccountChanged(f'ЖЖ показывает страницы для другого аккаунта, а не для {account}. '
                             'Войдите в нужный аккаунт и продолжите загрузку.')
    if actual != account:
        raise AuthenticationRequired('ЖЖ не подтвердил нужный аккаунт на странице. Проверьте вход.')


def clean_html(body):
    """Keep authored markup, excluding site controls and per-view player credentials."""
    from .video import canonical_video
    for tag in body.select('script, form, input, button, style'):
        tag.decompose()
    for tag in body.find_all(True):
        for key in list(tag.attrs):
            value = tag[key]
            if key.startswith(('on', 'data-auth', 'data-token')) or key == 'srcdoc':
                del tag[key]
            elif isinstance(value, str) and re.search(
                    r'(auth[_-]?(?:token|params)|lj_form_auth|lj(?:master)?session)(?:=|%3d|["\s]*:)', value, re.I):
                canonical = canonical_video(value) if key in ('src', 'href') else None
                if canonical and canonical.startswith('https://vc.videos.livejournal.com/'):
                    tag[key] = canonical
                else:
                    del tag[key]
    return body.decode_contents()


def comment(row, reader):
    if not isinstance(row, dict):
        raise IncompleteData('Не удалось прочитать комментарий.')
    try:
        did = int(row['dtalkid'])
        parent = int(row.get('parent') or 0)
        if not 256 <= did < 2**63 or int(row.get('talkid', did // 256)) != did // 256 or not 0 <= parent < 2**63:
            raise ValueError()
    except (TypeError, KeyError, ValueError):
        raise IncompleteData('ЖЖ не подтвердил номер комментария.') from None
    state = 'D' if flag(row.get('deleted')) else 'S' if flag(row.get('screened')) else 'A'
    if reader and state != 'D' and row.get('shown') in (0, '0', False) and not flag(row.get('collapsed')):
        return {'dtalkid': did, 'parentdtalkid': parent, 'state': state, 'is_show': False}
    name = row.get('uname')
    item = {'dtalkid': did, 'parentdtalkid': parent, 'state': state, 'subject': row.get('subject') or ''}
    if isinstance(name, str) and name:
        item['postername'] = name
        if name.startswith('ext_') and row.get('dname'):
            item['identity_display'] = row['dname']
    if row.get('ctime_ts'):
        item['datepost'] = timestamp(row['ctime_ts']) + ' UTC'
    if row.get('userpic'):
        item['userpic'] = row['userpic']
    if state != 'D' and isinstance(row.get('article'), str) and (row['article'] or flag(row.get('loaded'))):
        body = row['article']
        item['body'] = clean_html(BeautifulSoup(body, 'html.parser')) if '<' in body else body
    elif row.get('shown') in (0, '0', False) and not flag(row.get('collapsed')):
        item['is_show'] = False
    return item


class Document:
    def __init__(self, raw, user, account, uid=None, *, reader=None):
        self.reader = account != user if reader is None else reader
        self.base = journal_base(user)
        self.soup = BeautifulSoup(raw.decode('utf-8'), 'html.parser')
        self.site = site_data(self.soup)
        verify_account(self.site, account)
        self.journal = self.site.get('journal', {})
        self.uid = self.journal.get('id')
        if (self.journal.get('username') != user or type(self.uid) is not int or self.uid <= 0
                or (uid is not None and self.uid != uid)):
            raise IncompleteData('ЖЖ не подтвердил имя и ID запрошенного журнала.')
        self.page = self.site.get('page', {})

    def links(self, path, param):
        base = urlsplit(self.base + path)
        for link in self.soup.find_all('a', href=True):
            if param + '=' not in link['href'] or link.find_parent(class_=['aentry-post__text', 'entryunit__text', 'asset-body']):
                continue
            try:
                target = urlsplit(urljoin(base.geturl(), link['href']))
                value = parse_qs(target.query).get(param, [''])[0]
            except ValueError:
                continue
            if (target.netloc == base.netloc and target.path == base.path and target.scheme == 'https'
                    and value.isascii() and value.isdigit() and len(value) <= 8):
                yield int(value)

    def listing(self, skip=0):
        rows = self.page.get('entries')
        if not isinstance(rows, list) or self.site.get('entry'):
            raise IncompleteData('ЖЖ не вернул ленту записей.')
        cards = {card.get('data-itemid'): card for card in self.soup.select('article.entryunit[data-itemid]')}
        entries = []
        for row in rows:
            did = row.get('itemid') if isinstance(row, dict) else None
            if type(did) is not int or not 256 <= did < 2**63:
                raise IncompleteData('Не удалось прочитать номер записи в ленте.')
            card = cards.get(str(did))
            if row.get('journalid') != self.uid:
                if card and 'entryunit--repost' in card['class']:
                    continue  # LJ exposes only the original author's ID, never import it as a local ID.
                raise IncompleteData('ЖЖ вернул запись из другого журнала.')
            if row.get('url') != f'{self.base}/{did}.html':
                raise IncompleteData('Адрес записи не совпадает с журналом.')
            date = card.select_one('time.entryunit__date[datetime]') if card else None
            day = date['datetime'][:10] if date else ''
            entries.append((did, day if re.fullmatch(r'\d{4}-\d\d-\d\d', day) else ''))
        next_skip = min((n for n in self.links('/', 'skip') if skip < n), default=None)
        if next_skip and next_skip > skip + len(rows) + 1:
            raise IncompleteData('ЖЖ пропустил часть ленты при переходе к следующей странице.')
        return entries, next_skip

    def entry(self, did):
        meta = self.site.get('entry', {})
        if meta.get('ditemid') != did or meta.get('journal') != self.journal['username']:
            raise IncompleteData(f'ЖЖ не подтвердил запись {did}.')
        return meta

    def post(self, did, anonymous):
        meta = self.entry(did)
        body = self.soup.select_one('article.aentry-post .aentry-post__text, .b-singlepost-body, .asset-body')
        if body is None:
            raise IncompleteData(f'На странице {did} не найден текст записи.')
        markup = clean_html(body)
        if not body.get_text(strip=True).strip('\u200b\ufeff') and not body.find(
                ['img', 'iframe', 'object', 'embed', 'audio', 'video', 'lj-embed', 'svg', 'picture']) and not body.select_one('[data-rambler-player-id]'):
            raise IncompleteData(f'ЖЖ вернул пустой текст записи {did}.')
        props = {}
        tags = [a.get_text(strip=True) for a in self.soup.select('.aentry-tags a')]
        if tags:
            props['taglist'] = ', '.join(tags)
        post = {'itemid': did // 256, 'ditemid': did, 'anum': did % 256,
                'url': f'{self.base}/{did}.html', 'event': markup,
                'eventtime': timestamp(meta.get('eventtime')), 'subject': meta.get('title') or '',
                'props': props, 'source_format': 'web'}
        for key in ('poster', 'posterid', 'poster_userpic_url'):
            if meta.get(key):
                post[key] = meta[key]
        if self.page.get('replycount') is not None:
            post['reply_count'] = count(self.page['replycount'])
        if flag(meta.get('is_public')):
            post['security'] = 'public'
        elif anonymous:
            raise AuthenticationRequired('ЖЖ не подтвердил открытый доступ к записи.')
        elif meta.get('security') in ('private', 'usemask'):
            post['security'] = meta['security']
        else:
            post['security'] = 'restricted'
        return post

    def discussion(self, did, page, thread=None):
        self.entry(did)
        rows = self.page.get('comments')
        current = count(self.page.get('comments_page') or 1)
        if not isinstance(rows, list) or (not thread and current != page):
            raise IncompleteData(f'ЖЖ не подтвердил страницу {page} комментариев к записи {did}.')
        items = [comment(row, self.reader) for row in rows if not (isinstance(row, dict) and 'more' in row and 'dtalkid' not in row)]
        if thread and not any(item['dtalkid'] == thread for item in items):
            raise IncompleteData('ЖЖ не показал запрошенную ветку.')
        pages = max([current, *self.links(f'/{did}.html', 'page')])
        if not items and self.page.get('replycount') not in (0, '0'):
            raise IncompleteData('ЖЖ не подтвердил пустое обсуждение.')
        return {'comments': items, 'page': current, 'pages': pages}


class WebJournal:
    def __init__(self, client):
        self.client = client
        self.anonymous = client.source['type'] == 'public'
        self.account = None if self.anonymous else client.account
        self.home = None
        self.pin = None

    def read(self, path, user=None):
        client = self.client
        user = username(user or client.user)
        if user != client.user and client.source['type'] != 'own':
            raise AuthenticationRequired('Эта запись из другого журнала.')
        raw = client._request('GET', path, base_url=journal_base(user), headers={'Accept': 'text/html'},
                              **({'foreign_journal': user} if user != client.user else {}))
        try:
            return Document(raw, user, self.account, client.journal_id if user == client.user else None,
                            reader=user != client.user or client.source['type'] in ('public', 'reader'))
        except (ValueError, UnicodeError, RecursionError):
            raise IncompleteData('Не удалось разобрать страницу журнала.') from None

    def open(self):
        client = self.client
        try:
            self.home = doc = self.read('/')
        except HTTPError as exc:
            if exc.status in (404, 410):
                raise JournalNotFound(f'ЖЖ не нашёл журнал {client.user}.') from None
            raise
        client.journal_id = doc.uid
        client.source['id'] = doc.uid
        client.source['is_community'] = flag(doc.journal.get('is_community'))
        if client.source['type'] == 'community' and not client.source['is_community']:
            raise IncompleteData('ЖЖ не подтвердил тип сообщества.')
        client.profile = {'username': client.user, 'userid': doc.uid,
                          'fullname': doc.journal.get('display_username') or client.user}
        if doc.site.get('page', {}).get('entries'):
            from .feed_pin import page_pin
            self.pin = page_pin(str(doc.soup).encode(), client.user, doc.uid, self.account, requested_home=True)
        for script in doc.soup.find_all('script', src=False):
            match = re.search(r'"auth_token"\s*:\s*("(?:[^"\\]|\\.)*")', script.string or '')
            if match:
                client._reaction_token = json.loads(match[1])
                break

    def post(self, did, comments, user=None):
        doc = self.read(f'/{did}.html' + ('?view=comments' if comments else ''), user)
        return doc.post(did, self.anonymous), doc
