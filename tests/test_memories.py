from legacy_fixture import LegacyFixtureClient as LiveJournalClient
import json
import xmlrpc.client
from urllib.parse import quote
from types import SimpleNamespace

import pytest
import requests

from ljarchive.client import APIError, ExportError, RequestBudget
from ljarchive.exporter import Exporter
from ljarchive.gaps import ATTEMPTS
from ljarchive.memories import Memories, memories_summary
from ljarchive.storage import Store
from test_limited_export import Response, Wire


def did(jitemid):
    return jitemid * 256 + 7


def memory(journal, jitemid, order):
    return {'journal_username': journal, 'itemid': did(jitemid), 'sorttime': order,
            'permalink_url': f'https://{journal}.livejournal.com/{did(jitemid)}.html',
            'subject': f'Memory {jitemid}', 'body': f'Start of {jitemid}', 'time': '2020-01-02 03:04:05',
            'tags': [], 'reply_count': 0, 'security': '', 'poster_username': journal}


def event(jitemid, text, replies=0):
    return {'itemid': jitemid, 'anum': 7, 'subject': f'Memory {jitemid}', 'event': text, 'poster': 'alpha',
            'eventtime': '2019-05-06 07:08:09', 'reply_count': replies, 'props': {}}


class MemoryWire(Wire):
    """The owner's memories page, its JSON-RPC feed and entries of other journals; the rest is the owner's journal."""

    def __init__(self):
        super().__init__()
        self.signed_in = True
        self.memories = [memory('alpha', 4, 3), memory('beta', 8, 2), memory('alpha', 12, 1)]
        self.keywords = {'books': [('alpha', did(4)), ('alpha', did(12))], '*': [('beta', did(8))]}
        self.entries = {('alpha', 4): event(4, 'Full text of 4 <lj-cut>under the cut</lj-cut>', replies=2),
                        ('alpha', 12): event(12, 'Full text of 12')}
        self.memories[0]['reply_count'] = 2
        self.broken = None
        self.faults = {}
        self.http_errors = set()
        self.outage = False  # From the first read of another journal, LJ answers every getevents with a fault.
        self.probe_down = False
        self.probe_fault = None
        self.ignore_keyword_skip = False
        self.hidden = False

    def request(self, method, url, **kwargs):
        if url == 'https://owner.livejournal.com/memories/':
            self.calls.append(('memories_page', kwargs.get('headers', {})))
            remote = json.dumps({'username': 'owner'}) if self.signed_in else 'null'
            options = '<option value="">Choose a word</option>' + ''.join(
                f'<option value="{quote(name)}">{"Uncategorized" if name == "*" else name}</option>' for name in self.keywords)
            return Response(content=f'''<script>Site.remote = {remote};
                Site.page = {{"auth_token":"memories-token"}};</script>
                <select ng-model="feed.filters.userFilter">{options}</select>
                <select class="mobile" ng-model="feed.filters.userFilter">{options}</select>'''.encode())
        if url == 'https://www.livejournal.com/__api/' and 'memories.get_feed_items' in kwargs['data']:
            (request,) = json.loads(kwargs['data'])
            params = request['params']
            self.calls.append(('memories_feed', {**params, 'cookie': kwargs['headers'].get('Cookie')}))
            assert sum(name == 'memories_feed' for name, _ in self.calls) < 50, 'endless feed requests'
            if self.broken == params['skip']:
                self.broken = None
                raise ExportError('test connection lost')
            items = self.memories
            if 'user_keyword' in params:
                wanted = self.keywords.get(params['user_keyword'], [])
                items = [i for i in items if (i['journal_username'], i['itemid']) in wanted]
            skip = 0 if self.ignore_keyword_skip and 'user_keyword' in params else params['skip']
            items = items[skip:skip + 20]
            if params.get('user_keyword') == 'endless':  # A feed that never ends and never repeats.
                items = [memory('alpha', 1000 + skip + n, 0) for n in range(20)]
            return Response(content=json.dumps([{'jsonrpc': '2.0', 'id': 1, 'result': {'items': items, 'time': 1}}]).encode())
        if url.endswith('/interface/xmlrpc'):
            args, name = xmlrpc.client.loads(kwargs['data'])
            params = args[0] if args else {}
            journal = params.get('usejournal') or params.get('journal')
            if self.probe_down and name.endswith('getevents') and params.get('noprops') == 1:
                self.calls.append(('probe_lost', params))
                raise requests.ConnectionError('connection lost')
            if self.probe_fault and name.endswith('getevents') and params.get('noprops') == 1:
                self.calls.append(('probe_fault', params))
                return Response(content=xmlrpc.client.dumps(xmlrpc.client.Fault(self.probe_fault, 'answer')).encode())
            if self.outage == 'down' and name.endswith('getevents'):
                self.calls.append(('outage_' + name.rsplit('.', 1)[-1], params))
                return Response(content=xmlrpc.client.dumps(xmlrpc.client.Fault(502, 'down')).encode())
            if self.outage == 'armed' and journal and journal != 'owner':
                self.outage = 'down'
                return self.request(method, url, **kwargs)
            if journal and journal != 'owner':
                name = name.rsplit('.', 1)[-1]
                self.calls.append(('foreign_' + name, params))
                if (name, journal, params['itemid']) in self.http_errors:
                    return Response(status=404, content=b'not found')
                fault = self.faults.get((name, journal, params['itemid']))
                if fault:
                    return Response(content=xmlrpc.client.dumps(xmlrpc.client.Fault(fault, 'fault')).encode())
                if name == 'getevents':
                    assert params['selecttype'] == 'one'
                    found = self.entries.get((journal, params['itemid']))
                    return Response({'events': [found] if found else []})
                assert name == 'getcomments' and params['journal'] == journal
                if params['itemid'] != 4:
                    return Response({'pages': 0, 'page': 0, 'comments': []})
                child = {'dtalkid': 11 * 256 + 1, 'parentdtalkid': 10 * 256 + 1, 'posterid': 7, 'postername': 'carol',
                         'state': 'A', 'is_loaded': 0}
                if 'dtalkid' in params:
                    return Response({'pages': 1, 'page': 1, 'comments': [{**child, 'body': 'Expanded reply', 'is_loaded': 1}]})
                return Response({'pages': 1, 'page': 1, 'comments': [
                    {'dtalkid': 10 * 256 + 1, 'posterid': 6, 'postername': 'bob', 'state': 'A', 'is_loaded': 1,
                     'body': 'First comment', 'children': [child]}] + ([
                    {'dtalkid': 12 * 256 + 1, 'posterid': 8, 'postername': 'dave', 'state': 'S', 'is_loaded': 1,
                     'is_show': 0, 'body': 'Not for this reader'}] if self.hidden else [])})
        return super().request(method, url, **kwargs)


def client_for(monkeypatch, wire):
    client = LiveJournalClient('owner', 'fixture-password', budget=RequestBudget(None))
    monkeypatch.setattr(client, '_wait', lambda _: client.check())
    monkeypatch.setattr(client.session, 'request', wire.request)
    return client


def run(tmp_path, monkeypatch, wire, **options):
    # Each task has its own start time; real runs never start twice within a second.
    wire.runs = getattr(wire, 'runs', 0) + 1
    monkeypatch.setattr('ljarchive.exporter.now', lambda: f'2026-11-23T10:00:{wire.runs:02d}+00:00')
    client = wire.client = client_for(monkeypatch, wire)
    try:
        return Exporter(tmp_path / 'owner-latest-10', client, images=False, entry_limit=10, memories=True, **options).run()
    finally:
        client.close()


def test_memories_keep_full_texts_discussions_and_keywords(tmp_path, monkeypatch):
    wire = MemoryWire()
    report = run(tmp_path, monkeypatch, wire)
    summary = report['memories']
    assert summary['total'] == 3 and summary['texts_saved'] == 2 and summary['texts_missing'] == 1
    assert summary['comments_saved'] == 2 and summary['open'] == 0 and summary['list_complete']
    assert 'Избранное сохранено не полностью. Можно докачать пропуски.' not in report['issues']
    # The signed-in owner's page and feed; a deleted entry is asked for a finite number of times.
    page_call = next(params for name, params in wire.calls if name == 'memories_page')
    assert page_call['Cookie'] == 'ljsession=fixture-session'
    feeds = [params for name, params in wire.calls if name == 'memories_feed']
    assert all(p['auth_token'] == 'memories-token' and p['cookie'] == 'ljsession=fixture-session' for p in feeds)
    assert {p.get('user_keyword') for p in feeds} == {None, 'books', '*'}
    assert sum(name == 'foreign_getevents' and p['usejournal'] == 'beta' for name, p in wire.calls) == ATTEMPTS
    folder = tmp_path / 'owner-latest-10'
    listing = (folder / 'memories.html').read_text()
    assert all(f'Memory {n}' in listing for n in (4, 8, 12)) and 'books · 2' in listing
    assert 'Только начало текста' in listing
    books = (folder / 'memories-1.html').read_text()
    assert 'Memory 4' in books and 'Memory 12' in books and 'Memory 8' not in books
    page = (folder / 'memories/alpha-1031.html').read_text()
    assert 'under the cut' in page and 'First comment' in page and 'Expanded reply' in page
    gone = (folder / 'memories/beta-2055.html').read_text()
    assert 'Start of 8' in gone and 'удалена или закрыта' in gone
    assert 'memories.html' in (folder / 'index.html').read_text()
    assert 'Избранное' in (folder / 'report.html').read_text()
    data = json.loads((folder / 'data/archive.json').read_text())
    assert len(data['memories']['entries']) == 3 and len(data['memories']['comments']['alpha:1031']) == 2
    # The archived journal's own capabilities are not touched by reads of other journals.
    assert data['source']['capabilities']['posts'] != 'denied'


def test_later_run_keeps_removed_memory_and_does_not_refetch_saved_ones(tmp_path, monkeypatch):
    wire = MemoryWire()
    run(tmp_path, monkeypatch, wire)
    wire.calls.clear()
    wire.memories = [m for m in wire.memories if m['itemid'] != did(12)]
    wire.keywords['books'].remove(('alpha', did(12)))
    report = run(tmp_path, monkeypatch, wire)
    assert report['memories']['total'] == 2 and report['memories']['removed'] == 1
    # Saved texts and finished discussions are not requested again; the closed gap stays closed.
    assert not any(name.startswith('foreign_') for name, _ in wire.calls)
    folder = tmp_path / 'owner-latest-10'
    assert 'Убрано из избранного' in (folder / 'memories.html').read_text()
    assert 'Full text of 12' in (folder / 'memories/alpha-3079.html').read_text()
    wire.memories.append(memory('alpha', 12, 1))
    report = run(tmp_path, monkeypatch, wire)
    assert report['memories']['removed'] == 0 and 'Убрано' not in (folder / 'memories.html').read_text()


def test_memories_without_confirmed_sign_in_are_not_taken_for_the_whole_list(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.signed_in = False
    monkeypatch.setattr(LiveJournalClient, 'ensure_web_session', lambda client, url=None: False)
    report = run(tmp_path, monkeypatch, wire)
    assert report['memories']['total'] == 0 and report['memories']['error']
    assert 'Избранное сохранено не полностью. Можно докачать пропуски.' in report['issues']
    assert not any(name == 'memories_feed' for name, _ in wire.calls)


def test_interrupted_list_resumes_from_the_saved_offset(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.memories = [memory('alpha', n, 100 - n) for n in range(1, 26)]
    wire.keywords = {}
    wire.entries = {('alpha', n): event(n, f'Text {n}') for n in range(1, 26)}
    wire.broken = 20
    client = client_for(monkeypatch, wire)
    store = Store(tmp_path / 'owner')
    with store.db:
        store.set('started_at', 'cycle-1')
    exporter = SimpleNamespace(store=store, client=client, update=lambda *a, **k: None)
    try:
        client.login()
        Memories(exporter).run()
        assert store.get('memories_job')['error'] == 'test connection lost'
        assert memories_summary(store)['total'] == 20
        wire.calls.clear()
        Memories(exporter).run()
        feeds = [p['skip'] for name, p in wire.calls if name == 'memories_feed' and 'user_keyword' not in p]
        assert feeds == [20]
        summary = memories_summary(store)
        assert summary['total'] == 25 and summary['texts_saved'] == 25 and summary['list_complete']
    finally:
        store.close()
        client.close()


def test_other_journals_are_read_only_for_the_owners_memories():
    client = LiveJournalClient('reader', 'secret', journal='bookclub', source_type='reader')
    with pytest.raises(ExportError, match='только для избранного'):
        client.call('getevents', foreign=True, usejournal='alpha', selecttype='one', itemid=1)
    owner = LiveJournalClient('owner', 'secret')
    with pytest.raises(ExportError, match='только для избранного'):
        owner.call('getinbox', foreign=True)
    with pytest.raises(ExportError, match='только в архиве своего журнала'):
        client.memories_page()


def page_of(tmp_path, name):
    return (tmp_path / 'owner-latest-10' / name).read_text()


@pytest.mark.parametrize('failure', ['sign_in', 'connection'])
def test_unfinished_memories_never_read_as_a_finished_archive(tmp_path, monkeypatch, failure):
    wire = MemoryWire()
    if failure == 'sign_in':
        # Even a web sign-in that looks ready must show the owner on the page before the list is trusted.
        wire.signed_in = False
        monkeypatch.setattr(LiveJournalClient, 'ensure_web_session', lambda client, url=None: True)
    else:
        wire.broken = 0
    report = run(tmp_path, monkeypatch, wire)
    assert report['memories']['incomplete'] and report['status'] == 'partial' and not report['finished_with_skips']
    assert 'Архив готов' not in page_of(tmp_path, 'report.html')
    assert 'Загрузка не завершена' in page_of(tmp_path, 'index.html')
    if failure == 'sign_in':
        assert not any(name == 'memories_feed' for name, _ in wire.calls)
        assert 'вход не подтверждён' in report['memories']['error']


def text_gap(tmp_path, mid):
    store = Store.reader(tmp_path / 'owner-latest-10')
    try:
        return json.loads(store.db.execute('SELECT payload FROM memories WHERE id=?', (mid,)).fetchone()[0]).get('text_gap') or {}
    finally:
        store.close()


def test_server_faults_set_one_entry_aside_and_refusals_are_not_gaps(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.faults = {('getevents', 'alpha', 4): 502, ('getevents', 'beta', 8): 300, ('getcomments', 'alpha', 12): 300}
    report = run(tmp_path, monkeypatch, wire)
    # The faulty entry waits for the next run; the others are read; one run counts one attempt.
    assert report['memories']['incomplete'] and report['memories']['texts_saved'] == 1
    assert sum(n == 'foreign_getevents' and p['usejournal'] == 'alpha' and p['itemid'] == 4 for n, p in wire.calls) == 1
    assert text_gap(tmp_path, 'alpha:1031')['attempts'] == 1
    del wire.faults[('getevents', 'alpha', 4)]
    report = run(tmp_path, monkeypatch, wire)
    # Refusals are reported for this task and not counted as gaps; the archive is finished.
    assert report['memories']['texts_saved'] == 2 and not report['memories']['incomplete']
    assert sum(n == 'foreign_getevents' and p['usejournal'] == 'beta' for n, p in wire.calls) == 1
    assert 'не разрешил вашему аккаунту' in page_of(tmp_path, 'memories/beta-2055.html')
    store = Store.reader(tmp_path / 'owner-latest-10')
    try:
        talk = json.loads(store.db.execute("SELECT payload FROM memories WHERE id='alpha:3079'").fetchone()[0])['discussion']
    finally:
        store.close()
    assert not talk.get('attempts') and not talk.get('closed')
    refused = page_of(tmp_path, 'memories/alpha-3079.html')
    assert 'не разрешил вашему аккаунту читать комментарии' in refused and 'код 300' not in refused
    assert 'Повторный запуск' not in refused
    # A refused read of another journal says nothing about the archived journal's own access.
    client = client_for(monkeypatch, wire)
    try:
        client.login()
        before = dict(client.source['capabilities'])
        with pytest.raises(APIError):
            client.call('getevents', foreign=True, usejournal='beta', selecttype='one', itemid=8)
        assert client.source['capabilities'] == before
    finally:
        client.close()


def test_lasting_fault_on_one_entry_closes_after_a_few_runs(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.faults = {('getevents', 'alpha', 4): 500}
    reports = [run(tmp_path, monkeypatch, wire) for _ in range(ATTEMPTS)]
    assert reports[0]['memories']['texts_saved'] == 1 and reports[0]['memories']['incomplete']
    assert text_gap(tmp_path, 'alpha:1031')['closed'] and not reports[-1]['memories']['incomplete']
    assert sum(n == 'foreign_getevents' and p['itemid'] == 4 for n, p in wire.calls) == ATTEMPTS
    # Once closed, the task is finished; the next update refreshes the journal and gives the entry one more look.
    wire.calls.clear()
    report = run(tmp_path, monkeypatch, wire)
    assert any(name == 'getevents' and p.get('selecttype') == 'lastn' for name, p in wire.calls)
    assert sum(n == 'foreign_getevents' for n, _ in wire.calls) == 1 and not report['memories']['incomplete']
    del wire.faults[('getevents', 'alpha', 4)]
    assert run(tmp_path, monkeypatch, wire)['memories']['texts_saved'] == 2


def test_outage_counts_nothing_and_resumes_later(tmp_path, monkeypatch):
    wire = MemoryWire()
    for _ in range(ATTEMPTS):
        wire.outage = 'armed'  # LJ goes down when the memories step starts reading entries.
        report = run(tmp_path, monkeypatch, wire)
        assert report['memories']['incomplete'] and 'не отвечает' in report['memories']['error']
    assert not text_gap(tmp_path, 'alpha:1031').get('attempts')
    wire.outage = False
    assert run(tmp_path, monkeypatch, wire)['memories']['texts_saved'] == 2


def test_feed_that_ignores_the_offset_stops(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.memories = [memory('alpha', n, 100 - n) for n in range(1, 26)]
    wire.keywords = {'books': [(m['journal_username'], m['itemid']) for m in wire.memories]}
    wire.entries = {('alpha', n): event(n, f'Text {n}') for n in range(1, 26)}
    wire.ignore_keyword_skip = True
    report = run(tmp_path, monkeypatch, wire)
    assert sum(p.get('user_keyword') == 'books' for n, p in wire.calls if n == 'memories_feed') == 2
    assert report['memories']['incomplete'] and 'повторяет' in report['memories']['error']


def test_keyword_feed_longer_than_the_list_stops(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.keywords['endless'] = []
    report = run(tmp_path, monkeypatch, wire)
    assert sum(p.get('user_keyword') == 'endless' for n, p in wire.calls if n == 'memories_feed') <= 3
    assert report['memories']['incomplete']


def test_saved_excerpt_and_marks_survive_thinner_answers(tmp_path, monkeypatch):
    wire = MemoryWire()
    run(tmp_path, monkeypatch, wire)
    wire.memories[1].update(subject=None, body=None)
    wire.memories[2]['journal_username'] = None  # Not identifiable: counted, never blocking.
    report = run(tmp_path, monkeypatch, wire)
    gone = page_of(tmp_path, 'memories/beta-2055.html')
    assert 'Start of 8' in gone and 'Memory 8' in gone
    assert report['memories']['invalid'] == 1 and not report['memories']['incomplete']
    # The unrecognised item may be the saved one: its removal is not confirmed.
    assert report['memories']['removed'] == 0


def test_discussion_short_of_the_reply_count_closes_and_hidden_text_is_not_kept(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.memories[0]['reply_count'] = wire.entries[('alpha', 4)]['reply_count'] = 5
    wire.hidden = True
    report = run(tmp_path, monkeypatch, wire)
    summary = report['memories']
    assert summary['discussions_partial'] == 1 and summary['open'] == 0 and not summary['incomplete']
    assert sum(n == 'foreign_getcomments' and 'dtalkid' not in p and p['itemid'] == 4 for n, p in wire.calls) == ATTEMPTS
    page = page_of(tmp_path, 'memories/alpha-1031.html')
    assert 'Not for this reader' not in page and 'Текст скрыт от читателя' in page
    assert 'получено 3 из 5' in page and 'First comment' in page


def test_other_entry_in_answer_is_not_saved_and_links_point_to_lj(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.entries[('alpha', 12)] = {**wire.entries[('alpha', 12)], 'anum': 9}
    wire.memories[0]['permalink_url'] = 'javascript:alert(1)'
    wire.keywords['old'] = [('beta', did(8))]
    report = run(tmp_path, monkeypatch, wire)
    assert report['memories']['texts_saved'] == 1
    assert sum(n == 'foreign_getevents' and p['usejournal'] == 'alpha' and p['itemid'] == 12 for n, p in wire.calls) == ATTEMPTS
    assert 'javascript:' not in page_of(tmp_path, 'memories.html') + page_of(tmp_path, 'memories/alpha-1031.html')
    assert 'href="https://alpha.livejournal.com/1031.html"' in page_of(tmp_path, 'memories/alpha-1031.html')
    assert (tmp_path / 'owner-latest-10/memories-3.html').exists()
    del wire.keywords['old']
    run(tmp_path, monkeypatch, wire)
    assert not (tmp_path / 'owner-latest-10/memories-3.html').exists()


def test_memories_are_only_for_ones_own_journal(tmp_path, monkeypatch):
    reader = LiveJournalClient('reader', 'secret', journal='bookclub', source_type='reader')
    assert not Exporter(tmp_path / 'reader', reader, images=False, memories=True).memories
    reader.close()


def test_saved_comment_text_survives_a_later_answer_without_it(tmp_path):
    store = Store(tmp_path / 'owner')
    memories = Memories(SimpleNamespace(store=store, client=None, update=lambda *a, **k: None))
    record = {'id': 'alpha:1031'}
    try:
        memories.save_comments(record, [{'id': 10, 'parentid': 0, 'state': 'A', 'body': 'Kept', 'dtalkid': 2561}], {})
        memories.save_comments(record, [{'id': 10, 'parentid': 0, 'state': 'A', 'dtalkid': 2561}], {})
        assert memories.comments('alpha:1031')[0]['body'] == 'Kept'
    finally:
        store.close()


def test_unfinished_step_or_another_task_is_incomplete(tmp_path):
    store = Store(tmp_path / 'owner')
    try:
        with store.db:
            store.set('memories_requested', True)
            store.set('started_at', 'task-2')
            store.set('memories_job', {'cycle': 'task-2', 'phase': 'texts', 'listed': []})
        assert memories_summary(store)['incomplete']
        with store.db:
            store.set('memories_job', {'cycle': 'task-1', 'phase': 'done', 'listed': []})
        assert memories_summary(store)['incomplete']
        with store.db:
            store.set('memories_job', {'cycle': 'task-2', 'phase': 'done', 'listed': []})
        assert not memories_summary(store)['incomplete']
    finally:
        store.close()


def test_refused_memory_removed_later_does_not_keep_the_archive_open(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.faults = {('getevents', 'alpha', 12): 300}
    assert not run(tmp_path, monkeypatch, wire)['memories']['incomplete']
    wire.memories = [m for m in wire.memories if m['itemid'] != did(12)] + [{**memory('gamma', 30, 0), 'journal_username': None}]
    wire.keywords['books'].remove(('alpha', did(12)))
    report = run(tmp_path, monkeypatch, wire)
    assert not report['memories']['incomplete'] and report['memories']['invalid'] == 1
    assert report['memories']['total'] == 2  # The unconfirmed removal is neither listed nor counted as removed.


def test_keyword_with_unrecognised_items_is_read_to_the_end(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.memories = [memory('alpha', n, 100 - n) for n in range(1, 20)] + [
        {**memory('gamma', n, 0), 'journal_username': None} for n in (40, 41)]
    wire.entries = {('alpha', n): event(n, f'Text {n}') for n in range(1, 20)}
    wire.keywords = {'all': [(m['journal_username'], m['itemid']) for m in wire.memories]}
    report = run(tmp_path, monkeypatch, wire)
    assert not report['memories']['incomplete'] and report['memories']['invalid'] == 2
    assert report['memories']['texts_saved'] == 19


def test_http_error_on_one_entry_sets_it_aside(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.http_errors = {('getevents', 'alpha', 4)}
    report = run(tmp_path, monkeypatch, wire)
    assert report['memories']['texts_saved'] == 1 and report['memories']['incomplete']
    assert text_gap(tmp_path, 'alpha:1031')['attempts'] == 1


@pytest.mark.parametrize('layout', ['adjacent', 'spread', 'probe_refused'])
def test_several_broken_entries_are_not_an_outage(tmp_path, monkeypatch, layout):
    wire = MemoryWire()
    wire.probe_fault = 300 if layout == 'probe_refused' else None  # A refusal is still LJ's answer.
    broken = [memory('omega', n, 0) for n in (50, 51, 52)]
    good = [memory('alpha', 4, 3), memory('alpha', 12, 1)]
    wire.memories = [broken[0], good[0], broken[1], good[1], broken[2]] if layout == 'spread' else broken + good
    wire.keywords = {}
    wire.faults = {('getevents', 'omega', n): 500 for n in (50, 51, 52)}
    reports = [run(tmp_path, monkeypatch, wire)]
    probes = [p for n, p in wire.calls if n in ('getevents', 'foreign_getevents', 'probe_fault') and p.get('noprops') == 1]
    # Adjacent faults are checked with one read LJ can serve; spread ones are answered in between.
    assert len(probes) == (0 if layout == 'spread' else 1)
    reports += [run(tmp_path, monkeypatch, wire) for _ in range(ATTEMPTS - 1)]
    assert all('не отвечает' not in (r['memories']['error'] or '') for r in reports)
    assert reports[0]['memories']['texts_saved'] == 2 and not reports[-1]['memories']['incomplete']
    assert all(text_gap(tmp_path, f'omega:{did(n)}')['closed'] for n in (50, 51, 52))
    # The probe reads the owner's journal but never records its answer as the journal's capability.
    assert wire.client.source['capabilities']['posts'] != 'denied'


@pytest.mark.parametrize('answer', ['no_events', 'journal_gone'])
def test_answered_failure_after_a_fault_closure_is_final(tmp_path, monkeypatch, answer):
    wire = MemoryWire()
    wire.faults = {('getevents', 'alpha', 4): 500}
    for _ in range(ATTEMPTS):
        run(tmp_path, monkeypatch, wire)
    # The next look gets LJ's own answer: the entry or its whole journal is gone.
    if answer == 'no_events':
        del wire.faults[('getevents', 'alpha', 4)]
        del wire.entries[('alpha', 4)]
    else:
        wire.faults[('getevents', 'alpha', 4)] = 307
    run(tmp_path, monkeypatch, wire)
    assert text_gap(tmp_path, 'alpha:1031')['closed'] and 'fault_cycle' not in text_gap(tmp_path, 'alpha:1031')
    wire.calls.clear()
    run(tmp_path, monkeypatch, wire)
    assert not any(n == 'foreign_getevents' and p['itemid'] == 4 for n, p in wire.calls)


def test_http_error_on_a_discussion_sets_it_aside(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.entries[('alpha', 12)]['reply_count'] = 0
    wire.http_errors = {('getcomments', 'alpha', 4)}
    report = run(tmp_path, monkeypatch, wire)
    assert report['memories']['incomplete'] and report['memories']['texts_saved'] == 2
    assert any(n == 'foreign_getcomments' and p['itemid'] == 12 for n, p in wire.calls)


def test_saved_memory_of_a_deleted_journal_does_not_fake_an_outage(tmp_path, monkeypatch):
    wire = MemoryWire()
    run(tmp_path, monkeypatch, wire)
    wire.faults = {('getevents', 'alpha', 4): 307, **{('getevents', 'omega', n): 500 for n in (50, 51, 52)}}
    wire.memories = [memory('omega', n, 9) for n in (50, 51, 52)] + [memory('gamma', 5, 2), memory('gamma', 6, 1)]
    wire.entries.update({('gamma', 5): event(5, 'Text 5'), ('gamma', 6): event(6, 'Text 6')})
    wire.keywords = {}
    report = run(tmp_path, monkeypatch, wire)
    assert 'не отвечает' not in (report['memories']['error'] or '')
    assert any(n == 'foreign_getevents' and p['usejournal'] == 'gamma' for n, p in wire.calls)


def test_probe_without_answer_counts_nothing(tmp_path, monkeypatch):
    wire = MemoryWire()
    wire.faults = {('getevents', 'alpha', 4): 502, ('getevents', 'beta', 8): 502, ('getevents', 'alpha', 12): 502}
    wire.probe_down = True
    report = run(tmp_path, monkeypatch, wire)
    assert report['memories']['incomplete'] and 'не отвечает' in report['memories']['error']
    assert any(n == 'probe_lost' for n, _ in wire.calls)
    assert not text_gap(tmp_path, 'alpha:1031').get('attempts')
