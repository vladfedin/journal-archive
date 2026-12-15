"""Discover libraries without opening their databases, then switch only on request."""
import json
import os
import re
import stat
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

from . import IS_BETA
from .client import ExportError
from .paths import app_data
from .relocation import resolve_output, target_path, relocate
from .sources import ARCHIVE_PATTERN
from .storage import atomic_write, dumps, exclusive_lock


def read_instance(root):
    try:
        info = json.loads((root / 'desktop-instance.json').read_text(encoding='utf-8'))
        if isinstance(info, dict) and isinstance(info.get('output'), str) and Path(info['output']).is_absolute():
            return info
    except (OSError, ValueError):
        pass
    return {}


def installer_directory():
    if sys.platform == 'win32' and getattr(sys, 'frozen', False):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\JournalArchive\Beta') as key:
                return Path(winreg.QueryValueEx(key, 'InstallerDirectory')[0])
        except OSError:
            pass


def candidates():
    stable = app_data().with_name('LiveJournalArchive')
    info = read_instance(stable)
    if info:
        yield Path(info['output'])
    for parent in (installer_directory(), Path(sys.executable).parent if getattr(sys, 'frozen', False) else None):
        if parent and parent.is_absolute():
            yield parent / 'LJArchives'
    yield stable / 'archives'


def linked(path):
    return path.is_symlink() or (os.name == 'nt' and path.exists() and
        getattr(path.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def members(root, *, allow_empty=False):
    """Only archive directories and their job records belong to a library copy."""
    folders = []
    if not root.is_dir() or root.parent == root:
        raise ExportError('Папка архивов недоступна.')
    profiles = app_data().with_name('LiveJournalArchive') / 'browser-profiles'
    if root.is_relative_to(profiles) or profiles.is_relative_to(root):
        raise ExportError('Выберите папку архивов отдельно от профилей браузера.')
    tasks = root / '.jobs'
    if linked(tasks):
        raise ExportError('Папка заданий не должна быть ссылкой.')
    if tasks.is_dir():
        folders.append(tasks)
        if any(linked(f) for f in tasks.glob('*.json')):
            raise ExportError('В папке заданий есть ссылки на другие файлы.')
    for folder in root.iterdir():
        if not re.fullmatch(ARCHIVE_PATTERN, folder.name) or not folder.is_dir():
            continue
        if linked(folder):
            raise ExportError('Выберите папку с исходными архивами без ссылок на другие каталоги.')
        report = folder / 'export-report.json'
        task = tasks / (folder.name + '.json')
        db = folder / 'archive.sqlite3'
        if not any(p.is_file() for p in (db, report, task)):
            continue
        if any(linked(p) for p in (db, report, folder / 'archive.lock', folder / 'index.html')):
            raise ExportError('В архиве обнаружены ссылки на другие файлы.')
        # Only count journals the library can display. Never open SQLite during discovery.
        visible = False
        if (folder / 'index.html').is_file() and report.is_file():
            try:
                meta = json.loads(report.read_text(encoding='utf-8'))
                visible = isinstance(meta, dict) and bool(meta.get('username'))
            except ValueError:
                pass
        if not visible and task.is_file():
            try:
                record = json.loads(task.read_text(encoding='utf-8'))
                params = record['parameters']
                visible = (params['archive'] == folder.name and 'entry_limit' in params
                           and bool(params.get('journal') or params.get('username')) and bool(record['state']['phase']))
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        if not visible and allow_empty and db.is_file():
            # Moving a library also preserves a database before its first render.
            from .deletion import archive_folder
            visible = archive_folder(folder)
        if not visible:
            raise ExportError(f'В папке «{folder.name}» нет читаемого отчёта или параметров загрузки. Проверьте архив.')
        folders.append(folder)
    if not allow_empty and not any(f.name not in ('.jobs', '_demo') for f in folders):
        raise ExportError('Архивы не найдены. Выберите общую папку, внутри которой лежат папки журналов.')
    return folders


def discover(server):
    jobs = server.jobs
    if not IS_BETA or not server.offer_library or (jobs.current or {}).get('archive') not in (None, '_demo'):
        return {}
    if any(f.parent.name != '_demo' for f in jobs.output.glob('*/archive.sqlite3')):
        return {}
    for path in candidates():
        try:
            path = resolve_output(path)
            if path == jobs.output:
                continue
            count = sum(f.name not in ('.jobs', '_demo') for f in members(path))
            return {'path': str(path), 'count': count}
        except (OSError, ValueError, ExportError, RuntimeError):
            continue
    return {}


def check_running(source, own_registry=None):
    """Check only known local desktop instances, including portable installs."""
    import requests
    from .launcher import inspect_server
    for parent in {source.parent, app_data().with_name('LiveJournalArchive')}:
        if own_registry == parent / 'desktop-instance.json':
            continue
        info = read_instance(parent)
        port, identity = info.get('port'), info.get('instance_id')
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(identity, str):
            continue
        try:
            if resolve_output(Path(info['output'])) != source:
                continue
        except (OSError, ValueError, ExportError):
            continue
        with requests.Session() as session:
            session.trust_env = False
            if inspect_server(session, port, identity):
                raise ExportError('Эта папка открыта в другой версии. Нажмите там «Завершить приложение» и повторите.')


def remember(server, output):
    if server.library_registry:
        atomic_write(server.library_registry, dumps({'port': server.server_port, 'instance_id': server.instance_id,
                     'output': str(output), 'library_chosen': True}))
    server.offer_library = False


def connect(server, data):
    from .server import Jobs
    jobs = server.jobs
    action = data.get('action')
    with jobs.lock:
        if (server.jobs is not jobs or jobs.closing_for_work or jobs.formatting or jobs.materials.running
                or jobs.materials.queue or any(t and t.is_alive() for t in (jobs.thread, jobs.move_thread))):
            raise ExportError('Дождитесь завершения работы с архивами.')
        if action == 'skip':
            remember(server, jobs.output)
            return {'phase': 'idle'}
        value = data.get('path')
        if action not in ('attach', 'copy') or not isinstance(value, str) or not Path(value).is_absolute():
            raise ExportError('Укажите полный путь к папке архивов.')
        source = resolve_output(Path(value))
        if source != jobs.output and (source.is_relative_to(jobs.output) or jobs.output.is_relative_to(source)):
            raise ExportError('Выберите другую папку вне текущей библиотеки.')
        if source == jobs.output and action != 'copy':
            raise ExportError('Выберите другую папку вне текущей библиотеки.')
        folders = members(source)
        check_running(source, server.library_registry)
        target = source
        if action == 'copy':
            target = target_path(source, data.get('target'))
            if target.is_relative_to(jobs.output) or jobs.output.is_relative_to(target):
                raise ExportError('Для копии выберите отдельную папку вне текущей библиотеки.')

        def activate(folder):
            with jobs.lock:
                if jobs.closing_for_work:
                    raise ExportError('Приложение завершается. Подключите папку при следующем запуске.')
                new = Jobs(folder, persist_restored=False)
                remember(server, folder)
                jobs.stopping = True
                server.jobs = new
            jobs.sessions.clear()

        def run():
            with ExitStack() as locks:
                for folder in folders:
                    if folder.name != '.jobs' and (folder / 'archive.lock').exists():
                        try:
                            locks.enter_context(exclusive_lock(folder / 'archive.lock'))
                        except OSError as exc:
                            raise ExportError('Архив занят или нет прав на запись. Закройте другую версию и повторите.') from exc
                if action == 'copy':
                    def progress(**values):
                        with jobs.lock:
                            jobs.relocation.update(values)
                    relocate(source, target, activate, progress, copy_folders=folders)
                else:
                    activate(source)

        if action == 'attach':
            run()
            return {'phase': 'complete'}
        jobs.relocation = {'phase': 'copying', 'operation': 'copy', 'target': str(target), 'completed': 0, 'total': 0}
        def worker():
            try:
                run()
            except Exception as exc:
                with jobs.lock:
                    jobs.relocation.update(phase='error', message=str(exc))
        jobs.move_thread = threading.Thread(target=worker, daemon=True)
        jobs.move_thread.start()
        return dict(jobs.relocation)
