"""The website is the production transport, including the first sign-in."""
import json
from urllib.parse import urlsplit

import pytest
import requests

from ljarchive.client import AuthenticationRequired, IncompleteData, LiveJournalClient
from ljarchive.exporter import export
from ljarchive.sync import sync
from ljarchive.web_journal import Document
from test_limited_export import Response


class Website:
    def __init__(self):
        self.calls = []
        self.hosts = []
        self.remote = None
        self.ids = [519, 263]
        self.wrong = False
        self.failures = {}
        self.empty = set()
        self.live = 2

    def page(self, url, payload=None):
        """What the signed-in browser window returns: pages, or the reaction counters it was asked for."""
        if payload is not None:
            return self.request(None, 'POST', url, data=payload, headers={}, allow_redirects=False).content
        return self.request(None, 'GET', url, allow_redirects=False).content

    def html(self, page, entry=None, body=''):
        data = {'journal': {'id': 42, 'username': 'journal', 'is_community': self.remote == 'manager'},
                'page': page}
        if entry:
            data['entry'] = entry
        if self.remote:
            data['remote'] = {'username': self.remote}
        return ('<script>' + '\n'.join(f'Site.{k} = {json.dumps(v)};' for k, v in data.items())
                + '</script>' + body).encode()

    def request(self, session, method, url, **kw):
        assert '/interface/' not in url and not kw['allow_redirects']
        target = urlsplit(url)
        path = target.path + ('?' + target.query if target.query else '')
        self.calls.append((method, path))
        if path == '/login.bml':
            if method == 'GET':
                return Response(content=b'<form action="/login.bml"><input name="lj_form_auth" value="one-time"></form>')
            assert kw['data']['lj_form_auth'] == 'one-time'
            self.remote = kw['data']['user']
            for name in ('ljsession', 'ljloggedin'):
                session.cookies.set(name, 'local-only', domain='.livejournal.com', secure=True)
            return Response(status=302)
        if path == '/community/manage.bml':
            return Response(content=self.html({}, body='<a href="/community/settings.bml?authas=journal">Manage</a>'))
        if target.hostname == 'likes.services.livejournal.com':
            assert not kw['headers'].get('Cookie')
            if session is not None and session.cookies:
                assert kw['headers']['Cookie'] == ''
            items = json.loads(kw['data'])['items']
            return Response(content=json.dumps([{**item, 'count': 0, 'groups': []} for item in items]).encode())
        assert target.hostname == 'journal.livejournal.com' and method == 'GET'
        if target.path == '/':
            offset = int(target.query[5:] or 0)
            did = self.ids[offset]
            row = {'itemid': did, 'journalid': 42, 'url': f'https://journal.livejournal.com/{did}.html'}
            body = f'<article id="entry-journal-{did}" class="entryunit entryunit--view-recent entryunit--sticky" data-itemid="{did}" data-journal="journal"></article>'
            body = body.replace('</article>', f'<time class="entryunit__date" datetime="2024-01-{did // 256:02}"></time></article>')
            if offset + 1 < len(self.ids):
                body += f'<a href="/?skip={offset+1}">Older</a>'
            return Response(content=self.html({'entries': [row]}, body=body))
        did = int(target.path[1:-5])
        if did in self.failures:
            return Response(status=self.failures[did])
        entry = {'journal': 'journal', 'ditemid': did + self.wrong, 'poster': 'journal',
                 'is_public': not self.remote, 'title': 'Заголовок', 'eventtime': 1704067200 + (did // 256 - 1)*86400}
        comments = []
        if did == 519:
            comments = [{'dtalkid': 775, 'uname': 'alice', 'poster': 'journal', 'article': 'Первый'},
                        {'dtalkid': 1031, 'parent': 775, 'uname': 'bob', 'collapsed': 1, 'loaded': 0, 'article': None}]
            if target.query == 'thread=1031':
                comments = [{**comments[1], 'article': 'Ответ', 'loaded': 1, 'collapsed': 0}]
            elif target.query == 'page=2':
                comments = [{'dtalkid': 1287, 'deleted': 1}]
        page = {'comments_page': 2 if target.query == 'page=2' else 1,
                'replycount': self.live if did == 519 else 0, 'comments': comments}
        body = '<article class="aentry-post"><div class="aentry-post__text"><blockquote>Поэзия<br>Текст</blockquote></div></article>'
        if did in self.empty:
            body = '<article class="aentry-post"><div class="aentry-post__text"><br></div></article>'
        if did == 519:
            body += '<a href="?page=2">2</a>'
        return Response(content=self.html(page, entry, body))


@pytest.fixture
def website(monkeypatch):
    site = Website()
    monkeypatch.setattr(LiveJournalClient, '_wait', lambda c, _: c.check())
    def direct(session, method, url, **kw):
        site.hosts.append(urlsplit(url).hostname)  # Requests the app sends itself, outside the browser.
        return site.request(session, method, url, **kw)
    monkeypatch.setattr(requests.Session, 'request', direct)
    return site


@pytest.mark.parametrize('kind,account,slug', [
    ('public', 'journal', 'journal-public'), ('own', 'journal', 'journal'),
    ('community', 'manager', 'journal'), ('reader', 'visitor', 'journal-by-visitor')])
def test_web_sync(tmp_path, website, kind, account, slug):
    report = sync(account, 'private-test-input', tmp_path, source_type=kind, journal='journal')
    assert report['status'] == 'complete', report['issues']
    assert report['entries_saved'] == 2 and report['comments_saved'] == 3
    assert report['deleted_comments'] == 1
    assert website.calls.count(('GET','/519.html?view=comments')) == 1
    assert ('GET', '/519.html?page=2') in website.calls and ('GET', '/519.html?thread=1031') in website.calls
    assert (('POST', '/login.bml') in website.calls) == (kind != 'public')
    archive = json.loads((tmp_path / slug / 'data/archive.json').read_text())
    assert all(e['security'] == ('public' if kind == 'public' else 'restricted') for e in archive['entries'])
    assert any(c['user'] == 'bob' and c['parentid'] == 3 and c['body'] == 'Ответ' for c in archive['comments'])
    for path in (tmp_path / slug).rglob('*'):
        if path.is_file():
            assert all(value not in path.read_bytes() for value in (b'local-only', b'one-time', b'private-test-input'))


def test_public_trial_and_resume(tmp_path, website):
    website.ids = [519]
    opts = dict(source_type='public', entry_limit=10)
    r = export('journal', '', tmp_path, max_requests=2, **opts)
    assert r['request_limit_reached'] and r['entries_saved'] == 1 and r['comments_saved'] == 2
    r = export('journal', '', tmp_path, max_requests=12, **opts)
    assert r['status'] == 'complete', r['issues']
    assert website.calls.count(('GET','/519.html?view=comments')) == 1


def test_urls_and_period_keep_previous_text(tmp_path, website):
    opts = dict(source_type='public', include_comments=False)
    r = sync('journal', '', tmp_path, mode='urls', urls=['https://journal.livejournal.com/263.html'], **opts)
    assert r['entries_saved'] == 1 and not r['comments_saved']
    assert ('GET', '/519.html') not in website.calls and ('GET', '/?skip=1') not in website.calls
    r = sync('journal', '', tmp_path, mode='period', start='2024-01-02', **opts)
    assert r['entries_saved'] == 2
    website.wrong = True
    r = sync('journal', '', tmp_path, mode='full', **opts)
    assert r['status'] == 'partial' and r['entries_saved'] == 2


def test_web_identity_and_unsupported_layout(website):
    with pytest.raises(AuthenticationRequired):
        Document(website.html({}), 'journal', 'owner')
    website.remote = 'visitor'
    with pytest.raises(AuthenticationRequired):
        Document(website.html({}), 'journal', None)
    with pytest.raises(IncompleteData):
        Document(website.html({}), 'journal', 'visitor').listing()


def test_short_trial_includes_pin_from_first_page(tmp_path, website):
    report = export('journal', '', tmp_path, source_type='public', entry_limit=10, images=False)
    assert report['status'] == 'complete'
    assert sorted(report['recent_ids']) == [1, 2]


def test_empty_post_does_not_replace_saved_text_and_resume_repairs_urls(tmp_path, website):
    urls = ['https://journal.livejournal.com/519.html', 'https://journal.livejournal.com/263.html']
    opts = dict(mode='urls', urls=urls, source_type='public', include_comments=False)
    sync('journal', '', tmp_path, **opts)
    website.empty.add(263)
    result = sync('journal', '', tmp_path, **opts)
    assert result['status'] == 'partial'
    file = tmp_path / 'journal-public/data/archive.json'
    assert all('Поэзия' in e['event'] for e in json.loads(file.read_text())['entries'])
    website.empty.clear()
    website.calls.clear()
    result = sync('journal', '', tmp_path, **opts)
    assert result['status'] == 'complete'
    assert ('GET', '/263.html') in website.calls and ('GET', '/519.html') not in website.calls


@pytest.mark.parametrize('code', [403, 404, 410])
def test_unavailable_url_does_not_stop_next_post(tmp_path, website, code):
    website.failures[519] = code
    urls = ['https://journal.livejournal.com/519.html', 'https://journal.livejournal.com/263.html']
    opts = dict(mode='urls', source_type='public', include_comments=False)
    result = sync('journal', '', tmp_path, urls=urls[:1], **opts)
    assert result['status'] == 'partial' and not result['entries_saved'] and result['issues']
    result = sync('journal', '', tmp_path, urls=urls, **opts)
    assert result['entries_saved'] == 1 and result['finished_with_skips']
    assert any(item['url'] == urls[0] and str(code) in item['reason'] for item in result['skipped_items'])


def test_tombstone_does_not_replace_missing_live_comment(tmp_path, website):
    website.live = 3
    report = sync('journal', 'test', tmp_path, source_type='own')
    assert report['unavailable_comment_entry_ids'] == [2] or report['pending_comment_entry_ids'] == [2]


def test_tls_timeout_distinguished_from_slow_http():
    from ljarchive.network_errors import network_details
    wrapped = requests.ReadTimeout(TimeoutError('The handshake operation timed out'))
    assert network_details(wrapped)['network_error'] == 'tls_timeout'

@pytest.mark.parametrize('trial', [True, False])
def test_refresh_marks_missing_entry_without_losing_text(tmp_path, website, trial):
    job = export if trial else sync
    opts = dict(source_type='public', include_comments=False)
    job('journal', '', tmp_path, **opts)
    website.ids = [263]
    report = job('journal', '', tmp_path, **opts)
    assert report['unavailable_entry_ids'] == [2]
    data = json.loads(next(tmp_path.glob('*/data/archive.json')).read_text())
    old = next(e for e in data['entries'] if e['itemid'] == 2)
    assert old['source_status'] == 'not_returned' and 'Поэзия' in old['event']


def test_reader_does_not_save_unshown_content(website):
    raw = website.html({'comments': [{'dtalkid': 519, 'shown': 0, 'screened': 1, 'article': 'Hidden'}]},
                       {'journal': 'journal', 'ditemid': 263})
    page = Document(raw, 'journal', None).discussion(263, 1)
    assert 'Hidden' not in str(page) and page['comments'][0]['is_show'] is False

def test_period_resumes_before_first_match(tmp_path, website):
    website.ids = [1543, 1287, 1031, 775, 519, 263]
    opts = dict(source_type='public', mode='period', start='2024-01-01', end='2024-01-01', max_requests=5)
    first = sync('journal', '', tmp_path, **opts)
    assert first['request_limit_reached'] and first['entries_saved'] == 0
    website.calls.clear()
    second = sync('journal', '', tmp_path, **opts)
    assert second['entries_saved'] == 1 and ('GET', '/?skip=1') not in website.calls


@pytest.mark.parametrize('limited,kind,account', [(False,'own','journal'), (True,'reader','visitor'),
                                                  (False,'community','manager')])
def test_browser_session_export_without_form_or_cookie_transfer(tmp_path, website, limited, kind, account):
    from ljarchive.server import Jobs
    import time
    class Browser:
        confirmed = False

        def open_login(self, user):
            assert user == account

        def confirm(self, user):
            assert user == account
            website.remote = user
            self.confirmed = True

        def ready(self, user):
            return self.confirmed and user == account

        def journal_page(self, user, url, budget, cancel, category, payload):
            assert self.ready(user) and '/login.bml' not in url
            budget.consume(category)
            if payload is not None:
                # Reaction counters go through the same window as the pages.
                assert url == 'https://likes.services.livejournal.com/get'
                counted.append(payload)
                return website.request(requests.Session(), 'POST', url, data=payload, headers={},
                                       allow_redirects=False).content, []
            return website.request(None, 'GET', url, allow_redirects=False).content, []

    counted = []
    jobs = Jobs(tmp_path)
    browser = Browser()
    jobs.sessions.browser_for = lambda _: browser
    jobs.start(dict(username=account, journal='journal', source_type=kind, browser_login=True,
                    entry_limit=10 if limited else None, delay=1, max_requests=40))
    deadline = time.monotonic() + 5
    while jobs.snapshot()['phase'] != 'browser_login' and time.monotonic() < deadline:
        time.sleep(.01)
    assert website.calls == []
    jobs.confirm_browser(jobs.state['job_id'])
    jobs.thread.join(10)
    assert jobs.state['phase'] == 'complete', jobs.state.get('message')
    assert jobs.state['entries'] == 2 and jobs.state['comments'] == 3
    assert not jobs.contact_cookie and not jobs.sessions._items
    assert not any(path == '/login.bml' for _, path in website.calls)
    assert counted and not any(host == 'likes.services.livejournal.com' for host in website.hosts)
    # The archive's task remembers the sign-in method for resume and update.
    task = json.loads(next((tmp_path / '.jobs').glob('*.json')).read_text(encoding='utf-8'))
    assert task['parameters']['browser_login'] is True


def test_wrong_browser_account_rejected_before_save(tmp_path, website):
    class Browser:
        def ready(self, account):
            return True

        def journal_page(self, *args):
            website.remote = 'another'
            return website.html({'entries': []}), []

    from ljarchive.client import AccountChanged
    with pytest.raises(AccountChanged):
        sync('journal', '', tmp_path, browser_reader=Browser())
    assert not list(tmp_path.rglob('archive.sqlite3'))


@pytest.mark.parametrize('switch_after', [1, 3])
def test_browser_account_switch_stops_without_recording_refusals(tmp_path, website, switch_after):
    """Signing in to another account in the window mid-export stops the task; nothing is marked as denied."""
    from ljarchive.client import AccountChanged
    reads = []

    class Browser:
        def ready(self, account):
            return True

        def forget(self, account):
            reads.append('forget')

        def journal_page(self, account, url, budget, cancel, category, payload):
            budget.consume(category)
            reads.append(url)
            website.remote = 'journal' if len(reads) <= switch_after else 'another'
            return website.page(url, payload), []

    try:
        report = sync('journal', '', tmp_path, browser_reader=Browser())
    except AccountChanged:
        report = None
    assert 'forget' in reads
    if report is not None:
        assert report['status'] == 'partial' and 'не в аккаунт journal' in report['issues'][0]
        import sqlite3
        database, = tmp_path.rglob('archive.sqlite3')
        text = database.read_bytes()
        assert b'denied' not in text and b'another' not in text


class VideoSite(Website):
    def html(self, page, entry=None, body=''):
        if entry:
            body = body.replace('Текст</blockquote>', 'Текст</blockquote><lj-embed id="5"></lj-embed>')
        return super().html(page, entry, body)


def test_browser_account_switch_during_video_stage_stops_with_reason(tmp_path, monkeypatch):
    import sqlite3
    log = []
    site = VideoSite()
    monkeypatch.setattr(LiveJournalClient, '_wait', lambda client, _: client.check())

    class Browser:
        confirmed = True

        def ready(self, account):
            return self.confirmed

        def forget(self, account):
            log.append('forget')
            self.confirmed = False

        def journal_page(self, account, url, budget, cancel, category, payload=None):
            budget.consume(category)
            site.remote = 'journal'
            return site.page(url, payload), []

        def document(self, account, url, referer, budget, cancel, category='videos'):
            budget.consume(category)
            log.append('document')
            site.remote = 'someone_else'  # Signed in to another account during the video stage.
            return site.request(None, 'GET', url, allow_redirects=False).content, []

    report = sync('journal', '', tmp_path, videos=True, browser_reader=Browser())
    assert log.count('document') == 1 and 'forget' in log
    assert report['status'] == 'partial' and not report.get('finished_with_skips')
    assert 'не в аккаунт journal' in report['issues'][0]
    database, = tmp_path.rglob('archive.sqlite3')
    assert b'denied' not in database.read_bytes() and b'someone_else' not in database.read_bytes()


class NativeVideoSite(Website):
    def html(self, page, entry=None, body=''):
        if entry:
            body = body.replace('Текст</blockquote>', 'Текст</blockquote><div data-rambler-player-id="12345"></div>')
        return super().html(page, entry, body)


def test_browser_account_switch_during_native_video_download_stops_with_reason(tmp_path, monkeypatch):
    import contextlib
    import io
    from ljarchive.video import VideoArchive
    log = []
    site = NativeVideoSite()
    monkeypatch.setattr(LiveJournalClient, '_wait', lambda client, _: client.check())

    @contextlib.contextmanager
    def player(self, request):
        yield io.BytesIO(json.dumps({'success': True, 'result': {'playList': {'type': 'offline', 'id': 12345}}}).encode())
    monkeypatch.setattr(VideoArchive, 'open', player)

    class Browser:
        confirmed = True

        def ready(self, account):
            return self.confirmed

        def forget(self, account):
            log.append('forget')
            self.confirmed = False

        def journal_page(self, account, url, budget, cancel, category, payload=None):
            budget.consume(category)
            site.remote = 'journal'
            return site.page(url, payload), []

        def document(self, account, url, referer, budget, cancel, category='videos'):
            budget.consume(category)
            log.append('document')
            site.remote = 'someone_else'  # Signed in to another account while the video is downloaded.
            return site.request(None, 'GET', url.split('?')[0], allow_redirects=False).content, []

    report = sync('journal', '', tmp_path, videos=True, browser_reader=Browser())
    assert 'forget' in log
    assert report['status'] == 'partial' and not report.get('finished_with_skips')
    assert 'не в аккаунт journal' in report['issues'][0]
    database, = tmp_path.rglob('archive.sqlite3')
    assert b'denied' not in database.read_bytes() and b'someone_else' not in database.read_bytes()


class PictureSite(Website):
    """Each post shows one picture from LJ's image host."""
    def html(self, page, entry=None, body=''):
        if entry:
            did = entry['ditemid']
            body = body.replace('Текст</blockquote>', f'Текст</blockquote><img src="https://ic.pics.livejournal.com/journal/42/{did}/{did}_original.png">')
        return super().html(page, entry, body)


def test_browser_keeps_pictures_and_counters_of_each_read_post(tmp_path, monkeypatch):
    """A stop on the next listing page keeps the read post's picture and reaction counters."""
    import ljarchive.reactions as reactions
    from ljarchive.browser_bridge import BrowserFailure
    from ljarchive.recovery import read_inventory
    from ljarchive.storage import Store
    from test_browser_bridge import PNG
    site, log = PictureSite(), []
    monkeypatch.setattr(LiveJournalClient, '_wait', lambda client, _: client.check())
    monkeypatch.setattr(reactions, 'BATCH_SIZE', 2)

    class Browser:
        def ready(self, account):
            return True

        def forget(self, account):
            pass

        def journal_page(self, account, url, budget, cancel, category, payload=None):
            budget.consume(category)
            site.remote = 'journal'
            if 'skip=1' in url:
                raise BrowserFailure('browser_address')
            log.append('counters' if payload else urlsplit(url).path)
            return site.page(url, payload), []

        def take_page_image(self, account, url):
            log.append('taken ' + url.rsplit('/', 1)[1])
            return PNG, '.png', [{'url': url, 'transport': 'browser', 'with_page': True}]

        def image(self, *args):
            raise AssertionError('The page already loaded this picture.')

    report = sync('journal', '', tmp_path, images=True, browser_reader=Browser())
    assert report['status'] == 'partial' and '/263.html' not in log
    assert log.index('/519.html') < log.index('taken 519_original.png') < log.index('counters')
    store = Store(tmp_path / 'journal')
    try:
        picture = 'https://ic.pics.livejournal.com/journal/42/519/519_original.png'
        path = store.get('media')[picture]
        assert (tmp_path / 'journal' / path).read_bytes() == PNG
        assert store.get('entry_materials')['2']['urls'] == [picture]
        assert store.reactions('post')[2]['count'] == 0
    finally:
        store.close()
    assert read_inventory(tmp_path / 'journal')['units']['images'] == set()


def test_password_sign_in_without_connection_suggests_the_browser(monkeypatch):
    from ljarchive.client import ExportError
    client = LiveJournalClient('journal', 'secret')

    def unreachable(url):
        try:
            raise requests.ReadTimeout(TimeoutError('The handshake operation timed out'))
        except requests.ReadTimeout as exc:
            raise ExportError('Истекло время установки защищённого соединения с ЖЖ (TLS). Ответ HTTP не получен.') from exc

    def refused(url):
        raise ExportError('ЖЖ не принял пароль.')

    try:
        monkeypatch.setattr(client, 'ensure_web_session', unreachable)
        with pytest.raises(ExportError) as stop:
            client.generate_session()
        assert str(stop.value).startswith('Истекло время') and '«В Chrome или Edge»' in str(stop.value)
        monkeypatch.setattr(client, 'ensure_web_session', refused)
        with pytest.raises(ExportError) as stop:
            client.generate_session()
        assert str(stop.value) == 'ЖЖ не принял пароль.'
    finally:
        client.close()


def picture_browser(site, log):
    class Browser:
        wanted = None

        def ready(self, account):
            return True

        def forget(self, account):
            pass

        def journal_page(self, account, url, budget, cancel, category, payload=None):
            budget.consume(category)
            site.remote = 'journal'
            if payload is None and urlsplit(url).path.endswith('.html'):
                self.wanted = [self.picture_wanted(u) for u in (
                    'https://ic.pics.livejournal.com/journal/42/1/1_original.png', 'https://l-userpic.livejournal.com/1/42')]
            log.append('counters' if payload else urlsplit(url).path)
            return site.page(url, payload), []

        def take_page_image(self, account, url):
            return None

        def image(self, account, url, referer, budget, cancel, category='images'):
            budget.consume(category)
            log.append('image ' + url.rsplit('/', 1)[1])
            return PNG_BYTES, '.png', []

        def release_pictures(self):
            log.append('released')
            self.picture_wanted = None
    return Browser()


PNG_BYTES = bytes.fromhex('89504e470d0a1a0a0000000d4948445200000001000000010800000000'
                          '3a7e9b550000000a4944415478da636000000002000154a24f5d0000000049454e44ae426082')


def test_with_a_request_limit_posts_come_before_their_pictures(tmp_path, monkeypatch):
    """A limited run keeps the old order: every post first, then pictures and counters."""
    site, log = PictureSite(), []
    monkeypatch.setattr(LiveJournalClient, '_wait', lambda client, _: client.check())
    report = sync('journal', '', tmp_path, images=True, max_requests=4, browser_reader=picture_browser(site, log))
    assert '/519.html' in log and '/263.html' in log and report['entries_saved'] == 2
    assert not any(item.startswith('image ') for item in log)  # The limit went to the posts.
    # The discussions also come before the pictures, not between them.
    log.clear()
    sync('journal', '', tmp_path / 'discussions', images=True, max_requests=100, browser_reader=picture_browser(site, log))
    pictures = [i for i, item in enumerate(log) if item.startswith('image ')]
    assert pictures and min(pictures) > max(i for i, item in enumerate(log) if item.endswith('.html'))


def test_page_loads_only_pictures_the_task_saves_and_releases_them(tmp_path, monkeypatch):
    site, log = PictureSite(), []
    monkeypatch.setattr(LiveJournalClient, '_wait', lambda client, _: client.check())
    browser = picture_browser(site, log)
    sync('journal', '', tmp_path, images=False, browser_reader=browser)
    # Pictures in texts are not asked for; userpics are saved anyway.
    assert browser.wanted == [False, True]
    assert not any(item.startswith('image 5') or item.startswith('image 2') for item in log)
    assert log[-1] == 'released' and browser.picture_wanted is None


def test_counters_back_off_after_a_rate_limit_instead_of_retrying_every_batch(tmp_path, monkeypatch):
    import ljarchive.reactions as reactions
    from ljarchive.browser_bridge import BrowserFailure
    site, log = Website(), []
    site.ids = [519, 263, 775]
    monkeypatch.setattr(LiveJournalClient, '_wait', lambda client, _: client.check())
    monkeypatch.setattr(reactions, 'BATCH_SIZE', 1)

    class Browser:
        def ready(self, account):
            return True

        def forget(self, account):
            pass

        def journal_page(self, account, url, budget, cancel, category, payload=None):
            budget.consume(category)
            site.remote = 'journal'
            if payload is not None:
                log.append('likes 429')
                raise BrowserFailure('browser_http', [], 429)
            log.append(urlsplit(url).path)
            return site.page(url, payload), []

    report = sync('journal', '', tmp_path, browser_reader=Browser())
    # One exhausted series while reading, then one more in the reaction stage: not one per batch.
    assert log.count('likes 429') == 8 and report['entries_saved'] == 3
    assert log.index('/775.html') < log.index('likes 429') + 8
    assert any('429' in issue or 'реакц' in issue for issue in report['issues'])
