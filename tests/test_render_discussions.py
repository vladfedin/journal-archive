import json

from ljarchive.render import build_archive
from ljarchive.storage import Store


def test_build_reads_discussions_by_entry_and_keeps_cross_post_links(tmp_path, monkeypatch):
    store = Store(tmp_path)
    try:
        with store.db:
            store.set('username', 'fixture')
            store.set('defer_activitystreams', True)
            store.save_entry({'itemid': 1, 'anum': 1, 'event': '<a href="https://fixture.livejournal.com/513.html?thread=1793">Ответ</a>'})
            store.save_entry({'itemid': 2, 'anum': 1, 'event': 'Другая запись'})
            store.save_comment({'id': 7, 'jitemid': 2, 'body': 'Ответ'})
            store.save_comment({'id': 8, 'jitemid': 3, 'body': 'Сохранившийся комментарий'})
            store.save_comment({'id': '9', 'body': 'Родительская запись неизвестна'})
        read_comments = store.comments
        phase = ''
        def progress(**values):
            nonlocal phase
            phase = values.get('message', phase)
        def bounded(entry_id=None):
            assert entry_id is not None or phase == 'Статистика'
            return read_comments(entry_id)
        monkeypatch.setattr(store, 'comments', bounded)
        build_archive(store, {'username': 'fixture', 'status': 'partial', 'issues': [], 'entries_saved': 2, 'comments_saved': 3}, progress=progress)
        assert '2.html#comment-7' in (tmp_path / 'entries/1.html').read_text()
        assert 'id="comment-8"' in (tmp_path / 'entries/3.html').read_text()
        assert 'id="comment-9"' in (tmp_path / 'entries/0.html').read_text()
        data = json.loads((tmp_path / 'data/archive.json').read_text())
        assert [c['id'] for c in data['comments']] == [7, 8, '9']
    finally:
        store.close()
