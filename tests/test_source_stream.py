import json

from ljarchive.data import export_json, snapshot
from ljarchive.storage import Store


def test_source_export_streams_discussions_and_preserves_source(tmp_path, monkeypatch):
    store = Store(tmp_path)
    try:
        with store.db:
            store.set("username", "example")
            store.set("defer_activitystreams", True)
            store.save_entry({"itemid": 2, "event": "Запись", "props": {"extra": [True, None]}})
            store.save_comment({"id": 4, "jitemid": 2, "body": "старое"})
            store.save_comment({"id": 4, "jitemid": 2, "body": 'Текст с "кавычками"\nи переносом',
                                "poster_userpic_url": "https://example.org/pic.jpg"})
            store.save_comment({"id": 6, "jitemid": 2, "parentid": 4, "state": "D"})
            store.save_comment({"id": 7, "jitemid": 2, "body": "Ответ"})
            store.db.execute("INSERT INTO comment_meta VALUES (6,3,'D')")
            store.db.execute("INSERT INTO users VALUES (3,'example')")
            store.save_reactions("comment", 4, {"count": 1, "groups": [1], "authors": {"status": "complete", "users": [
                {"id": 7, "username": "reader", "type": 0},
            ]}})
        expected = snapshot(store)
        # A streaming loop may briefly hold the previous and the current row.
        original = store.iter_comments
        class LiveRecord(dict):
            live = 0
            def __init__(self, item):
                super().__init__(item)
                LiveRecord.live += 1
                assert LiveRecord.live <= 2
            def __del__(self):
                LiveRecord.live -= 1
        def tracked():
            for record in original():
                yield LiveRecord(record)
        monkeypatch.setattr(store, "iter_comments", tracked)
        output = export_json(store, split=True)
        assert json.loads(output.read_bytes()) == expected
        for filename, key in (("entries", "entries"), ("comments", "comments"), ("comment-metadata", "comment_metadata")):
            assert json.loads((output.parent / f"{filename}.json").read_bytes()) == expected[key]
    finally:
        store.close()


def test_streamed_activity_matches_complete_projection_and_canonical_envelope(tmp_path, monkeypatch):
    from ljarchive.activitystreams import to_activitystreams
    store = Store(tmp_path)
    try:
        with store.db:
            store.set('username', 'fixture')
            store.save_entry({'itemid': 1, 'event': '\n«Текст»', 'anum': 1})
            store.save_comment({'id': '2', 'jitemid': 1, 'parentid': 0, 'body': '<p>Ответ</p>',
                                'poster_userpic_url': 'https://example.org/2.jpg'})
            store.save_comment({'id': 3, 'jitemid': 1, 'parentid': 2, 'state': 'D'})
            store.db.execute("INSERT INTO comment_meta VALUES (2,7,'S'),(4,7,'S')")
            # A damaged row can repeat the logical ID with a later selection.
            store.db.execute("""INSERT INTO comments SELECT 9,entry_id,parent_id,
                json_set(payload,'$.poster_userpic_url','https://example.org/last.jpg') FROM comments WHERE id=3""")
        expected = to_activitystreams(snapshot(store))
        def unexpected(*args, **kwargs):
            raise AssertionError('all comments loaded')
        monkeypatch.setattr(store, 'comments', unexpected)
        source = export_json(store, split=True)
        standard = json.loads((source.parent / 'activitystreams.json').read_text())
        assert sum(item['id'].endswith(':comment:2') for item in standard['items']) == 1
        assert standard == expected
        assert json.loads(standard['ja:source']['content']) == json.loads(source.read_text())
    finally:
        store.close()
