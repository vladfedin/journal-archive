import json
import shutil

import pytest

from ljarchive.fulltext import PARTS
from ljarchive.render import build_archive
from ljarchive.search_library import SearchLibrary
from ljarchive.storage import Store


@pytest.mark.parametrize('mixed', [False, True])
def test_binary_tags_preserved_when_building_search(tmp_path, mixed):
    from xmlrpc.client import Binary
    from ljarchive.client import normalized

    binary = normalized(Binary(b'\xff'))
    tags = [binary, 'сад'] if mixed else binary
    folder = tmp_path / 'journal'
    store = Store(folder)
    try:
        with store.db:
            store.set('username', 'journal')
            store.save_entry({'itemid': 1, 'subject': 'Огород', 'event': 'Зелень',
                              'eventtime': '2004-04-01', 'props': {'taglist': tags}})
        build_archive(store, {'username': 'journal', 'status': 'complete', 'issues': [],
                              'entries_saved': 1, 'comments_saved': 0})
    finally:
        store.close()
    saved = json.loads((folder / 'data/archive.json').read_text(encoding='utf-8'))
    assert saved['entries'][0]['props']['taglist'] == tags
    query = 'сад' if mixed else 'огород'
    assert SearchLibrary().search(tmp_path, {'q': query})['rows'][0]['href'] == 'entries/1.html'
    shard = (folder / 'assets/fulltext-journal-1.js').read_text(encoding='utf-8')
    assert 'Огород' in shard and 'encoding_unknown' not in shard


@pytest.mark.parametrize('fts', [True, False])
def test_fulltext_search_updates_and_portable_copy(tmp_path, fts):
    folder = tmp_path/'journal'
    store = Store(folder)
    with store.db:
        store.set('username', 'journal')
        store.save_entry({'itemid': 3, 'subject': 'Утро', 'eventtime': '2022-01-01',
                          'event': '<lj-cut><p>Ёлка</p><p>у моря</p></lj-cut><img src="https://example.org/old.jpg" alt="Зимняя гавань">',
                          'props': {'taglist': 'воспоминания'}, 'security':'private'})
        store.db.execute("INSERT INTO users VALUES(7, 'alice')")
        store.save_comment({'id': 9, 'jitemid': 3, 'posterid': 7, 'state': 'S', 'date': '2023-02-01',
                            'body': 'Моря здесь нет. Под окном ёлка.'})
        store.db.executemany('INSERT INTO messages VALUES(?,?)',
                             [(i,json.dumps({'qid':i, 'when':i, 'body':'Письмо', 'from':'bob', 'to':'journal',
                                             'subject':'Старая ёлка' if i==1 else 'Сохранено', 'type':18}))
                              for i in range(1,102)])
        store.db.execute('INSERT INTO account_sections VALUES(?,?)',('profile',json.dumps({'status':'captured','data':{'fullname':'Летописец'}})))
    report = {'username':'journal','status':'complete','issues':[], 'entries_saved':1,'comments_saved':1}
    build_archive(store,report)
    library = SearchLibrary()
    library.fts = fts

    def hits(q, **filters):
        result = library.search(tmp_path, {'q':q,**filters})
        assert not result['unavailable']
        return result['rows']

    assert [d['kind'] for d in hits('«елка у моря»')] == ['post']
    assert len(hits('моря елка')) == 2
    reply, = hits('елка',author='ALICE',year='2023')
    assert reply['access']=='Личная · Скрыт' and reply['href']=='entries/3.html#comment-9'
    assert hits('воспоминания',kind='post')
    assert hits('Зимняя гавань',kind='material')[0]['href']=='entries/3.html'
    assert hits('"old.jpg"',kind='material')
    assert hits('Летописец',kind='profile')[0]['href']=='account.html'
    letter, = hits('елка',kind='message')
    assert letter['href']=='messages-2.html#message-1'
    assert 'id="message-1"' in (folder/'messages-2.html').read_text()
    assert len(hits('елка', messages='0'))==2
    with store.db:
        store.save_comment({'id':9,'jitemid':3,'date':'2023','body':'Обновлённый ответ'})
    assert hits('обновленный',kind='comment')
    assert not hits('елка',kind='comment')
    build_archive(store,report,entry_ids=[3])
    store.close()
    portable = tmp_path/'portable'/'assets'
    portable.mkdir(parents=True)
    for part in PARTS:
        name = f'fulltext-{part}.js'
        shutil.copy(folder/'assets'/name,portable/name)
    assert len(hits('обновлённый'))==2
    assert hits('обновлённый',archive='portable')[0]['href'].endswith('#comment-9')
    legacy = tmp_path/'legacy'/'data'
    legacy.mkdir(parents=True)
    for name in ('archive.json', 'materials.json'):
        shutil.copy(folder/'data'/name, legacy/name)
    assert hits('елка',kind='message',archive='legacy')[0]['href'] == 'messages-2.html#message-1'


def test_live_search_keeps_snapshot_until_refresh_or_export_end(tmp_path, monkeypatch):
    from ljarchive import search_library

    folder = tmp_path / 'journal-by-reader-latest-10'
    store = Store(folder)
    library = SearchLibrary()
    from types import SimpleNamespace
    with store.db:
        store.set('username', 'journal')
    clock = [1000]
    monkeypatch.setattr(search_library, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    term = {'q': 'слово'}

    def save(number):
        with store.db:
            store.save_entry({'itemid': number, 'subject': 'Слово', 'eventtime': '2020-01-01'})

    try:
        save(1)
        assert library.search(tmp_path, term, live=True)['total'] == 1
        first = library.indexes[folder].db
        with store.db:
            store.set('last_request_stats', {'requests': 55})
        assert library.search(tmp_path, term)['total'] == 1
        assert library.indexes[folder].db is first
        save(2)
        assert library.search(tmp_path, term, live=True)['total'] == 1
        assert library.indexes[folder].db is first
        clock[0] += search_library.LIVE_REFRESH_SECONDS
        assert library.search(tmp_path, term, live=True)['total'] == 2
        save(3)
        store.close()
        assert library.search(tmp_path, term, live=True)['total'] == 3
    finally:
        store.close()


def test_rollback_journal_search_keeps_cached_results_during_commit(tmp_path, monkeypatch):
    monkeypatch.setattr('ljarchive.storage.local_wal_volume', lambda folder: False)
    store = Store(tmp_path / 'diary')
    library = SearchLibrary()
    query = {'q': 'тема'}
    try:
        with store.db:
            store.set('username', 'diary')
            store.save_entry({'itemid': 1, 'subject': 'Тема', 'eventtime': '2020-01-01'})
        assert library.search(tmp_path, query, live=True)['total'] == 1
        store.db.execute('BEGIN EXCLUSIVE')
        store.save_entry({'itemid': 2, 'subject': 'Тема', 'eventtime': '2020-01-02'})
        cached = library.search(tmp_path, query, live=True)
        assert cached['total'] == 1 and not cached['unavailable']
        store.db.commit()
    finally:
        store.close()
    assert library.search(tmp_path, query, live=True)['total'] == 2


def test_portable_vocabulary_uses_prose_and_original_identity():
    from ljarchive.fulltext import journal_docs
    entries = [{'itemid': 1, 'event': '😀 Слово', 'eventtime': '2001-06-01',
                'props': {'current_music': 'Посторонняя метка'}},
               {'itemid': 2, 'event': 'Перепечатка', 'repost': 1}]
    comments = [{'id': 3, 'jitemid': 1, 'body': 'Ответ', 'user': 'guest', 'identity_display': 'owner',
                 'date': 'Fri, 2 Apr 2004 10:00:00 GMT'},
                {'id': 4, 'jitemid': 1, 'body': 'Без подписи'}]
    docs = list(journal_docs('owner', entries, comments, vocabulary_source={'id': 42}))
    assert docs[0]['prose'] == {'year': '2001', 'role': 'owner', 'length': 8}
    assert 'Посторонняя' in docs[0]['text']
    assert 'prose' not in docs[1]
    assert docs[2]['prose']['role'] == 'others' and docs[2]['prose']['year'] == '2004'
    assert docs[3]['prose']['role'] == 'unknown' and docs[3]['prose']['year'] == 'unknown'


def test_vocabulary_preserves_paragraph_boundaries_and_guest_post_identity():
    from ljarchive.fulltext import journal_docs
    entry = {'itemid': 1, 'event': '<p>Первый абзац</p><ul><li>Следующий</li></ul>', 'posterid': 21}
    doc, = journal_docs('owner', [entry], [], vocabulary_source={'id': 14})
    assert doc['text'] == 'Первый абзац\nСледующий'
    assert doc['prose']['role'] == 'others'
