import json
from unittest.mock import patch

import pytest
import requests

from ljarchive.demo import create_demo
from ljarchive.launcher import prepare_server
from ljarchive.library import discover
from ljarchive.relocation import redirect_file
from ljarchive.storage import Store
from test_desktop_launcher import running


@pytest.fixture
def library(tmp_path, monkeypatch):
    # Only the beta, which keeps its own data folder, offers to connect an earlier library.
    monkeypatch.setattr('ljarchive.library.IS_BETA', True)
    home = tmp_path / 'LiveJournalArchiveBeta'
    for name in ('ljarchive.paths.app_data', 'ljarchive.library.app_data'):
        monkeypatch.setattr(name, lambda: home)
    source = tmp_path / 'прежняя версия' / 'LJArchives'
    create_demo(source / 'example_journal')
    tasks = source / '.jobs'
    tasks.mkdir()
    record = {'parameters': {'archive': 'example_journal', 'username': 'example_journal',
                             'mode': 'full', 'entry_limit': None, 'images': True, 'videos': False,
                             'delay': 4, 'max_requests': None},
              'state': {'phase': 'cancelled', 'slug': 'example_journal', 'entries': 6, 'comments': 12}}
    (tasks / 'example_journal.json').write_text(json.dumps(record), encoding='utf-8')
    monkeypatch.setattr('ljarchive.library.installer_directory', lambda: source.parent)
    (source / 'unrelated.txt').write_text('private')
    return home / 'archives', source


def post(session, url, action, source, target=''):
    return session.post(url + 'api/storage/connect', headers={'Origin': url.rstrip('/')},
                        json={'action': action, 'path': str(source), 'target': str(target)}, timeout=10)


@pytest.mark.parametrize('action', ['copy', 'attach', 'skip'])
def test_first_launch_and_restart(library, action):
    output, source = library
    target = output.with_name('тестовая копия')
    expected = {'copy': target, 'attach': source, 'skip': output}[action]
    before = {f: f.read_bytes() for f in source.rglob('*') if f.is_file() and f.suffix != '.lock'}
    server, url = prepare_server(output, 0)
    with running(server), requests.Session() as session:
        assert post(session, url, action, source, target).status_code == 403
        session.get(url, timeout=5)
        assert session.get(url + 'api/storage/discover').json() == {'count': 1, 'path': str(source)}
        old = server.jobs
        response = post(session, url, action, source, target)
        assert response.status_code == 202, response.text
        if action == 'copy':
            old.move_thread.join(10)
            assert not (target / 'unrelated.txt').exists()
            assert not redirect_file(source).exists()
            assert all(f.read_bytes() == data for f, data in before.items())
        assert session.get(url + 'api/storage/status').json()['output'] == str(expected)
        assert not session.get(url + 'api/storage/discover').json()
        if action != 'skip':
            row = session.get(url + 'api/archives').json()['archives'][0]
            assert row['parameters']['images'] and row['parameters']['delay'] == 4
            assert session.get(url + 'api/status').json()['comments'] == 12
            assert session.get(url + 'archive/example_journal/index.html').ok
    restart, _ = prepare_server(output, 0)
    try:
        assert restart.jobs.output == expected
        assert discover(restart) == {}
    finally:
        restart.server_close()


def test_live_stable_instance_blocks_then_allows_connection(library):
    output, source = library
    stable, _ = prepare_server(source, 0)
    server, url = prepare_server(output, 0)
    with running(server), requests.Session() as session:
        session.get(url)
        with running(stable):
            assert 'другой версии' in post(session, url, 'attach', source).json()['error']
            assert not stable.jobs.stopping and server.jobs.output == output
        assert post(session, url, 'attach', source).ok
        assert server.jobs.output == source


def test_manual_switch_refuses_busy_invalid_and_failed_copy(library):
    output, source = library
    target = output.with_name('new')
    server, url = prepare_server(output, 0)
    with running(server), requests.Session() as session:
        session.get(url)
        assert post(session, url, 'attach', source / 'example_journal').status_code == 400
        assert post(session, url, 'copy', source, source / 'test').status_code == 400
        target.mkdir()
        (target / 'keep').write_text('hello')
        assert post(session, url, 'copy', source, target).status_code == 400
        with patch.object(server.jobs.materials, 'running', True):
            assert post(session, url, 'attach', source).status_code == 400
        store = Store(source / 'example_journal')
        try:
            assert post(session, url, 'attach', source).status_code == 400
        finally:
            store.close()
        with patch('ljarchive.relocation.shutil.copy2', side_effect=OSError('disk full')):
            assert post(session, url, 'copy', source, target.with_name('broken')).ok
            server.jobs.move_thread.join(10)
            assert server.jobs.relocation['phase'] == 'error'
        assert server.jobs.output == output and not target.with_name('broken').exists()
        assert (target / 'keep').read_text() == 'hello'
        assert (source / 'example_journal/archive.sqlite3').exists()
        assert not redirect_file(source).exists()


def test_find_previous_redirected_storage(library, monkeypatch):
    output, source = library
    monkeypatch.setattr('ljarchive.library.installer_directory', lambda: None)
    root = output.parent.with_name('LiveJournalArchive')
    root.mkdir()
    redirect_file(root / 'archives').write_text(json.dumps({'output': str(source)}), encoding='utf-8')
    server, _ = prepare_server(output, 0)
    try:
        assert discover(server)['path'] == str(source)
    finally:
        server.server_close()


def test_mixed_directory_does_not_move_personal_files(library):
    output, source = library
    personal = source / 'personal.lock'
    personal.write_text('personal')
    server, url = prepare_server(output, 0)
    with running(server), requests.Session() as session:
        session.get(url)
        assert post(session, url, 'attach', source).ok
        server.jobs.move(str(output.with_name('different')))
        server.jobs.move_thread.join(10)
        assert server.jobs.relocation['phase'] == 'error'
        assert personal.read_text() == 'personal' and (source / 'unrelated.txt').is_file()
        assert server.jobs.output == source


def test_discovery_does_not_open_or_offer_database_without_metadata(library):
    output, source = library
    (source / 'example_journal/export-report.json').unlink()
    (source / '.jobs/example_journal.json').unlink()
    before = set(source.rglob('*'))
    server, url = prepare_server(output, 0)
    with running(server), requests.Session() as session, patch('sqlite3.connect', side_effect=AssertionError):
        session.get(url)
        assert session.get(url + 'api/storage/discover').json() == {}
        assert post(session, url, 'attach', source).status_code == 400
        assert set(source.rglob('*')) == before


def test_demo_does_not_hide_portable_libraries(library):
    output, source = library
    stable = output.parent.with_name('LiveJournalArchive')
    create_demo(stable / 'archives' / '_demo')
    (stable / 'desktop-instance.json').write_text(json.dumps({'output': str(stable / 'archives')}))
    server, _ = prepare_server(output, 0)
    try:
        assert discover(server) == {'path': str(source), 'count': 1}
    finally:
        server.server_close()


def test_mixed_folder_stays_put_after_last_journal_is_deleted(library):
    output, source = library
    server, url = prepare_server(output, 0)
    with running(server), requests.Session() as session:
        session.get(url)
        assert post(session, url, 'attach', source).ok
        jobs = server.jobs
        jobs.delete_archive('example_journal', jobs.deletion_target('example_journal')['token'])
        jobs.move(str(output.with_name('new')))
        jobs.move_thread.join(10)
        assert jobs.relocation['phase'] == 'error'
        assert (source / 'unrelated.txt').read_text() == 'private'
