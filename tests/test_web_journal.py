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
        self.remote = None
        self.ids = [519, 263]
        self.wrong = False
        self.failures = {}
        self.empty = set()
        self.live = 2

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
            if session.cookies:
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
    monkeypatch.setattr(requests.Session, 'request', lambda session, *a, **kw: site.request(session, *a, **kw))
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
            assert self.ready(user) and payload is None and '/login.bml' not in url
            budget.consume(category)
            return website.request(None, 'GET', url, allow_redirects=False).content, []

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
            return website.request(None, 'GET', url, allow_redirects=False).content, []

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
            return site.request(None, 'GET', url, allow_redirects=False).content, []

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
            return site.request(None, 'GET', url, allow_redirects=False).content, []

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
