import json
import sqlite3

import pytest

from ljarchive.activitystreams import source_snapshot
from ljarchive.comment_state import merge_comment
from ljarchive.data import export_json, json_file
from ljarchive.exporter import Exporter
from ljarchive.resources import estimate
from ljarchive.storage import Store


def test_live_snapshot_and_finished_archive(tmp_path, monkeypatch):
    monkeypatch.setattr('ljarchive.storage.local_wal_volume', lambda folder: True)
    writer = Store(tmp_path)
    reader = Store.reader(tmp_path)
    try:
        assert reader.get('sequence') is None
        writer.db.execute('PRAGMA busy_timeout=100')
        with writer.db:
            writer.set('sequence', 2)
        assert reader.get('sequence') is None
    finally:
        reader.close()
        writer.close()
    with sqlite3.connect(tmp_path/'archive.sqlite3') as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'delete'


def test_reader_deleted_and_hidden_never_replace_missing_visible_reply(tmp_path):
    store = Store(tmp_path)
    job = Exporter(store, type('Client', (), {'source': {'type':'reader'}})())
    try:
        with store.db:
            for cid, state in ((1,'A'), (2,'A'), (3,'S')):
                store.save_comment({'id':cid,'jitemid':1,'posterid':1,'state':state,'body':'text'})
            store.db.execute("INSERT INTO comment_meta VALUES(2,1,'D')")
        assert not job.discussion_complete({'itemid':1,'reply_count':2}, {'seen_ids':[1,2,3]})
        assert job.discussion_complete({'itemid':1,'reply_count':1}, {'seen_ids':[1,2,3]})
        with store.db:
            store.save_comment({'id':3,'jitemid':1,'state':'S','is_show':1})
        assert not job.discussion_complete({'itemid':1,'reply_count':1}, {'seen_ids':[1,2,3]})
    finally:
        store.close()


def test_old_external_identity_restored_from_local_raw(tmp_path):
    store = Store(tmp_path)
    with store.db:
        store.set('username','fixture')
        store.set('comment_identity_migrated',False)
        store.db.execute("INSERT INTO users VALUES(33,'ext_33')")
        store.save_comment({'id':9,'posterid':33,'jitemid':2,'state':'A','body':'original'})
    store.close()
    (tmp_path/'raw').mkdir()
    node={'dtalkid':9*256,'posterid':33,'body':'obsolete','identity_display':'Читатель','identity_type':'OpenID'}
    (tmp_path/'raw/comments-2-page-1.json').write_text(json.dumps({'comments':[node]}))
    store=Store(tmp_path)
    try:
        with store.db:
            store.set('defer_activitystreams', True)
        path=export_json(store,split=True)
        data=json.loads(path.read_text())
        c=data['comments'][0]
        assert (c['user'],c['identity_display'],c['body']) == ('ext_33','Читатель','original')
        assert merge_comment(c,{**c,'identity_display':''})['identity_display']=='Читатель'
        assert 'identity_display' not in merge_comment(c,{'id':9,'posterid':44})
        assert not (path.parent/'activitystreams.json').exists()
        doc=json.loads(export_json(store,format='activitystreams').read_text())
        assert source_snapshot(doc)==data
        assert next(x for x in doc['items'] if x.get('ja:kind')=='comment')['attributedTo']['name']=='Читатель'
    finally:
        store.close()


def test_resource_estimate_handles_reposts_selection_and_retained_versions(tmp_path):
    store=Store(tmp_path)
    try:
        with store.db:
            store.save_entry({'itemid':1,'repost':1,'event':'a','reply_count':1000000})
            store.save_entry({'itemid':2,'event':'Ж'*10000,'reply_count':20})
            store.save_entry({'itemid':2,'event':'a','reply_count':20})
        r=estimate(store, selected={1})
        assert r['expected_comments']==0 and r['estimated_disk']>=20000
        assert estimate(store,selected={2})['expected_comments']==20
    finally:
        store.close()


def test_failed_json_write_preserves_previous_file(tmp_path):
    path=tmp_path/'archive.json'
    path.write_text('old')
    with pytest.raises(OSError):
        with json_file(path) as stream:
            stream.write('incomplete')
            raise OSError('full')
    assert path.read_text()=='old' and list(tmp_path.iterdir())==[path]
