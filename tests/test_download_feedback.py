import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xmlrpc.client import Binary

import pytest

from ljarchive.client import ExportError, LiveJournalClient, normalized
from ljarchive.comment_page import deleted_threads
from ljarchive.legacy_text import readable, unresolved_entries
from ljarchive.media import Media
from ljarchive.proxy import archive_proxy
from ljarchive.render import build_archive
from ljarchive.storage import Store
from ljarchive.video import VideoArchive


@pytest.mark.parametrize('charset', ['cp1251', 'koi8-r', 'cp866'])
def test_legacy_source_survives_offline_rebuild_and_is_searchable(tmp_path, charset):
    title = 'ПРО ОСЕНЬ И ПРО ПЕРВЫЙ СНЕГ'
    body = '<p>Старая запись про зимний сад и первые заморозки.</p>'
    raw = normalized(Binary(body.encode(charset)))
    assert readable(raw) == body
    store = Store(tmp_path)
    try:
        with store.db:
            store.set('username', 'journal')
            store.save_entry({'itemid': 1, 'subject': normalized(Binary(title.encode(charset))), 'event': raw, 'eventtime': '2002-01-01'})
        report = build_archive(store, {'username': 'journal', 'status': 'complete', 'issues': [],
                                       'entries_saved': 1, 'comments_saved': 0})
        assert not report.get('unknown_encoding_entry_ids')
        page = (tmp_path / 'entries/1.html').read_text()
        assert 'первые заморозки' in page and title in page
        assert title in (tmp_path / 'data/statistics.json').read_text()
        assert any('первые заморозки' in p.read_text() for p in (tmp_path / 'assets').glob('fulltext-journal-*.js'))
        record = json.loads((tmp_path / 'data/archive.json').read_text())['entries'][0]
        assert base64.b64decode(record['event']['base64']) == body.encode(charset)
    finally:
        store.close()


def test_ambiguous_and_binary_bytes_stay_unresolved():
    for raw in [b'\xff', b'\x80\x00\x01', b'\xff\x00' * 8]:
        event = normalized(Binary(raw))
        assert readable(event) is None and unresolved_entries([{'event': event, 'itemid': 1}]) == [1]


def test_proxy_used_by_protocol_images_and_video(tmp_path, monkeypatch):
    requests = []
    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'ok')
        def log_message(self, *args):
            pass
    with ThreadingHTTPServer(('127.0.0.1', 0), Proxy) as proxy:
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv('LJARCHIVE_PROXY', f'http://127.0.0.1:{proxy.server_port}')
        client = LiveJournalClient('journal', '')
        store = Store(tmp_path)
        media = Media(tmp_path, True, threading.Event(), client.budget, client)
        videos = VideoArchive(store, client, lambda **kwargs: None)
        try:
            url = 'http://example.invalid/file'
            for session in [client.session, media.session, videos.session]:
                assert session.get(url, timeout=2).content == b'ok'
                assert session.proxies['https'] == archive_proxy()
            assert requests == [url] * 3
        finally:
            client.close()
            media.close()
            videos.close()
            store.close()
            proxy.shutdown()
            thread.join()
    monkeypatch.setenv('LJARCHIVE_PROXY', 'http://user:secret@localhost:1234')
    with pytest.raises(ExportError) as error:
        archive_proxy()
    assert 'secret' not in str(error.value)


def test_nested_explicit_deletion_with_visible_siblings():
    page = {'comments': [{'dtalkid': 263, 'children': [
        {'dtalkid': 519, 'deleted': 1}, {'dtalkid': 775, 'user_deleted': 1},
        {'dtalkid': 1032, 'deleted': 1}]}]}
    html = f'<script>Site.entry = {{"journal":"journal","ditemid":263}};\nSite.page = {json.dumps(page)};</script>'
    assert deleted_threads(html.encode(), 'journal', 263) == {519}


def test_rebuild_repairs_legacy_report_without_guessing(tmp_path):
    store = Store(tmp_path)
    try:
        with store.db:
            store.set('username', 'journal')
            store.save_entry({'itemid': 1, 'subject': 'Коротко', 'event': normalized(Binary(b'\xff')),
                              'eventtime': '2002-01-01'})
        report = build_archive(store, {'username': 'journal', 'status': 'complete', 'issues': [],
                                       'unknown_encoding_entry_ids': [], 'entries_saved': 1, 'comments_saved': 0})
        assert report['status'] == 'partial' and report['unknown_encoding_entry_ids'] == [1]
        assert 'Не определена кодировка' in ' '.join(report['issues'])
    finally:
        store.close()
