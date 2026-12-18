"""A real Chromium session and a local protected-image server, no LJ traffic."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time

import pytest

from ljarchive.browser_bridge import BrowserBridge, BrowserFailure, browser_executable
from ljarchive.client import Cancelled, RequestBudget, RequestLimitReached

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aWQAAAABJRU5ErkJggg==')


@pytest.mark.parametrize('ready_at', [0, 15, 100])
def test_browser_startup_allows_cold_start_but_remains_bounded(monkeypatch, ready_at, tmp_path):
    from types import SimpleNamespace
    import ljarchive.browser_bridge as module
    elapsed = [0.0]
    def sleep(seconds): elapsed[0] += seconds
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep))
    process = SimpleNamespace(poll=lambda: None, wait=lambda **kwargs: 0)
    socket = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *args, **kwargs: process)
    monkeypatch.setattr(module, 'debugging_endpoint', lambda path: 'fixture' if elapsed[0] >= ready_at else None)
    monkeypatch.setattr(module, 'connect', lambda *args, **kwargs: socket)
    bridge = BrowserBridge('fixture', tmp_path, executable='fixture')
    monkeypatch.setattr(bridge, '_call', lambda *args, **kwargs: {})
    try:
        if ready_at < 30:
            bridge._launch()
            assert bridge.socket is socket and ready_at <= elapsed[0] < ready_at + .2
        else:
            with pytest.raises(BrowserFailure) as failure:
                bridge._launch()
            assert failure.value.reason == 'browser_start'
            assert 30 <= elapsed[0] < 30.2
            assert 'endpoint_seen=False' in str(failure.value.__cause__)
            assert bridge.profile_lock is bridge.process is None
    finally:
        bridge.close()


@pytest.fixture
def protected_browser():
    executable = browser_executable()
    if not executable:
        choices = sorted((Path.home()/'.cache/ms-playwright').glob('chromium-*/chrome-linux*/chrome'))
        executable = choices[-1] if choices else None
    if not executable:
        pytest.skip('Chrome/Edge not installed')
    token, calls = secrets.token_hex(20), []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            calls.append(self.path)
            headers = {}
            if self.path.startswith('/framed-'):
                # A long journal page with an embedded player near the top, as LJ renders <lj-embed>:
                # the frame is requested while the rest of the page is still arriving.
                frame = (f'http://localhost:{self.server.server_port}/embed' if self.path == '/framed-foreign' else '/embed')
                head = (b'<script>Site.remote = {"username":"fixture"};</script><article>Entry text</article>'
                        b'<iframe src="' + frame.encode() + b'"></iframe>')
                tail = b'<p>' + b'comment text ' * 60000 + b'</p>'
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.send_header('Content-Length', str(len(head) + len(tail)))
                self.end_headers()
                try:
                    self.wfile.write(head); self.wfile.flush(); time.sleep(.5); self.wfile.write(tail)
                except (BrokenPipeError, ConnectionResetError): pass
                return
            if self.path == '/pic-unsized.png':
                # No declared size: the body ends when the connection closes.
                self.send_response(200)
                self.send_header('Content-Type', 'image/png')
                self.end_headers()
                try: self.wfile.write(PNG)
                except (BrokenPipeError, ConnectionResetError): pass
                return
            if self.path == '/login':
                status, mime, body = 200, 'text/html', b'<link rel="icon" href="data:,"><form action="/signed-in"><button>Sign in</button></form>'
            elif self.path == '/signed-in':
                headers['Set-Cookie'] = 'session=' + token + '; Max-Age=3600; HttpOnly; SameSite=Lax; Path=/'
                status, mime, body = 200, 'text/html', b'<link rel="icon" href="data:,">Signed in'
            elif self.path == '/signed-out':
                headers['Set-Cookie'] = 'session=; Max-Age=0; Path=/'
                status, mime, body = 200, 'text/plain', b'Signed out'
            elif self.path == '/redirect':
                headers['Location'] = '/private.png?auth=' + token
                status, mime, body = 302, 'text/plain', b''
            elif self.path.startswith('/private.png') or self.path == '/login_user.png':
                allowed = self.headers.get('Cookie') == 'session=' + token
                status, mime, body = (200, 'image/png', PNG) if allowed else (403, 'text/html', b'Sign in')
            elif self.path in ('/data/userpics', '/settings', '/other-settings'):
                allowed = self.headers.get('Cookie') == 'session=' + token
                name = 'other' if self.path == '/other-settings' else 'fixture'
                status = 200 if allowed else 403
                mime, body = (('application/atom+xml', b'<feed xmlns="http://www.w3.org/2005/Atom"><title>fixture</title></feed>')
                              if self.path == '/data/userpics' else
                              ('text/html', b'<script>Site.remote = {"username":"' + name.encode() + b'"};</script><form>settings</form>'))
            elif self.path == '/journal':
                allowed = self.headers.get('Cookie') == 'session=' + token
                body = (b'<script>Site.remote = {"username":"fixture"};\n'
                        b'Site.journal = {"username":"fixture","id":42};</script>')
                status, mime = (200 if allowed else 403), 'text/html'
            elif self.path == '/private.html':
                allowed = self.headers.get('Cookie') == 'session=' + token
                status, mime, body = (200, 'text/html', b'<div data-rambler-player-id="123">Private player</div><script>fetch("/unexpected")</script>') if allowed else (403, 'text/html', b'Sign in')
            elif self.path == '/empty-check':
                status, mime, body = 200, 'text/plain', b''
            elif self.path == '/missing.png':
                status, mime, body = 404, 'text/html', b'Missing'
            elif self.path == '/denied.png':
                status, mime, body = 403, 'text/html', b'Access denied'
            elif self.path == '/unauthorized.png':
                status, mime, body = 401, 'text/html', b'Access denied'
            elif self.path == '/limited.png':
                headers['Retry-After'] = '7'
                status, mime, body = 429, 'text/html', b'Wait'
            elif self.path == '/embed':
                status, mime, body = 200, 'text/html', b'EMBEDDED PLAYER FRAME'
            elif self.path in ('/with-pictures', '/101.html'):
                status, mime, body = 200, 'text/html', (
                    b'<p>Entry with pictures</p><img src="/pic-one.png"><img src="/pic-redirect"><img src="/pic-one.png">'
                    b'<img src="/pic-missing.png"><noscript><img src="/tracker.png"></noscript>')
            elif self.path == '/large-text':
                # A long Cyrillic page: each character arrives JSON-escaped, six bytes for two.
                status, mime, body = 200, 'text/html; charset=utf-8', ('<p>' + 'комментарий ' * 600000 + '</p>').encode()
            elif self.path == '/gallery':
                status, mime, body = 200, 'text/html', b'<p>Listing</p>' + b''.join(b'<img src="/pic-gallery-%d.png">' % i for i in range(12))
            elif self.path == '/102.html':
                status, mime, body = 200, 'text/html', b'<p>Entry</p><img src="/pic-unsized.png"><img src="/pic-one.png">'
            elif self.path in ('/pic-one.png', '/pic-two.png', '/tracker.png'):
                status, mime, body = 200, 'image/png', PNG
            elif self.path == '/pic-redirect':
                headers['Location'] = '/pic-two.png'
                status, mime, body = 302, 'text/plain', b''
            elif self.path == '/pic-missing.png':
                status, mime, body = 404, 'text/html', b'Missing'
            elif self.path == '/active.html':
                status, mime, body = 200, 'text/html', b'<script>new WebSocket("ws://" + location.host + "/unbudgeted")</script>'
            else:
                status, mime, body = 200, 'text/html', b'Not an image'
            self.send_response(status)
            for key, value in headers.items(): self.send_header(key, value)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            try: self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError): pass  # Expected when a request is cancelled.
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    base = 'http://127.0.0.1:' + str(server.server_port)
    def validate(url):
        if not url.startswith(base + '/'):
            raise ValueError('outside fixture')
    directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    bridge = BrowserBridge('fixture', Path(directory.name) / 'lj-fixture', executable=executable, headless=True, validate_url=validate, login_url=base + '/login')
    try:
        bridge.open_login('fixture')
        pages = [tab for tab in bridge._call('Target.getTargets')['targetInfos'] if tab['type'] == 'page']
        assert len(pages) == 1 and pages[0]['targetId'] == bridge.target
        yield bridge, base, calls, token
    finally:
        bridge.close(); server.shutdown(); server.server_close(); thread.join(); directory.cleanup()


def sign_in(bridge, base, calls):
    tab = bridge.target
    session = bridge._call('Target.attachToTarget', {'targetId': tab, 'flatten': True})['sessionId']
    bridge._call('Page.navigate', {'url': base + '/signed-in'}, session, timeout=30)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if '/signed-in' in calls:
            result = bridge._call('Runtime.evaluate', {'expression': 'document.body.innerText'}, session)
            if result.get('result', {}).get('value') == 'Signed in':
                bridge.confirm('fixture')
                return
        time.sleep(.02)
    pytest.fail('Browser login did not complete')


def budget(limit=10):
    value = RequestBudget(limit)
    value.delay = 0
    return value


def test_real_browser_uses_login_and_redirects_without_exporting_credentials(protected_browser):
    bridge, base, calls, token = protected_browser
    bridge.confirm('fixture')
    with pytest.raises(BrowserFailure) as failure:
        bridge.image('fixture', base + '/private.png', base + '/', budget(), threading.Event())
    assert failure.value.http_status == 403
    assert failure.value.trace[-1]['http_status'] == 403
    sign_in(bridge, base, calls)
    counter = budget()
    body, ext, trace = bridge.image('fixture', base + '/redirect', base + '/', counter, threading.Event())
    assert body == PNG and ext == '.png'
    assert counter.used == 2
    assert [item['http_status'] for item in trace] == [302, 200]
    assert token not in str(trace) and all('?' not in item['url'] for item in trace)
    with pytest.raises(BrowserFailure):
        bridge.open_login('different')


def test_browser_profile_restores_remembered_login_only_for_same_account(protected_browser, monkeypatch):
    from ljarchive.sessions import Sessions
    bridge, base, calls, _ = protected_browser
    sign_in(bridge, base, calls)
    bridge.close()
    monkeypatch.setattr('ljarchive.paths.browser_profiles', lambda: bridge.profile_dir.parent)
    sessions = Sessions()
    try:
        for name, allowed in [('fixture', True), ('different', False), ('fixture', False)]:
            restored = sessions.browser_for(name)
            restored.executable = bridge.executable
            restored.headless, restored.login_url, restored.validate_url = True, base + '/login', bridge.validate_url
            assert not restored.ready(name)
            calls.clear()
            restored.open_login(name)
            restored.confirm(name)
            if allowed:
                assert restored.image(name, base + '/private.png', base + '/', budget(), threading.Event())[0] == PNG
                body, _ = restored.document(name, base + '/signed-out', base + '/', budget(), threading.Event())
                assert body == b'Signed out'
                restored.close()
            else:
                with pytest.raises(BrowserFailure) as denied:
                    restored.image(name, base + '/private.png', base + '/', budget(), threading.Event())
                assert denied.value.http_status == 403
            assert '/signed-in' not in calls
    finally:
        sessions.clear()


def test_browser_waits_for_a_temporarily_locked_port_file(protected_browser, monkeypatch):
    import ljarchive.browser_bridge as module
    bridge, _, _, _ = protected_browser
    bridge.close()
    read = Path.read_text
    attempts = []
    def locked(path, *args, **kwargs):
        if path.name == 'DevToolsActivePort':
            attempts.append(1)
            if len(attempts) == 1: raise PermissionError('browser is writing')
            if len(attempts) == 2: return '9222\n'  # A partially written file.
            if len(attempts) == 3: return '9222\n/devtools/browser/123'
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', locked)
    connect = module.connect
    connections = []
    def not_listening(*args, **kwargs):
        connections.append(1)
        if len(connections) == 1: raise ConnectionRefusedError('browser is starting')
        return connect(*args, **kwargs)
    monkeypatch.setattr(module, 'connect', not_listening)
    bridge.open_login('fixture')
    assert len(attempts) >= 5 and len(connections) == 2 and bridge.target


def test_real_browser_obeys_budget_cancel_and_http_errors(protected_browser):
    bridge, base, calls, _ = protected_browser
    sign_in(bridge, base, calls)
    calls.clear()
    with pytest.raises(RequestLimitReached) as limited:
        bridge.image('fixture', base + '/redirect', '', budget(1), threading.Event())
    assert limited.value.http_status == 302
    assert limited.value.trace[-1]['http_status'] == 302
    assert '/redirect' in calls and not any(p.startswith('/private.png') for p in calls)
    cancel = threading.Event(); cancel.set()
    with pytest.raises(Cancelled):
        bridge.image('fixture', base + '/private.png', '', budget(), cancel)
    assert not any(p.startswith('/private.png') for p in calls)
    with pytest.raises(BrowserFailure) as missing:
        bridge.image('fixture', base + '/missing.png', '', budget(), threading.Event())
    assert missing.value.http_status == 404
    with pytest.raises(BrowserFailure) as wrong:
        bridge.image('fixture', base + '/page', '', budget(), threading.Event())
    assert wrong.value.reason == 'browser_type' and wrong.value.http_status == 200


def test_real_browser_keeps_pacing_across_files_and_server_deadline(protected_browser, monkeypatch):
    bridge, base, calls, _ = protected_browser
    sign_in(bridge, base, calls)
    counter = budget(); counter.delay = .3
    dispatched = []
    send = bridge._send

    def observe(method, *args, **kwargs):
        if method == 'Fetch.continueRequest':
            dispatched.append(time.monotonic())
        return send(method, *args, **kwargs)

    monkeypatch.setattr(bridge, '_send', observe)
    for _ in range(2):
        bridge.image('fixture', base + '/private.png', '', counter, threading.Event())
    assert calls.count('/private.png') == len(dispatched) == 2
    assert dispatched[1] - dispatched[0] >= .28
    deadlines = []; counter.save_cooldown = deadlines.append
    with pytest.raises(BrowserFailure) as limited:
        bridge.image('fixture', base + '/limited.png', '', counter, threading.Event())
    assert limited.value.http_status == 429
    assert deadlines[-1] >= time.time() + 6
    assert counter.wait_info['http_status'] == 429 and counter.wait_info['server_delay']


def test_download_target_blocks_html_script_even_when_controller_is_delayed(protected_browser, monkeypatch):
    bridge, base, calls, _ = protected_browser
    sign_in(bridge, base, calls)
    # A real page in the login window can still run scripts. This also proves
    # that the fixture would observe the WebSocket handshake if it escaped.
    target = bridge.target
    session = bridge._call('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
    bridge._call('Page.navigate', {'url': base + '/active.html'}, session)
    deadline = time.monotonic() + 5
    while '/unbudgeted' not in calls and time.monotonic() < deadline:
        time.sleep(.02)
    assert '/unbudgeted' in calls
    calls.clear()
    send = bridge._send
    def delayed_send(method, params=None, session=None):
        result = send(method, params, session)
        if method == 'Fetch.continueRequest':
            # Let Chromium parse/execute the response while Python has not yet
            # processed responseReceived and rejected its HTML content type.
            time.sleep(.3)
        return result
    monkeypatch.setattr(bridge, '_send', delayed_send)
    counter = budget(1)
    with pytest.raises(BrowserFailure) as wrong:
        bridge.image('fixture', base + '/active.html', '', counter, threading.Event())
    assert wrong.value.reason == 'browser_type' and wrong.value.http_status == 200
    assert counter.used == 1 and calls.count('/active.html') == 1
    assert '/unbudgeted' not in calls
    body, ext, trace = bridge.image('fixture', base + '/private.png', '', budget(1), threading.Event())
    assert body == PNG and ext == '.png' and trace[-1]['http_status'] == 200


def test_browser_download_persists_file_json_and_html_then_skips_it(protected_browser, tmp_path, monkeypatch):
    import json
    from ljarchive.on_demand import download_one, download_browser_images
    from ljarchive.sessions import Sessions
    from ljarchive.storage import Store
    from ljarchive.render import build_archive
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls)
    sessions = Sessions(); sessions._browsers['fixture'] = bridge
    monkeypatch.setattr('ljarchive.media.authenticated_image_host', lambda u: u.startswith(base + '/'))
    monkeypatch.setattr('ljarchive.on_demand.authenticated_image_host', lambda u: u.startswith(base + '/'))
    store = Store(tmp_path)
    url = base + '/private.png'
    try:
        with store.db:
            store.set('username', 'fixture')
            store.save_entry({'itemid': 1, 'anum': 1, 'subject': 'Protected picture', 'eventtime': '2024-01-01 00:00:00', 'security': 'private', 'event': f'<img src="{url}">', 'extra': {'untouched': True}})
            store.set('media', {url: None})
            store.set('entry_materials', {'1': {'urls': [url]}})
            store.set('media_errors', {url: {'reason': 'web_login', 'http_status': 302, 'requests': 4}})
        updates = []
        # The same session is reused; no password or cookie passes through application forms.
        result = download_one(store, {'entry_id': 1, 'kind': 'image', 'value': url, 'transport': 'browser', 'delay': 1}, threading.Event(), lambda **k: updates.append(k), sessions)
        assert (tmp_path / result['path']).read_bytes() == PNG
        assert not store.get('media_errors')
        evidence = store.get('media_downloads')[url]
        assert evidence['transport'] == 'browser' and evidence['trace'][-1]['http_status'] == 200
        report = {'username': 'fixture', 'status': 'partial', 'created_at': '2026-01-01T00:00:00Z', 'entries_saved': 1, 'comments_saved': 0, 'missing_comments': []}
        build_archive(store, report)
        data = json.loads((tmp_path / 'data/archive.json').read_text())
        assert data['media'][url] == result['path'] and data['media_downloads'][url] == evidence
        assert data['entries'][0]['security'] == 'private' and data['entries'][0]['extra']['untouched']
        assert token not in json.dumps(data)
        assert '../' + result['path'] in (tmp_path / 'entries/1.html').read_text()
        from ljarchive.activitystreams import source_snapshot
        assert source_snapshot(json.loads((tmp_path / 'data/activitystreams.json').read_text())) == data
        calls.clear()
        again = download_browser_images(store, {'delay': 1}, threading.Event(), lambda **k: None, sessions)
        assert again['total'] == 0 and not calls
    finally:
        store.close()


def test_browser_access_denial_and_dns_are_not_password_or_disk_errors(protected_browser, tmp_path, monkeypatch):
    import socket
    from ljarchive.client import LiveJournalClient
    from ljarchive.media import Media
    from ljarchive.on_demand import download_one
    from ljarchive.sessions import Sessions
    from ljarchive.storage import Store
    bridge, base, _, _ = protected_browser
    bridge.confirm('fixture')
    sessions = Sessions(); sessions._browsers['fixture'] = bridge
    monkeypatch.setattr('ljarchive.media.authenticated_image_host', lambda u: u.startswith(base + '/'))
    monkeypatch.setattr('ljarchive.on_demand.authenticated_image_host', lambda u: u.startswith(base + '/'))
    store = Store(tmp_path); url = base + '/private.png'
    try:
        with store.db:
            store.set('username', 'fixture')
            store.save_entry({'itemid': 1, 'event': f'<img src="{url}">'})
        result = download_one(store, {'entry_id': 1, 'kind': 'image', 'value': url, 'transport': 'browser'}, threading.Event(), lambda **k: None, sessions)
        assert result == {'kind': 'unavailable', 'http_status': 403}
        error = store.get('media_errors')[url]
        assert error['http_status'] == 403 and error['session_type'] == 'browser'
        def dns_failure(url): raise socket.gaierror('fixture DNS failure')
        bridge.validate_url = dns_failure
        client = LiveJournalClient('fixture', ''); client.browser = bridge
        media = Media(tmp_path, True, threading.Event(), client=client)
        try:
            assert media.get(url) is None
            assert media.errors[url]['reason'] == 'browser_dns' and not media.stopped
            assert media.errors[url]['requests'] == 0
        finally: media.close(); client.close()
    finally: store.close()


def test_first_http_login_failure_continues_same_file_in_browser(protected_browser, tmp_path, monkeypatch):
    from ljarchive.client import LiveJournalClient, WebLoginRequired
    from ljarchive.media import Media
    bridge, base, calls, _ = protected_browser
    client = LiveJournalClient('fixture', '')
    client.browser = bridge
    confirmations = []
    def confirm():
        confirmations.append(True)
        sign_in(bridge, base, calls)
    client.request_browser = confirm
    media = Media(tmp_path, True, threading.Event(), budget(), client)
    monkeypatch.setattr('ljarchive.media.authenticated_image_host', lambda u: u.startswith(base + '/'))
    monkeypatch.setattr('ljarchive.media.public_url', lambda u: None)
    def http_login_failed(*args, **kwargs): raise WebLoginRequired()
    monkeypatch.setattr(media.session, 'get', http_login_failed)
    try:
        path = media.get(base + '/private.png', referer=base + '/')
        assert (tmp_path / path).read_bytes() == PNG
        assert confirmations == [True] and not media.auth_unavailable
        assert not media.errors and media.downloads[base + '/private.png']['transport'] == 'browser'
    finally:
        media.close(); client.close()


def test_browser_batch_continues_denials_and_keeps_them_closed_on_reload(protected_browser, tmp_path, monkeypatch):
    from ljarchive.on_demand import download_browser_images
    from ljarchive.sessions import Sessions
    from ljarchive.storage import Store
    from ljarchive.media import Media
    bridge, base, calls, _ = protected_browser
    sign_in(bridge, base, calls); calls.clear()
    sessions = Sessions(); sessions._browsers['fixture'] = bridge
    monkeypatch.setattr('ljarchive.media.authenticated_image_host', lambda u: u.startswith(base + '/'))
    monkeypatch.setattr('ljarchive.on_demand.authenticated_image_host', lambda u: u.startswith(base + '/'))
    urls = [base + p for p in ('/denied.png', '/private.png', '/unauthorized.png')]
    store = Store(tmp_path)
    try:
        with store.db:
            store.set('username', 'fixture')
            store.save_entry({'itemid': 1, 'event': ''.join(f'<img src="{u}">' for u in urls)})
            store.set('entry_materials', {'1': {'urls': urls}})
        result = download_browser_images(store, {'delay': 1, 'max_requests': 7}, threading.Event(), lambda **k: None, sessions)
        assert result == {'kind': 'images', 'saved': 1, 'failed': 2, 'total': 3}
        assert calls.index('/private.png') > calls.index('/denied.png')
        assert calls.count('/denied.png') == 1 and calls.count('/unauthorized.png') == 3
        assert calls.count('/private.png') == 1
        media = Media(tmp_path, True, threading.Event())
        try:
            media.load_state(store)
            assert all(e['closed'] and e['status'] == 'failed' for e in media.errors.values())
            assert media.errors[urls[0]]['attempts'] == 1 and media.errors[urls[2]]['attempts'] == 3
            media.retry_failed()
            assert calls.count('/denied.png') == 1  # Closed browser refusals do not reopen on restart.
        finally: media.close()
    finally: store.close()


def test_authenticated_document_and_empty_check_use_browser_without_subrequests(protected_browser):
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls); calls.clear()
    counter = budget(2)
    body, trace = bridge.document('fixture', base + '/private.html', base + '/', counter, threading.Event())
    assert b'Private player' in body and trace[-1]['http_status'] == 200
    empty, trace2 = bridge.document('fixture', base + '/empty-check', base + '/', counter, threading.Event())
    assert empty == b'' and trace2[-1]['http_status'] == 200
    assert calls == ['/private.html', '/empty-check'] and counter.used == 2
    assert token not in str(trace + trace2)


def test_image_name_containing_login_is_not_a_login_page(protected_browser):
    bridge, base, calls, _ = protected_browser
    sign_in(bridge, base, calls)
    # The authenticated image can belong to an account/path containing 'login'.
    body, ext, trace = bridge.image('fixture', base + '/login_user.png', '', budget(), threading.Event())
    assert body == PNG and ext == '.png' and trace[-1]['http_status'] == 200


@pytest.mark.parametrize('code,endpoint,settled', [
    (403, 'image.png', True), (404, 'image.png', True), (410, 'image.png', True),
    (403, 'login.bml', False), (401, 'image.png', False), (429, 'image.png', False)])
def test_final_browser_answer_requires_response_from_image(code, endpoint, settled):
    from ljarchive.gaps import closed, reopen
    from ljarchive.media import settle_browser_answer
    base = 'https://ic.pics.livejournal.com/'
    url = base + 'image.png'
    record = {'session_type': 'browser', 'attempts': 1, 'reason': 'browser_http', 'http_status': code,
              'trace': [{'url': base + endpoint, 'http_status': code}]}
    assert closed(settle_browser_answer(url, record)) == settled
    reopen(record)
    assert not closed(settle_browser_answer(url, record))


def test_real_browser_reads_signed_in_journal_without_password(protected_browser, monkeypatch):
    from ljarchive.client import LiveJournalClient
    from ljarchive.web_journal import Document
    from ljarchive import client as protocol
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls)
    monkeypatch.setattr(protocol, 'journal_base', lambda _: base)
    client = LiveJournalClient('fixture', '', budget=budget(1))
    client.browser_reader = bridge
    client.generate_session()
    raw = client._request('GET', '/journal', base_url=base)
    assert Document(raw, 'fixture', 'fixture').uid == 42
    assert not client.session.cookies and client._cookie is None
    assert client.budget.used == 1
    assert token.encode() not in raw
    with pytest.raises(RequestLimitReached):
        client._request('GET', '/journal', base_url=base)
    assert calls.count('/journal') == 1
    client.close()


def test_signed_in_browser_reads_userpic_feed_and_rejects_another_account(protected_browser, monkeypatch):
    from ljarchive.client import AccountChanged, LiveJournalClient
    from ljarchive import client as protocol
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls)
    monkeypatch.setattr(protocol, 'journal_base', lambda _: base)
    client = LiveJournalClient('fixture', '', budget=budget(5))
    client.browser_reader = bridge
    # The userpic list is an Atom feed.
    assert b'<feed' in client.personal_feed('userpics')
    assert b'settings' in client._request('GET', '/settings', base_url=base, category='personal')
    # Another account signed in to the same window: its settings are not saved.
    with pytest.raises(AccountChanged, match='fixture'):
        client._request('GET', '/other-settings', base_url=base, category='personal')
    # The window has to be checked again before the next read.
    assert not bridge.ready('fixture')
    client.close()


class FlakyBrowser:
    """The signed-in window answers with a sequence of failures before the page."""
    def __init__(self, failures, page=b'<script>Site.remote = {"username":"journal"};</script>'):
        self.failures, self.page, self.calls = list(failures), page, []

    def ready(self, account):
        return True

    def journal_page(self, account, url, budget, cancel, category, payload=None):
        budget.consume(category)
        self.calls.append(url)
        if self.failures:
            status, reason = self.failures.pop(0)
            raise BrowserFailure(reason, [{'url': url, 'network_error': 'net::ERR_TIMED_OUT'}] if reason == 'browser_network' else [], status)
        return self.page, []


def browser_client(monkeypatch, browser, limit=10, activity=None):
    from ljarchive import client as protocol
    from ljarchive.client import LiveJournalClient
    monkeypatch.setattr(protocol, 'backoff', lambda *args, **kwargs: 0)
    requests = RequestBudget(limit, progress=lambda **values: activity.append(values['activity'])
                             if activity is not None and 'activity' in values else None)
    requests.delay = 0
    client = LiveJournalClient('journal', '', budget=requests, delay=1)
    client.delay = 0
    client.browser_reader = browser
    return client


@pytest.mark.parametrize('failures', [[(503, 'browser_http')], [(503, 'browser_http'), (502, 'browser_http'), (None, 'browser_network')],
                                      [(None, 'browser_timeout'), (429, 'browser_http')],
                                      [(None, 'browser_disconnected'), (None, 'browser_unresponsive')]])
def test_browser_reader_retries_temporary_failures_like_http(monkeypatch, failures):
    browser, activity, progress = FlakyBrowser(failures), [], []
    client = browser_client(monkeypatch, browser, activity=activity)
    client.progress = lambda **values: progress.append(values)
    assert b'journal' in client._request('GET', '/', base_url='https://journal.livejournal.com')
    assert len(browser.calls) == len(failures) + 1
    failed = [event for event in activity if event['kind'] == 'failure']
    assert len(failed) == len(failures) and all(event['transport'] == 'browser' for event in failed)
    assert f'попытка {len(failures) + 1} из 4' in progress[-2]['message']


def test_browser_reader_stops_after_the_last_attempt_and_on_permanent_answers(monkeypatch):
    from ljarchive.client import AuthenticationRequired, ExportError, HTTPError, HTTPRateLimited
    browser = FlakyBrowser([(503, 'browser_http')] * 4)
    with pytest.raises(ExportError, match='временно'):
        browser_client(monkeypatch, browser)._request('GET', '/', base_url='https://journal.livejournal.com')
    assert len(browser.calls) == 4
    # The window stays out of reach: the reader learns what happened, not a network code.
    browser = FlakyBrowser([(None, 'browser_disconnected')] * 4)
    with pytest.raises(BrowserFailure, match='Связь с браузером прервалась'):
        browser_client(monkeypatch, browser)._request('GET', '/', base_url='https://journal.livejournal.com')
    assert len(browser.calls) == 4
    browser = FlakyBrowser([(429, 'browser_http')] * 4)
    with pytest.raises(HTTPRateLimited):
        browser_client(monkeypatch, browser)._request('GET', '/', base_url='https://journal.livejournal.com')
    for failure, error in [((404, 'browser_http'), HTTPError), ((403, 'browser_http'), AuthenticationRequired),
                           ((None, 'browser_type'), BrowserFailure)]:
        browser = FlakyBrowser([failure])
        with pytest.raises(error):
            browser_client(monkeypatch, browser)._request('GET', '/', base_url='https://journal.livejournal.com')
        assert len(browser.calls) == 1
    # Retries stay within the request limit.
    browser = FlakyBrowser([(503, 'browser_http')] * 4)
    with pytest.raises(RequestLimitReached):
        browser_client(monkeypatch, browser, limit=2)._request('GET', '/', base_url='https://journal.livejournal.com')
    assert len(browser.calls) == 2


def test_browser_reader_rejects_a_page_for_another_account(monkeypatch):
    from ljarchive.client import AccountChanged, AuthenticationRequired
    browser = FlakyBrowser([], page=b'<script>Site.remote = {"username":"other"};</script>')
    browser.forgotten = []
    browser.forget = browser.forgotten.append
    with pytest.raises(AccountChanged, match='journal'):
        browser_client(monkeypatch, browser)._request('GET', '/', base_url='https://journal.livejournal.com')
    # The next start asks the reader to check the sign-in in the window.
    assert browser.forgotten == ['journal']
    # Signed out in the window: LiveJournal names no account, or sends the window to its sign-in page.
    for page in (b'<script>\nSite.page = {};\nSite.remote = null;\n</script>', b'<script>Site.remote = {};</script>',
                 b'<script>\nSite.journal = {"username":"journal"};\n</script>'):
        with pytest.raises(AccountChanged, match='завершён'):
            browser_client(monkeypatch, FlakyBrowser([], page=page))._request('GET', '/', base_url='https://journal.livejournal.com')
    with pytest.raises(AccountChanged, match='завершён'):
        browser_client(monkeypatch, FlakyBrowser([(None, 'browser_login')]))._request('GET', '/', base_url='https://journal.livejournal.com')
    # The window was closed: the next start opens it again.
    from ljarchive.browser_bridge import BrowserLoginRequired
    class Closed(FlakyBrowser):
        def journal_page(self, *args):
            raise BrowserLoginRequired()
    with pytest.raises(AccountChanged, match='закрыто'):
        browser_client(monkeypatch, Closed([]))._request('GET', '/', base_url='https://journal.livejournal.com')
    # Authored text that repeats the page data is not the page data.
    authored = (b'<title>Site.remote = {}</title><script>\nSite.page = {"comments":[{"article":"Site.remote = {x}"}]};\n'
                b'Site.remote = {"username":"journal"};\n</script><p>Site.remote = {"username":"other"}</p>')
    assert browser_client(monkeypatch, FlakyBrowser([], page=authored))._request('GET', '/', base_url='https://journal.livejournal.com')
    # JSON answers carry no page data.
    browser = FlakyBrowser([], page=b'[{"id":1,"result":{}}]')
    assert browser_client(monkeypatch, browser)._request('GET', '/', base_url='https://journal.livejournal.com')


def test_settings_page_must_name_the_signed_in_account(monkeypatch):
    from ljarchive.client import AuthenticationRequired
    settings = b'<script>Site.remote = {"username":"journal"};</script><form>settings</form>'
    assert browser_client(monkeypatch, FlakyBrowser([], page=settings)).personal_page('/manage/settings/') == settings
    with pytest.raises(AuthenticationRequired):
        browser_client(monkeypatch, FlakyBrowser([], page=b'<form>settings</form>')).personal_page('/manage/settings/')


def test_browser_reader_does_not_wait_for_a_request_it_cannot_send(monkeypatch):
    import time
    from ljarchive import client as protocol
    browser = FlakyBrowser([(429, 'browser_http')])
    client = browser_client(monkeypatch, browser, limit=1)
    monkeypatch.setattr(protocol, 'backoff', lambda *args, **kwargs: 120)
    started = time.monotonic()
    with pytest.raises(RequestLimitReached):
        client._request('GET', '/', base_url='https://journal.livejournal.com')
    assert time.monotonic() - started < 5 and len(browser.calls) == 1


def test_journal_pages_are_not_resolved_locally(monkeypatch, tmp_path):
    """Only the LiveJournal domain is checked for journal pages; the browser resolves names itself."""
    import socket
    import ljarchive.media as media
    calls = []
    monkeypatch.setattr(media.socket, 'getaddrinfo', lambda *args, **kwargs: calls.append(args) or (_ for _ in ()).throw(socket.gaierror()))
    bridge = BrowserBridge('fixture', tmp_path)
    bridge.ready = bridge._connected = lambda *args: True
    bridge._call = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('stop after validation'))
    with pytest.raises(RuntimeError, match='stop after validation'):
        bridge.journal_page('fixture', 'https://journal.livejournal.com/', budget(), threading.Event(), 'posts')
    assert not calls
    with pytest.raises(BrowserFailure) as caught:
        bridge.journal_page('fixture', 'https://journal.example.com/', budget(), threading.Event(), 'posts')
    assert caught.value.reason == 'browser_address'


@pytest.mark.parametrize('path', ['/framed-foreign', '/framed-same'])
def test_journal_page_does_not_load_or_return_embedded_frames(protected_browser, path):
    """A video player or inserted post in a page is not the page: no stop, no frame body, no extra request."""
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls); calls.clear()
    limit = budget(5)
    body, trace = bridge.journal_page('fixture', base + path, limit, threading.Event(), 'livejournal')
    assert b'Entry text' in body and b'comment text' in body and b'EMBEDDED' not in body
    assert '/embed' not in calls and limit.used == 1 and len(trace) == 1


def test_journal_page_keeps_its_own_pictures_for_the_archive(protected_browser):
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls); calls.clear()
    bridge.page_image_url = lambda url: url.startswith(base + '/pic')
    # Without a running export that wants pictures, a page loads none.
    idle = budget(None)
    bridge.journal_page('fixture', base + '/101.html', idle, threading.Event(), 'livejournal')
    assert idle.used == 1 and not any(call.startswith('/pic') for call in calls)
    bridge.picture_wanted = lambda url: True
    unlimited = budget(None)
    body, _ = bridge.journal_page('fixture', base + '/101.html', unlimited, threading.Event(), 'livejournal')
    assert b'Entry with pictures' in body
    one = bridge.take_page_image('fixture', base + '/pic-one.png')
    assert one[0] == PNG and one[1] == '.png' and one[2][0]['with_page'] and one[2][0]['transport'] == 'browser'
    # A redirected picture is kept under the address the page asked for.
    assert bridge.take_page_image('fixture', base + '/pic-redirect')[0] == PNG
    assert bridge.take_page_image('fixture', base + '/pic-one.png') is None  # Taken once.
    assert bridge.take_page_image('fixture', base + '/pic-missing.png') is None
    assert '/tracker.png' not in calls and '/pic-two.png' in calls
    # Every picture request counts: the page, two pictures (one shown twice is loaded once),
    # the redirect hop and the missing file.
    assert unlimited.used == 5 and unlimited.categories['images'] == 4 and calls.count('/pic-one.png') == 1
    # Pictures the archive already has are not loaded again.
    calls.clear()
    bridge.picture_wanted = lambda url: not url.endswith(('/pic-one.png', '/pic-redirect', '/pic-missing.png'))
    again = budget(None)
    bridge.journal_page('fixture', base + '/101.html', again, threading.Event(), 'livejournal')
    assert again.used == 1 and not any(call.startswith('/pic') for call in calls)
    bridge.picture_wanted = lambda url: True
    # The image host asked for a pause: the page does not load from it until then.
    calls.clear()
    paused = budget(None)
    # In LJ the image host is not the journal's; here both are the fixture, so only pictures are paused.
    paused.deadline_for = lambda url: time.time() + 60 if '/pic' in url else 0
    bridge.journal_page('fixture', base + '/101.html', paused, threading.Event(), 'livejournal')
    assert paused.used == 1 and not any(call.startswith('/pic') for call in calls)
    # A listing page shows posts outside the task: it loads no pictures.
    calls.clear()
    listing = budget(None)
    bridge.journal_page('fixture', base + '/with-pictures', listing, threading.Event(), 'livejournal')
    assert listing.used == 1 and not any(call.startswith('/pic') for call in calls)
    # Another account in the window: pictures kept for the old one are dropped.
    bridge.journal_page('fixture', base + '/101.html', budget(None), threading.Event(), 'livejournal')
    bridge.forget('fixture')
    assert bridge.take_page_image('fixture', base + '/pic-one.png') is None
    bridge.confirm('fixture')
    # With a request limit the posts come first: the page loads no pictures.
    calls.clear()
    limited = budget(5)
    bridge.journal_page('fixture', base + '/101.html', limited, threading.Event(), 'livejournal')
    assert limited.used == 1 and not any(call.startswith('/pic') for call in calls)
    # The task is over: what it did not take is dropped and later pages load no pictures.
    bridge.journal_page('fixture', base + '/101.html', budget(None), threading.Event(), 'livejournal')
    bridge.release_pictures()
    assert bridge.picture_wanted is None and not bridge.page_images and bridge.page_image_bytes == 0


def test_browser_sends_only_read_only_queries():
    import json
    from ljarchive.browser_bridge import read_only_payload
    likes, api = 'https://likes.services.livejournal.com/get', 'https://www.livejournal.com/__api/'
    items = [{'journal': 1, 'item': 2}, {'journal': 1, 'item': 2, 'thread': 3}]
    assert read_only_payload(likes, json.dumps({'mode': 0, 'items': items}))
    for wrong in ({'mode': 1, 'items': items}, {'mode': 0, 'items': []}, {'mode': 0, 'items': items, 'vote': 1},
                  {'mode': 0, 'items': [{'journal': 1, 'item': 2, 'type': 'like'}]},
                  {'mode': 0, 'items': [{'journal': '1', 'item': 2}]}, {'mode': 0, 'items': [{'journal': True, 'item': 2}]},
                  {'mode': 0, 'items': [{'journal': 1}]}, {'mode': 0, 'items': [{'journal': 1, 'item': 2}] * 51}):
        assert not read_only_payload(likes, json.dumps(wrong)), wrong
    assert not read_only_payload(likes + '?x=1', json.dumps({'mode': 0, 'items': items}))
    assert not read_only_payload(likes, 'not json')
    assert read_only_payload(api, json.dumps([{'method': 'likes.get_user_list'}]))
    assert not read_only_payload(api, json.dumps([{'method': 'likes.add'}]))
    assert not read_only_payload(api, json.dumps({'mode': 0, 'items': items}))


def test_browser_failures_name_what_happened(tmp_path):
    """A slow browser, a lost connection and a closed tab are different answers."""
    import json
    from types import SimpleNamespace
    from websockets.exceptions import ConnectionClosedError
    from websockets.protocol import State
    class Socket:
        state = State.OPEN
        def __init__(self, answer): self.answer = answer
        def send(self, packet): self.sent = json.loads(packet)
        def recv(self, timeout):
            if self.answer == 'timeout':
                raise TimeoutError()
            if self.answer == 'lost':
                self.state = State.CLOSED
                raise ConnectionClosedError(None, None)
            return json.dumps({'id': self.sent['id'], 'error': {'message': 'No target with given id found'}})
    import subprocess
    def running(timeout): raise subprocess.TimeoutExpired('browser', timeout)
    bridge = BrowserBridge('fixture', tmp_path, executable='fixture')
    bridge.process = SimpleNamespace(poll=lambda: None, wait=running)
    for answer, reason in [('timeout', 'browser_unresponsive'), ('lost', 'browser_disconnected'), ('error', 'browser_closed')]:
        bridge.socket = Socket(answer)
        with pytest.raises(BrowserFailure) as failure:
            bridge._call('Target.activateTarget', {'targetId': 'window'})
        assert failure.value.reason == reason
    # The connection ended because the browser exited: its window is gone.
    bridge.process, bridge.socket = SimpleNamespace(poll=lambda: 0, wait=lambda timeout: 0), Socket('lost')
    with pytest.raises(BrowserFailure) as failure:
        bridge._call('Target.activateTarget', {'targetId': 'window'})
    assert failure.value.reason == 'browser_closed'
    bridge.socket = bridge.process = None


def when_requested(calls, path, action):
    def watch():
        deadline = time.monotonic() + 10
        while path not in calls and time.monotonic() < deadline:
            time.sleep(.01)
        action()
    watcher = threading.Thread(target=watch)
    watcher.start()
    return watcher


def pages(bridge):
    """Page tabs once the browser has finished closing the ones it was asked to close."""
    deadline = time.monotonic() + 3
    while True:
        found = [tab['targetId'] for tab in bridge._call('Target.getTargets')['targetInfos'] if tab['type'] == 'page']
        if len(found) <= 1 or time.monotonic() > deadline:
            return found
        time.sleep(.05)


def test_lost_connection_reaches_the_running_window_again(protected_browser):
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls)
    process, window = bridge.process, bridge.target
    # No keepalive: a computer asleep longer than a ping timeout keeps the connection.
    assert bridge.socket.ping_interval is None
    # As a keepalive timeout did after sleep: the connection ends, the browser and its window stay.
    bridge.socket.close()
    body, _ = bridge.journal_page('fixture', base + '/journal', budget(), threading.Event(), 'livejournal')
    assert b'Site.journal' in body
    assert bridge.process is process and bridge.target == window and bridge.confirmed
    assert pages(bridge) == [window]
    # The connection ends during a read: this read fails with its real reason, the next one
    # connects again and closes the reading tab left behind.
    calls.clear()
    watcher = when_requested(calls, '/framed-local', bridge.socket.close)
    with pytest.raises(BrowserFailure) as failure:
        bridge.journal_page('fixture', base + '/framed-local', budget(), threading.Event(), 'livejournal')
    watcher.join()
    assert failure.value.reason == 'browser_disconnected' and bridge.stray_targets
    body, _ = bridge.journal_page('fixture', base + '/journal', budget(), threading.Event(), 'livejournal')
    assert b'Site.journal' in body and not bridge.stray_targets and pages(bridge) == [window]


def test_unreachable_browser_is_restarted_with_its_window(protected_browser, monkeypatch):
    import ljarchive.browser_bridge as module
    from ljarchive.browser_bridge import BrowserLoginRequired
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls)
    old, endpoint = bridge.process, module.debugging_endpoint
    # The browser runs but its debugging endpoint cannot be reached again.
    monkeypatch.setattr(module, 'debugging_endpoint', lambda path: None if bridge.process is old else endpoint(path))
    bridge.socket.close()
    with pytest.raises(BrowserLoginRequired):
        bridge.journal_page('fixture', base + '/journal', budget(), threading.Event(), 'livejournal')
    assert old.poll() is not None and bridge.process is not old and bridge._connected()
    assert not bridge.confirmed and bridge.target in pages(bridge)
    # A browser that was stopped may not have saved its cookies: the reader signs in again in the window.
    sign_in(bridge, base, calls)
    body, _ = bridge.journal_page('fixture', base + '/journal', budget(), threading.Event(), 'livejournal')
    assert b'Site.journal' in body


def test_page_picture_without_declared_size_is_downloaded_on_its_own(protected_browser):
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls); calls.clear()
    bridge.page_image_url = lambda url: url.startswith(base + '/pic')
    bridge.picture_wanted = lambda url: True
    bridge.journal_page('fixture', base + '/102.html', budget(None), threading.Event(), 'livejournal')
    assert '/pic-unsized.png' in calls and bridge.take_page_image('fixture', base + '/pic-unsized.png') is None
    assert bridge.take_page_image('fixture', base + '/pic-one.png')[0] == PNG
    body, ext, _ = bridge.image('fixture', base + '/pic-unsized.png', '', budget(None), threading.Event())
    assert body == PNG and ext == '.png'


def test_browser_exit_during_a_read_is_a_closed_window(protected_browser):
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls); calls.clear()
    watcher = when_requested(calls, '/framed-local', bridge.process.terminate)
    with pytest.raises(BrowserFailure) as failure:
        bridge.journal_page('fixture', base + '/framed-local', budget(), threading.Event(), 'livejournal')
    watcher.join()
    # A browser that exits may still report the aborted load before its connection ends.
    assert failure.value.reason in ('browser_closed', 'browser_network')
    assert bridge.process.poll() is not None and not bridge.ready('fixture')


def test_long_cyrillic_page_fits_one_message(protected_browser):
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls)
    body, _ = bridge.journal_page('fixture', base + '/large-text', budget(), threading.Event(), 'livejournal')
    assert len(body) > 12 * 1024 * 1024 and body.endswith('комментарий </p>'.encode())


def test_lost_connection_still_asks_for_login_when_the_window_is_gone(tmp_path, monkeypatch):
    """The silent retry finds a new window: the download asks for the sign-in, then saves the picture."""
    from ljarchive.browser_bridge import BrowserLoginRequired
    from ljarchive.client import LiveJournalClient
    from ljarchive.media import Media
    answers = [BrowserFailure('browser_disconnected'), BrowserLoginRequired(), (PNG, '.png', [])]
    class Browser:
        def ready(self, account): return True
        def take_page_image(self, account, url): return None
        def image(self, *args, **kwargs):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
    client = LiveJournalClient('fixture', '')
    client.browser = Browser()
    prompts = []
    client.request_browser = lambda **kwargs: prompts.append(kwargs)
    media = Media(tmp_path, True, threading.Event(), budget(), client)
    monkeypatch.setattr('ljarchive.media.public_url', lambda u: None)
    def no_http(*args, **kwargs): raise AssertionError('LJ pictures are read through the browser')
    monkeypatch.setattr(media.session, 'get', no_http)
    url = 'https://ic.pics.livejournal.com/fixture/1/2/2_original.png'
    try:
        path = media.get(url, referer='https://fixture.livejournal.com/1.html')
        assert path and (tmp_path / path).read_bytes() == PNG
        assert prompts == [{'force': True}] and not answers and not media.errors and not media.browser_failure
    finally:
        media.close(); client.close()


def test_reading_tab_sends_nothing_once_the_read_is_over(protected_browser):
    """Requests the page was still waiting for are refused before its tab closes, not released."""
    bridge, base, calls, token = protected_browser
    sign_in(bridge, base, calls)
    for _ in range(5):
        calls.clear()
        requests = budget(None)
        bridge.journal_page('fixture', base + '/gallery', requests, threading.Event(), 'livejournal')
        time.sleep(.3)
        assert requests.used == 1 and calls == ['/gallery']
