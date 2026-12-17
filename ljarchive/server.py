from __future__ import annotations

import json
import math
import mimetypes
import secrets
import sqlite3
import errno
import threading
import time
import webbrowser
import zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import unquote, urlsplit, parse_qs

from . import IS_BETA, __version__
from .activity import record_activity
from .client import AccountChanged, Cancelled, ExportError, JournalNotFound, RequestBudget, username
from .contact import has_contact_question, send_message
from .demo import create_demo
from .exporter import archive_slug, export, validate_entry_limit
from .render import ARCHIVE_FORMAT_VERSION, ROOT, plural
from .sources import ARCHIVE_PATTERN, archive_base, folder_source, source, stored_source
from .sync import sync, validate_scope, target_slug

TERMINAL = {"complete", "partial", "cancelled", "error", "demo", "idle"}


# Seconds between whole-archive gap counts for a library card while its database keeps changing.
GAPS_RECOUNT = 30


class Jobs:
    PARAMS = ("username", "journal", "source_type", "archive", "mode", "date_from", "date_to", "urls", "entry_limit", "include_comments", "images", "videos", "delay", "max_requests", "account", "messages", "defer_activitystreams", "memories", "browser_login")

    def __init__(self, output: Path, *, persist_restored=True):
        from .relocation import resolve_output
        self.output = resolve_output(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.tasks = self.output / ".jobs"
        self.tasks.mkdir(exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.state = {"phase": "idle"}
        self.activity_clock = time.monotonic()
        self.persisted_clock = 0
        self.cancel = threading.Event()
        self.browser_confirmation = threading.Event()
        self.browser_failure = None
        self.thread = None
        self.stopping = False
        self.restart_until = 0
        self.current = None
        self.contact_cookie = None
        self.contact_receipts = {}
        self.recovery_before = None
        self.recovery_time = 0
        self.recovery_lock = threading.Lock()
        self.gaps_cache = {}
        self.gaps_pending = {}
        self.gaps_started = {}
        self.recovery_thread = None
        self.history = []
        self.move_thread = None
        self.preparation_lock = threading.Lock()
        self.preparations = {}
        self.preparation_threads = []
        self.formatting = set()
        from .sessions import Sessions
        self.sessions = Sessions()
        from .communities import CommunityLookups
        self.community_lookups = CommunityLookups()
        from .live_statistics import LiveStatistics
        self.statistics_cache = LiveStatistics()
        from .search_library import SearchLibrary
        self.search_library = SearchLibrary()
        from .on_demand import MaterialQueue
        self.materials = MaterialQueue(self)
        self.relocation = {"phase": "idle"}
        records = []
        for file in self.tasks.glob("*.json"):
            try:
                record = json.loads(file.read_text(encoding="utf-8"))
                task = self.task_path(record["parameters"]["archive"])
                if task != file or task.with_suffix('.deleting').exists():
                    continue
                records.append(record)
            except (OSError, ValueError, KeyError, TypeError, ExportError):
                continue
        if records:
            latest = max(records, key=lambda item: item.get("updated_at", ""))
            self.state = latest.get("state", {"phase": "idle"})
            if self.state.get("phase") not in TERMINAL:
                self.state.update(phase="cancelled", message="Загрузка прервана. Можно продолжить.", cancelling=False)
                self.state.pop('wait', None)
                self.state.pop('retry_at', None)
            self.current = latest["parameters"]
            self.history = latest.get('history', [])
            self.restore_image_result()
            if persist_restored:
                self.persist()

    def restore_image_result(self):
        from .recovery import image_issue, images_only_partial, read_inventory, requested_gaps_settled, summary
        if (self.state.get('phase') != 'partial' or self.state.get('request_limit_reached')
                or not image_issue(self.state.get('message') or '')):
            return
        folder = self.output / self.current['archive']
        try:
            report = json.loads((folder / 'export-report.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if not images_only_partial(report):
            return
        recovery = summary(read_inventory(folder))
        if recovery.get('available'):
            self.state['recovery'] = recovery
            if requested_gaps_settled(report, recovery):
                self.state.update(phase='complete', message='Проверка изображений завершена.')


    def move(self, value):
        from .relocation import target_path, relocate
        with self.lock:
            if self.closing_for_work or (self.thread and self.thread.is_alive()) or self.materials.running or self.materials.queue or self.formatting:
                raise ExportError("Перенос доступен после завершения загрузки.")
            if self.move_thread and self.move_thread.is_alive():
                raise ExportError("Перенос уже выполняется.")
            target = target_path(self.output, value)
            source = self.output
            self.relocation = {"phase": "copying", "source": str(source), "target": str(target), "completed": 0, "total": 0}
            def update(**values):
                with self.lock:
                    self.relocation.update(values)
            def switch(folder):
                with self.lock:
                    self.output, self.tasks = folder, folder / ".jobs"
            def worker():
                try:
                    # A card count reads the old tree; let it finish before the copy, so the old files can be removed.
                    for thread in list(self.gaps_pending.values()):
                        thread.join(60)
                    warning = relocate(source, target, switch, update)
                    update(phase="complete", message=warning or "Перенесено")
                except (ExportError, OSError) as exc:
                    update(phase="error", message=str(exc))
            self.move_thread = threading.Thread(target=worker, daemon=True)
            self.move_thread.start()
            return dict(self.relocation)

    def task_path(self, slug):
        import re
        if not isinstance(slug, str) or not re.fullmatch(ARCHIVE_PATTERN, slug):
            raise ExportError("Некорректный архив.")
        return self.tasks / (slug + ".json")

    def delete_archive(self, slug, token):
        from .deletion import remove_files

        with self.lock:
            task = self.task_path(slug)
            folder = self.output / slug
            if self.closing_for_work or self.archive_busy(slug):
                raise ExportError('Дождитесь завершения работы с архивом.')
            materials = self.materials
            material_ids = {key for key, state in materials.states.items() if state['_identity'][0] == slug}
            if materials.current in material_ids or any(key in material_ids for key, _ in materials.queue):
                raise ExportError('В очереди есть материалы этого архива. Завершите или отмените докачку.')
            try:
                if self.deletion_target(slug)['token'] != token:
                    raise ExportError('Архив изменился. Закройте окно и подтвердите удаление заново.')
                remove_files(folder, task)
            except OSError as exc:
                if task.with_suffix('.deleting').is_dir():
                    self.forget_archive(slug, folder, material_ids)
                    raise ExportError('Часть файлов осталась на диске. Проверьте права на папку, закройте открытые файлы и повторите удаление.') from exc
                raise ExportError('Не удалось удалить архив. Проверьте доступ к папке и закройте открытые файлы.') from exc
            self.forget_archive(slug, folder, material_ids)
        return {'deleted': slug}

    def deletion_target(self, slug):
        from .deletion import deletion_target
        with self.lock:
            task = self.task_path(slug)
            try:
                return deletion_target(self.output / slug, task)
            except OSError as exc:
                raise ExportError('Не удалось прочитать папку архива.') from exc

    def forget_archive(self, slug, folder, material_ids):
        if (self.current or {}).get('archive') == slug or self.state.get('slug') == slug:
            self.state, self.current, self.history = {'phase': 'idle'}, None, []
            self.recovery_before = self.contact_cookie = None
            self.contact_receipts.clear()
        self.gaps_cache.pop(slug, None)
        self.gaps_started.pop(slug, None)
        self.gaps_pending.pop(slug, None)
        with self.preparation_lock:
            self.preparations.pop(slug, None)
        with self.search_library.lock:
            cached = self.search_library.indexes.pop(folder, None)
            if cached:
                cached.db.close()
        with self.statistics_cache.lock:
            self.statistics_cache.records.pop(str(folder), None)
        for key in material_ids:
            self.materials.states.pop(key, None)

    def persist(self):
        if self.current:
            from .storage import atomic_write, dumps
            from .exporter import now
            try:
                atomic_write(self.task_path(self.current["archive"]), dumps({
                    "parameters": self.current, "state": self.state, "history": self.history[-10:], "updated_at": now()}))
            except OSError as exc:
                if self.state.get("phase") == "error" and exc.errno == errno.ENOSPC:
                    return
                raise
            self.persisted_clock = time.monotonic()

    def profile_result(self, slug, report, recovery):
        """Keep the library and its persisted job card in sync with the offline report."""
        from .storage import atomic_write, dumps
        from .personal import PROFILE_ISSUE
        with self.lock:
            active = self.current and self.current.get('archive') == slug
            if active:
                state = self.state
            else:
                path = self.task_path(slug)
                if not path.is_file():
                    return
                record = json.loads(path.read_text(encoding='utf-8'))
                state = record['state']
            if state.get('phase') not in ('complete', 'partial') or state.get('request_limit_reached'):
                return
            if state['phase'] == 'partial' and not (state.get('finished_with_skips') or
                    state.get('profile_result') or state.get('message') == PROFILE_ISSUE):
                return
            stop = (report.get('personal') or {}).get('interruption') or {}
            state.update(profile_result=True, phase=report['status'], finished_with_skips=report.get('finished_with_skips', False),
                         recovery=recovery, message=stop.get('message') or next(iter(report.get('issues', [])), '')
                         if report['status'] == 'partial' and not report.get('finished_with_skips') else '')
            if active:
                self.persist()
            else:
                atomic_write(path, dumps(record))

    def legacy_parameters(self, slug):
        self.task_path(slug)
        report = json.loads((self.output / slug / "export-report.json").read_text(encoding="utf-8"))
        scope = report.get("sync", {}).get("scope", {})
        identity = report.get('source') or {}
        return {"username": identity.get('login_username') or report["username"], "archive": slug,
                "journal": report['username'], "source_type": identity.get('type', 'own'),
                "mode": "latest" if report.get("entry_limit") else scope.get("mode", "full"),
                "entry_limit": report.get("entry_limit"), "date_from": scope.get("start"),
                "date_to": scope.get("end"), "urls": scope.get("urls", []),
                "include_comments": report.get("comments_requested", True),
                "images": bool(report.get("images_requested")), "videos": bool(report.get("videos_requested")), "delay": 3,
                "max_requests": report.get("request_limit", 50 if report.get("entry_limit") else None)}

    @property
    def closing_for_work(self):
        return self.stopping or time.monotonic() < self.restart_until

    def archive_busy(self, slug):
        """Called with lock held; a completed task file never blocks new work."""
        if self.relocation['phase'] == 'copying':
            return 'перенос архивов'
        if self.thread and self.thread.is_alive():
            active = (self.current or {}).get('archive') or self.state.get('slug')
            if active is None or active == slug:
                return 'идёт выгрузка этого архива'
        if slug in self.formatting:
            return 'обновляются страницы этого архива'
        return None

    def prepare_format(self, slug):
        """Return immediately; a separate status endpoint stays responsive during rendering."""
        self.task_path(slug)
        folder = self.output / slug
        path = folder / 'export-report.json'
        with self.lock, self.preparation_lock:
            if self.preparations.get(slug, {}).get('phase') == 'preparing':
                return dict(self.preparations[slug])
            if self.closing_for_work or self.archive_busy(slug) or self.materials.running:
                return None
            if not path.is_file() or not (folder / 'archive.sqlite3').is_file():
                return None
            saved_report = json.loads(path.read_text(encoding='utf-8'))
            if saved_report.get('format_version') == ARCHIVE_FORMAT_VERSION and saved_report.get('calendar_version') == 2 and saved_report.get('gallery_version') == 4:
                return None
            self.preparations[slug] = {'events': [], 'started_at': time.time(), 'phase': 'preparing', 'message': 'Чтение архива', 'completed': 0, 'total': 0}
            self.formatting.add(slug)
            def update(**values):
                with self.preparation_lock:
                    record_activity(self.preparations[slug], {'activity': {'kind': 'step', 'message': values.get('message','')}})
                    self.preparations[slug].update({k: v for k, v in values.items() if k != 'phase'})
            def worker():
                try:
                    self.refresh_format(slug, progress=update, reserved=True)
                    state = {'phase': 'complete'}
                except Exception:
                    state = {'phase': 'error', 'message': 'Не удалось подготовить архив. Проверьте папку и свободное место.'}
                with self.preparation_lock:
                    self.preparations[slug].update(state)
            thread = threading.Thread(target=worker, daemon=True)
            self.preparation_threads = [t for t in self.preparation_threads if t.is_alive()]
            self.preparation_threads.append(thread)
            thread.start()
            return dict(self.preparations[slug])

    def preparation(self, slug):
        self.task_path(slug)
        with self.preparation_lock:
            return dict(self.preparations.get(slug, {'phase': 'complete'}))

    def refresh_format(self, slug, progress=None, *, reserved=False):
        """Rebuild derived pages on first opening an older archive, without network access."""
        self.task_path(slug)
        folder = self.output / slug
        with self.lock:
            if not reserved and (self.archive_busy(slug) or self.materials.running):
                return
            self.formatting.add(slug)
        # Never hold the application lock while rendering: status, cancel and the
        # queue must remain responsive. The archive has its own writer lock.
        try:
            path = folder / "export-report.json"
            if not path.is_file() or not (folder / "archive.sqlite3").is_file():
                return
            report = json.loads(path.read_text(encoding="utf-8"))
            if report.get("format_version") == ARCHIVE_FORMAT_VERSION and report.get("calendar_version") == 2 and report.get("gallery_version") == 4:
                return
            from .storage import Store
            from .render import build_archive
            store = Store(folder)
            try:
                build_archive(store, report, images=False, progress=progress)
            finally:
                store.close()
        finally:
            with self.lock:
                self.formatting.discard(slug)

    def snapshot(self):
        with self.lock:
            self.tick_activity()
            if (self.recovery_before is not None and time.monotonic() - self.recovery_time >= 5
                    and not (self.recovery_thread and self.recovery_thread.is_alive())):
                self.recovery_thread = threading.Thread(target=self.refresh_recovery, daemon=True)
                self.recovery_thread.start()
            state = dict(self.state)
            if state.get('phase') != 'idle':
                state.update(server_time=time.time(), worker_alive=bool(self.thread and self.thread.is_alive()))
            if self.current:
                state['contact_ready'] = bool(self.contact_cookie)
                state['contact_question'] = has_contact_question(self.current.get('username'))
                state["parameters"] = {key: self.current[key] for key in self.PARAMS if key in self.current}
                active = next((item for item in reversed(list(self.materials.states.values()))
                               if item['_identity'][0] == self.current['archive'] and item['_identity'][2] == 'browser_images'
                               and item.get('_main_job') == self.state.get('job_id')), None)
                if active and not (self.thread and self.thread.is_alive()):
                    state['material_task'] = self.materials.status(active['id'])
            return state

    def tick_activity(self):
        now = time.monotonic()
        if self.state.get('phase') not in TERMINAL:
            key = 'waiting_seconds' if self.state.get('phase') in ('waiting', 'browser_login') else 'working_seconds'
            self.state[key] = self.state.get(key, 0) + max(0, now - self.activity_clock)
        self.activity_clock = now

    def recovery_plan(self, slug, whole=False):
        from .recovery import read_inventory, summary
        path = self.task_path(slug)
        folder = (self.output / slug).resolve()
        if not folder.is_relative_to(self.output.resolve()):
            raise ExportError('Нет доступа к архиву.')
        inventory = read_inventory(folder, whole=whole)
        result = summary(inventory)
        if whole and result.get('available'):
            result['confirmed'] = (inventory or {}).get('confirmed') or {}
        try:
            result['attempts'] = json.loads(path.read_text(encoding='utf-8')).get('history', [])[-5:]
        except (OSError, ValueError):
            result['attempts'] = []
        return result

    def refresh_recovery(self, force=False):
        if not force and (self.recovery_before is None or time.monotonic() - self.recovery_time < 5):
            return
        if not self.recovery_lock.acquire(blocking=force):
            return
        try:
            from .recovery import read_inventory, summary
            with self.lock:
                if not self.current:
                    return
                job_id, slug, before = self.state.get('job_id'), self.current['archive'], self.recovery_before
                folder = self.output / slug
            current = read_inventory(folder)
            result = summary(current, before)
            with self.lock:
                if self.state.get('job_id') == job_id:
                    self.state['recovery'] = result
                    self.recovery_time = time.monotonic()
        finally:
            self.recovery_lock.release()

    def progress(self, **values):
        with self.lock:
            self.tick_activity()
            previous = self.state.get("phase")
            record_activity(self.state, values)
            event = values.pop('activity', None)
            if event:
                self.state['last_activity'] = event
                if event['kind'] == 'success':
                    self.state['last_success_at'] = event['at']
                if event['kind'] in ('response', 'success', 'redirect') or (event['kind'] == 'failure' and event.get('http_status')):
                    self.state['last_response_at'] = event['at']
                if event['kind'] == 'request':
                    self.state['request'] = event
                    if previous in ('waiting', 'retrying'):
                        values.update(phase='loading', message='Запрос отправлен. Получаем данные…')
            if "phase" in values and values["phase"] != previous:
                for key in ("completed", "total", "retry_at", "wait"):
                    self.state.pop(key, None)
            # Reports may be large; the archive retains the complete report separately.
            report = values.pop("report", None)
            if any(values.get(key, 0) > self.state.get(key, 0) for key in ('entries', 'comments')):
                self.state['last_saved_at'] = time.time()
            self.state.update(values)
            self.state['last_progress_at'] = time.time()
            if report:
                self.state.update(request_limit_reached=bool(report.get("request_limit_reached")))
            if self.state.get("phase") != previous or self.state.get("phase") in TERMINAL or time.monotonic() - self.persisted_clock >= 2:
                self.persist()

    def start(self, data, demo=False):
        with self.lock:
            if self.relocation["phase"] == "copying":
                raise ExportError("Дождитесь завершения переноса архивов.")
            if self.closing_for_work:
                raise ExportError("Приложение завершается. Откройте новую версию.")
            if self.thread and self.thread.is_alive():
                raise ExportError("Другая загрузка ещё выполняется.")
            if self.materials.running:
                raise ExportError('Сейчас сохраняется материал из записи. Дождитесь завершения или отмените его загрузку.')
            resuming = bool(data.get('resume')) and not demo
            if not demo:
                if data.get("resume"):
                    try:
                        task = self.task_path(data["resume"])
                        if task.exists():
                            record = json.loads(task.read_text(encoding="utf-8"))
                        else:
                            record = {"parameters": self.legacy_parameters(data["resume"]), "state": {"phase": "partial"}}
                    except (OSError, ValueError):
                        raise ExportError("Сохранённая задача не найдена.") from None
                    if record["state"].get("phase") == "complete":
                        raise ExportError("Загрузка завершена. Выберите «Обновить».")
                    overrides = {key: data[key] for key in ("max_requests", "delay", "defer_activitystreams", "browser_login") if key in data}
                    data = {**record["parameters"], **overrides, "password": data.get("password")}
                else:
                    data = dict(data)
                if data.get('source_type') == 'public':
                    data.update(username=data.get('journal') or data.get('username'), password='')
                if not isinstance(data.get("username"), str):
                    raise ExportError("Введите имя пользователя.")
                data["username"] = username(data["username"])
                identity = source(data['username'], data.get('journal'), data.get('source_type'))
                base = archive_base(identity)
                if data.get('include_comments') is None:
                    data['include_comments'] = True
                if type(data['include_comments']) is not bool:
                    raise ExportError('Некорректная настройка комментариев.')
                data.update(journal=identity['username'], source_type=identity['type'])
                data['browser_login'] = identity['type'] != 'public' and data.get('browser_login') is True
                if data['browser_login']:
                    data['password'] = ''
                elif identity["type"] != "public" and (not isinstance(data.get("password"), str) or not 0 < len(data["password"]) <= 1024):
                    raise ExportError("Введите пароль ЖЖ.")
                delay = data.get("delay", 3)
                if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not math.isfinite(delay) or not 1 <= delay <= 60:
                    raise ExportError("Пауза должна быть от 1 до 60 секунд.")
                if not isinstance(data.get("images", False), bool):
                    raise ExportError("Некорректная настройка изображений.")
                data["entry_limit"] = validate_entry_limit(data.get("entry_limit"))
                default_limit = 50 if data["entry_limit"] is not None else None
                data["max_requests"] = RequestBudget(data.get("max_requests", default_limit)).limit
                if not resuming and data["entry_limit"] is not None and data["max_requests"] is None:
                    raise ExportError("Для теста задайте лимит запросов.")
                if data["entry_limit"] is None:
                    data["mode"] = data.get("mode") or "full"
                    scope = validate_scope(data["journal"], data["mode"], data.get("date_from"), data.get("date_to"), data.get("urls"))
                    data.update(mode=scope.mode, date_from=scope.start, date_to=scope.end, urls=list(scope.urls))
                    data["archive"] = target_slug(base, data.get("archive"))
                    data["sync_scope"] = scope.data()
                else:
                    data["mode"] = "latest"
                    data["archive"] = archive_slug(base, data["entry_limit"])
                if data.get("defer_activitystreams") is None:
                    data["defer_activitystreams"] = False
                for key in ("account", "messages", "defer_activitystreams", "memories"):
                    data.setdefault(key, False)
                    if not isinstance(data[key], bool):
                        raise ExportError("Некорректная настройка личных данных.")
                if data['source_type'] != 'own':
                    data['account'] = data['messages'] = data['memories'] = False
                data.setdefault("videos", False)
                if not isinstance(data["videos"], bool):
                    raise ExportError("Некорректная настройка видео.")
                data.setdefault("images", False)
                data.setdefault("delay", 3)
            self.cancel = threading.Event()
            self.browser_confirmation = threading.Event()
            self.browser_failure = None
            slug = "_demo" if demo else data["archive"]
            if self.task_path(slug).with_suffix('.deleting').exists():
                raise ExportError('Сначала завершите удаление прежнего архива.')
            if slug in self.formatting:
                raise ExportError('Обновляются страницы этого архива. Дождитесь завершения.')
            self.recovery_before = None
            self.recovery_time = 0
            self.history = []
            if not demo:
                try:
                    self.history = json.loads(self.task_path(slug).read_text(encoding='utf-8')).get('history', [])
                except (OSError, ValueError):
                    pass
            data['_resuming'] = resuming
            self.state = {"phase": "render" if demo else "preparing", "message": "Подготовка архива…", "entries": 0, "comments": 0,
                          "username": "example_journal" if demo else data["journal"], "slug": slug, "cancelling": False, "job_id": secrets.token_hex(8),
                          "operation": "resume" if resuming else "export"}
            self.activity_clock = time.monotonic()
            self.state.update(started_at=time.time(), app_version=__version__, working_seconds=0, waiting_seconds=0)
            self.current = None if demo else {key: data.get(key) for key in self.PARAMS}
            # The card's count after this job must not wait for the recount pause.
            self.gaps_started.pop(slug, None)
            self.contact_cookie = None
            self.contact_receipts = {}
            if not demo:
                self.state.update(requests_used=0, request_limit=data["max_requests"], entry_limit=data["entry_limit"])
                if (self.output / slug / "index.html").is_file():
                    self.state["archive_url"] = f"/archive/{slug}/index.html"
                self.persist()
            self.thread = threading.Thread(target=self.run, args=(data, demo), daemon=True)
            self.thread.start()
            return self.snapshot()

    def confirm_browser(self, job_id):
        with self.lock:
            if (not isinstance(job_id, str) or job_id != self.state.get('job_id')
                    or self.state.get('phase') != 'browser_login' or self.cancel.is_set()
                    or not self.thread or not self.thread.is_alive()):
                raise ExportError('Этот запрос входа уже завершён.')
            self.browser_confirmation.set()
            return self.snapshot()

    def wait_for_browser(self, account, *, force=False):
        from .browser_bridge import BrowserFailure, BrowserLoginRequired
        if self.browser_failure:
            raise BrowserFailure(self.browser_failure)
        browser = self.sessions.browser_for(account)
        if not force and browser.ready(account):
            return
        while True:
            if self.cancel.is_set():
                raise Cancelled('Загрузка остановлена.')
            self.browser_confirmation.clear()
            try:
                browser.open_login(account)
            except BrowserFailure as exc:
                self.browser_failure = exc.reason
                raise
            self.progress(phase='browser_login', message='Проверьте вход в открытом окне ЖЖ и нажмите «Продолжить».')
            while not self.browser_confirmation.wait(.2):
                if self.cancel.is_set():
                    raise Cancelled('Загрузка остановлена.')
            if self.cancel.is_set():
                raise Cancelled('Загрузка остановлена.')
            try:
                browser.confirm(account)
                break
            except BrowserLoginRequired:
                continue  # A closed browser needs a fresh login, not an automatic retry.
        self.progress(phase='preparing', message='Продолжаем загрузку…')

    def remember_session(self, client):
        if client.source['type'] == 'public':
            return
        self.sessions.remember(client)
        with self.lock:
            if self.current and client.account == self.current['username'] and client.source['access']['status'] == 'verified':
                self.contact_cookie = client.session.cookies.copy() if getattr(client, 'web', None) and client.session.cookies else client._cookie
        # Only the main export waits for a confirmation in its own task card.
        # Explicit material/profile downloads keep their existing queue controls.
        account = client.account
        client.request_browser = lambda **kwargs: self.wait_for_browser(account, **kwargs)

    def message_author(self, data):
        from uuid import UUID
        body = data.get('body')
        if not isinstance(body, str) or not body.strip() or len(body) > 3000:
            raise ExportError('Введите от 1 до 3000 символов.')
        try:
            body.encode('utf-8')
            token = str(UUID(str(data.get('token'))))
        except ValueError:
            raise ExportError('Некорректный текст или идентификатор сообщения.') from None
        with self.lock:
            if not self.current or self.stopping or self.state.get('job_id') != data.get('job_id'):
                raise ExportError('Аккаунт или задача изменились. Откройте форму заново.')
            if not self.contact_cookie:
                raise ExportError('Для отправки нужен действующий вход в ЖЖ.')
            account, cookie, receipts = self.current['username'], self.contact_cookie, self.contact_receipts
            if token in receipts:
                return receipts[token]
            receipts[token] = {'status': 'sending', 'message': 'Отправка уже выполняется.'}
        try:
            result = send_message(account, cookie, body)
        except Exception:
            result = {'status': 'unknown', 'message': 'Проверьте папку «Отправленные» в ЖЖ.'}
        with self.lock:
            receipts[token] = result
        return result

    def prepare_browser(self, data):
        from .storage import Store
        from .media import authenticated_image_host, image_url
        from .gaps import closed
        if data.get('source_type') == 'public' or not data.get('images') or not data.get('_resuming'):
            return
        if not (self.output / data['archive'] / 'archive.sqlite3').is_file():
            return  # A previous run may have stopped before creating the archive.
        store = Store.reader(self.output / data['archive'])
        try:
            mapping = store.get('media', {})
            errors = [error for url, error in store.get('media_errors', {}).items()
                      if not mapping.get(url) and not closed(error) and authenticated_image_host(image_url(url))
                      and (error.get('reason') in ('web_login', 'redirects', 'browser_login', 'browser_redirect', 'browser_closed',
                                                   'browser_disconnected', 'browser_unresponsive')
                           or (error.get('http_status') in (401, 403) and error.get('session_type') != 'browser'))]
        finally:
            store.close()
        if errors:
            from .browser_bridge import BrowserFailure
            try:
                self.wait_for_browser(data['username'], force=any(e.get('session_type') == 'browser' for e in errors))
            except BrowserFailure as exc:
                self.progress(phase='preparing', message=f'{exc} Продолжаем загрузку по HTTP.')

    def run(self, data, demo):
        slug = "_demo" if demo else data["archive"]
        discard = False
        try:
            if demo:
                report = create_demo(self.output / slug, progress=self.progress)
            else:
                def session_ready(client):
                    self.remember_session(client)
                    if data.get('_resuming'):
                        from .recovery import read_inventory, summary
                        self.progress(message='Подсчитываем сохранённые пропуски…')
                        before = read_inventory(self.output / slug, cancel=self.cancel, progress=self.progress)
                        with self.lock:
                            self.recovery_before = before
                        self.progress(recovery=summary(before, before), **(before['counts'] if before else {}))
                    if not data.get('browser_login'):
                        self.prepare_browser(data)
                options = {}
                if data.get('browser_login'):
                    self.wait_for_browser(data['username'])
                    options['browser_reader'] = self.sessions.browser_for(data['username'])
                password = data.pop("password")
                if data.get("sync_scope"):
                    scope = data["sync_scope"]
                    report = sync(data["username"], password, self.output, journal=data['journal'], source_type=data['source_type'], include_comments=data['include_comments'], defer_activitystreams=data['defer_activitystreams'], images=data["images"], videos=data.get("videos", False),
                                  delay=data["delay"], cancel=self.cancel, progress=self.progress,
                                  max_requests=data["max_requests"], mode=scope["mode"], start=scope["start"],
                                  end=scope["end"], urls=scope["urls"], archive=slug, account=data.get("account", False), messages=data.get("messages", False),
                                  memories=data.get("memories", False), session_ready=session_ready, resume=bool(data.get('_resuming')), **options)
                else:
                    report = export(data["username"], password, self.output, journal=data['journal'], source_type=data['source_type'], include_comments=data['include_comments'], defer_activitystreams=data['defer_activitystreams'], images=data["images"], videos=data.get("videos", False),
                                    delay=data["delay"], cancel=self.cancel, progress=self.progress,
                                    entry_limit=data["entry_limit"], max_requests=data["max_requests"], account=data.get("account", False), messages=data.get("messages", False),
                                    memories=data.get("memories", False), session_ready=session_ready, **options)
                password = ""
            message = "Лимит запросов" if report.get("request_limit_reached") else ""
            if report["status"] not in ("complete", "demo") and not report.get("finished_with_skips") and not message:
                message = next(iter(report.get("issues", [])), "Загрузка не завершена.")
            self.progress(phase=report["status"], finished_with_skips=bool(report.get("finished_with_skips")), entries=report["entries_saved"], comments=report["comments_saved"],
                          requests_used=report.get("requests_used", 0), request_limit=report.get("request_limit"),
                          request_limit_reached=bool(report.get("request_limit_reached")), cancelling=False,
                          message=message, archive_url=f"/archive/{slug}/index.html")
        except AccountChanged as exc:
            self.progress(phase="error", message=str(exc), cancelling=False)
        except Cancelled:
            self.progress(phase="cancelled", message="Загрузка остановлена.", cancelling=False)
        except JournalNotFound as exc:
            self.progress(phase="error", message=str(exc), cancelling=False)
            # Nothing was read: a mistyped name must not stay in the library as an archive to resume.
            discard = not (self.output / slug).exists()
        except ExportError as exc:
            self.progress(phase="error", message=str(exc), cancelling=False)
        except (sqlite3.Error, OSError, MemoryError) as exc:
            detail = str(exc)
            if isinstance(exc, MemoryError):
                message = "Недостаточно оперативной памяти для сборки архива."
            elif isinstance(exc, sqlite3.Error) and "locked" in detail.lower():
                message = "База архива занята. Закройте другие программы, работающие с этой базой, и продолжите загрузку."
            elif getattr(exc, "errno", None) == errno.ENOSPC or "database or disk is full" in detail.lower():
                message = "На диске архива закончилось место. Освободите место и продолжите загрузку."
            else:
                message = "Не удалось записать или прочитать файлы архива."
            self.progress(phase="error", message=message, error_detail=detail[:500], cancelling=False)
        except Exception as exc:
            self.progress(phase="error", message=f"Не удалось завершить загрузку ({type(exc).__name__}).", cancelling=False)
        finally:
            data.clear()
            if not demo and not self.cancel.is_set() and self.state.get("phase") != "error":
                self.refresh_recovery(force=True)
            with self.lock:
                if not demo and self.state.get('phase') in TERMINAL:
                    from .exporter import now
                    self.history.append({'job_id': self.state.get('job_id'), 'finished_at': now(), 'status': self.state.get('phase'),
                                         'operation': self.state.get('operation'), 'message': self.state.get('message'),
                                         'entries': self.state.get('entries', 0), 'comments': self.state.get('comments', 0),
                                         'recovery': self.state.get('recovery'), 'requests_used': self.state.get('requests_used', 0)})
                    self.history = self.history[-10:]
                self.recovery_before = None
                self.persist()
                if discard:
                    self.task_path(slug).unlink(missing_ok=True)

    def archives(self):
        found = {}
        for path in sorted(self.output.glob("*/export-report.json")):
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
                slug = path.parent.name
                if not (path.parent / "index.html").is_file():
                    continue
                found[slug] = {key: report.get(key) for key in ("username", "status", "finished_with_skips", "entries_saved", "comments_saved", "created_at", "entry_limit", "requests_used", "request_limit", "images_saved")}
                videos = report.get("videos") if isinstance(report.get("videos"), dict) else {}
                memories = report.get("memories") if isinstance(report.get("memories"), dict) else {}
                found[slug].update(videos_saved=videos.get("saved") or 0, memories_saved=(memories.get("total") or 0) + (memories.get("removed") or 0),
                                   **self.card_gaps(slug, path.parent))
                found[slug].update(slug=slug, url=f"/archive/{slug}/index.html", report_url=f"/archive/{slug}/report.html",
                                  zip_url=f"/download/{slug}.zip", json_url=f"/download/{slug}.json",
                                  activitystreams_url=f"/download/{slug}.activitystreams.json", resumable=False)
                if slug != "_demo":
                    found[slug].update(parameters=self.legacy_parameters(slug), resumable=report.get("status") not in ("complete", "demo"))
                    # Resume defaults are usable for a future run, but aren't evidence of
                    # the settings used by an old archive whose task file is missing.
                    known = [key for key, field in (("images", "images_requested"), ("videos", "videos_requested"),
                             ("max_requests", "request_limit")) if field in report]
                    scope = report.get("sync", {}).get("scope", {})
                    if report.get("entry_limit") or scope.get("mode"):
                        known.append("mode")
                    known.extend(key for key, field in (("date_from", "start"), ("date_to", "end"), ("urls", "urls")) if field in scope)
                    found[slug]["parameters_known"] = known
            except (OSError, ValueError, KeyError, TypeError, ExportError):
                continue
        for file in self.tasks.glob("*.json"):
            try:
                record = json.loads(file.read_text(encoding="utf-8"))
                params, state = {key: value for key, value in record["parameters"].items() if key in self.PARAMS}, record["state"]
                slug = params["archive"]
                self.task_path(slug)
                row = found.setdefault(slug, {"slug": slug, "username": params.get('journal') or params["username"], "entries_saved": 0,
                                               "comments_saved": 0, "entry_limit": params["entry_limit"]})
                row.update(parameters=params, parameters_known=list(params), finished_with_skips=bool(state.get("finished_with_skips") and state["phase"] == "partial"), status=state["phase"], created_at=row.get("created_at") or record["updated_at"],
                           resumable=state["phase"] != "complete", message=state.get("message", ""))
            except (OSError, ValueError, KeyError, TypeError, ExportError):
                continue
        for staged in self.tasks.glob('*.deleting'):
            if staged.is_dir() and not staged.is_symlink():
                try:
                    self.task_path(staged.stem)
                except ExportError:
                    continue
                found[staged.stem] = {'slug': staged.stem, 'username': staged.stem, 'deletion_pending': True}
        return {"output": str(self.output), "relocation": dict(self.relocation), "archives": sorted(found.values(), key=lambda row: row.get("created_at") or "", reverse=True)}

    def card_gaps(self, slug, folder):
        """Whole-archive gaps for the library card: what LJ did not give after the last repeat, and what can still be fetched.

        The last report only covers the entries of the last run, so a period update would hide older gaps.
        Counted from the archive database in the background and kept until the database changes; until a count is
        ready the card gets the previous one (or none) and gaps_pending. Not counted for the archive being downloaded
        right now: its card is replaced by the job."""
        try:
            stamp = tuple((f.stat().st_mtime_ns, f.stat().st_size) if f.exists() else None for f in (folder / "archive.sqlite3", folder / "archive.sqlite3-wal"))
        except OSError:
            return {}
        with self.lock:
            running = bool(self.current) and self.current.get("archive") == slug and self.state.get("phase") not in TERMINAL
            cached = self.gaps_cache.get(slug)
            if cached and (cached[0] == stamp or running):
                return cached[1]
            if running or stamp[0] is None:
                return {}
            if self.relocation.get("phase") == "copying":
                return cached[1] if cached else {}
            # An archive written to all the time (image recovery, downloads from its pages) is recounted at most
            # every GAPS_RECOUNT seconds; meanwhile the card keeps the previous count without asking again.
            if cached and slug not in self.gaps_pending and time.monotonic() - self.gaps_started.get(slug, -math.inf) < GAPS_RECOUNT:
                return cached[1]
            if slug not in self.gaps_pending:
                self.gaps_started[slug] = time.monotonic()
                thread = threading.Thread(target=self.count_gaps, args=(slug, folder, stamp), daemon=True, name="card-gaps-" + slug)
                self.gaps_pending[slug] = thread
                thread.start()
        return {**(cached[1] if cached else {}), "gaps_pending": True}

    def count_gaps(self, slug, folder, stamp):
        value = {}
        try:
            from .recovery import read_inventory, summary
            inventory = read_inventory(folder, whole=True)
            rows = {row["key"]: row for row in (summary(inventory).get("rows") or [])}
            value = {"unavailable_discussions": rows.get("discussions", {}).get("unavailable", 0),
                     "unavailable_images": rows.get("images", {}).get("unavailable", 0),
                     # Checked through the browser with the user's login: LJ answered that the file is gone or closed.
                     # Not a gap to fetch again, but also not in the archive.
                     "removed_images": sum(((inventory or {}).get("confirmed") or {}).values()),
                     "open_gaps": sum(row.get("remaining", 0) for row in rows.values())}
        except Exception:
            # A card without counts is better than a count retried on every poll; the next database change retries it.
            import traceback
            traceback.print_exc()
        finally:
            with self.lock:
                if self.gaps_pending.get(slug) is threading.current_thread():
                    self.gaps_cache[slug] = (stamp, value)
                    self.gaps_pending.pop(slug, None)

    def diagnostics(self, slug):
        from .diagnostics import build_diagnostics
        path = self.task_path(slug)
        folder = (self.output / slug).resolve()
        if not folder.is_relative_to(self.output.resolve()):
            raise ExportError('Нет доступа к архиву.')
        state = self.snapshot()
        if state.get('slug') == slug:
            params = state.get('parameters', {})
        else:
            try:
                record = json.loads(path.read_text(encoding='utf-8'))
                state, params = record['state'], record['parameters']
                state = {**state, 'worker_alive': False, 'server_time': time.time()}
            except (OSError, ValueError, KeyError):
                state, params = {}, {}
        return build_diagnostics(folder, state, params)

    def statistics(self, slug):
        self.task_path(slug)
        folder = (self.output / slug).resolve()
        if not folder.is_relative_to(self.output.resolve()):
            raise ExportError('Нет доступа к архиву.')
        state = self.snapshot()
        return self.statistics_cache.get(folder, active=state.get('slug') == slug and state.get('phase') not in TERMINAL)


def make_server(output: Path, port=8787):
    jobs = Jobs(output)
    token = secrets.token_urlsafe(32)
    instance_id = secrets.token_hex(16)
    app_version = __version__
    # Cookies are shared across ports on 127.0.0.1.
    session_cookie = "ljarchive_beta_session" if IS_BETA else "ljarchive_session"

    class Handler(BaseHTTPRequestHandler):
        server_version = "LJLocalArchive/" + app_version

        def log_message(self, *_):
            pass

        def host_ok(self):
            return self.headers.get("Host") in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

        def authorized(self):
            try:
                cookies = SimpleCookie(self.headers.get("Cookie", ""))
                value = cookies.get(session_cookie)
                return value is not None and secrets.compare_digest(value.value, token)
            except Exception:
                return False

        def response_headers(self, code, content_type, length, *, cookie=False, download=None, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-LJArchive-Version", app_version)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self'; frame-src https://music.yandex.ru; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            if cookie:
                self.send_header("Set-Cookie", f"{session_cookie}={token}; HttpOnly; SameSite=Strict; Path=/")
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="{download}"')
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def json(self, value, code=200):
            body = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.response_headers(code, "application/json; charset=utf-8", len(body))
            self.wfile.write(body)

        def file(self, path, cookie=False, download=None, archive=False):
            if not path.is_file():
                return self.json({"error": "Файл не найден."}, 404)
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if path.name == "activitystreams.json":
                mime = "application/activity+json"
            if path.suffix in (".html", ".css", ".js", ".json"):
                mime += "; charset=utf-8"
            from .video import VIDEO_SUFFIXES
            if path.suffix in VIDEO_SUFFIXES:
                import re
                size = path.stat().st_size
                start, end, code = 0, size - 1, 200
                headers = {'Accept-Ranges': 'bytes'}
                if self.headers.get('Range'):
                    match = re.fullmatch(r'bytes=(\d*)-(\d*)', self.headers['Range'])
                    if match and any(match.groups()):
                        if match[1]:
                            start = int(match[1]); end = min(int(match[2]), size - 1) if match[2] else size - 1
                        else:
                            start = max(0, size - int(match[2]))
                    else:
                        start = size
                    if start >= size or end < start:
                        self.response_headers(416, mime, 0, extra={'Content-Range': f'bytes */{size}'})
                        return
                    code = 206; headers['Content-Range'] = f'bytes {start}-{end}/{size}'
                remaining = max(0, end - start + 1)
                self.response_headers(code, mime, remaining, extra=headers)
                with path.open('rb') as stream:
                    stream.seek(start)
                    while remaining:
                        block = stream.read(min(65536, remaining))
                        if not block: break
                        try: self.wfile.write(block)
                        except (BrokenPipeError, ConnectionResetError): break
                        remaining -= len(block)
                return
            if archive and path.suffix == ".html":
                # App navigation belongs to the served page, not the portable archive.
                body = path.read_bytes().replace(b"<body>", b'<body data-library-url="/">', 1)
                self.response_headers(200, mime, len(body), cookie=cookie, download=download)
                self.wfile.write(body)
                return
            with path.open("rb") as stream:
                import os
                self.response_headers(200, mime, os.fstat(stream.fileno()).st_size, cookie=cookie, download=download)
                import shutil
                shutil.copyfileobj(stream, self.wfile)

        def do_GET(self):
            jobs = self.server.jobs
            if not self.host_ok():
                return self.json({"error": "Недопустимый Host."}, 403)
            path = unquote(urlsplit(self.path).path)
            if path == "/":
                from .render import ENV
                body = ENV.get_template("app.html").render(desktop_updates=bool(self.server.updater)).encode("utf-8")
                self.response_headers(200, "text/html; charset=utf-8", len(body), cookie=True)
                return self.wfile.write(body)
            if path == "/favicon.ico":
                return self.file(ROOT / "static" / "favicon.ico")
            if path == "/help":
                from .render import ENV
                body = ENV.get_template("help.html").render(app=True, user="", report={}, contact_active=bool(jobs.contact_cookie)).encode("utf-8")
                self.response_headers(200, "text/html; charset=utf-8", len(body), cookie=True)
                self.wfile.write(body)
                return
            if path == '/search':
                from .render import ENV
                body = ENV.get_template('search.html').render(app=True, report={}).encode()
                self.response_headers(200, 'text/html; charset=utf-8', len(body), cookie=True)
                self.wfile.write(body)
                return
            if not self.authorized():
                return self.json({"error": "Сначала откройте главную страницу приложения."}, 403)
            if path.startswith('/api/communities/'):
                try:
                    return self.json(jobs.community_lookups.status(path.rsplit('/', 1)[1]))
                except ExportError as exc:
                    return self.json({'error': str(exc)}, 404)
            if path == '/api/search':
                try:
                    params = {k:v[0] for k,v in parse_qs(urlsplit(self.path).query, max_num_fields=16).items()}
                    result = jobs.search_library.search(jobs.output, params, live=True)
                except (ValueError, OverflowError):
                    return self.json({'error': 'Некорректный запрос поиска.'}, 400)
                return self.json(result)
            if path == "/api/app":
                return self.json({"application": "journal-archive", "version": app_version,
                                  "instance_id": instance_id, "output": str(jobs.output),
                                  "stopping": jobs.stopping})
            if path == "/api/status":
                state = jobs.snapshot()
                if self.server.updater:
                    state['app_update'] = self.server.updater.snapshot()
                return self.json(state)
            if path == '/api/storage/status':
                return self.json({**jobs.relocation, 'output': str(jobs.output)})
            if path == '/api/storage/discover':
                from .library import discover
                return self.json(discover(self.server))
            if path == "/api/archives":
                return self.json(jobs.archives())
            if path.startswith('/api/diagnostics/'):
                try:
                    return self.json(jobs.diagnostics(path.removeprefix('/api/diagnostics/')))
                except ExportError as exc:
                    return self.json({'error': str(exc)}, 400)
            if path.startswith('/api/statistics/'):
                try:
                    from .live_statistics import public_statistics, discussion_statistics
                    parts = path.removeprefix('/api/statistics/').split('/')
                    if len(parts) > 2 or len(parts) == 2 and parts[1] != 'discussions':
                        raise ExportError('Некорректный адрес статистики.')
                    result = jobs.statistics(parts[0])
                    query = parse_qs(urlsplit(self.path).query)
                    data = result.pop('data')
                    if data is not None and query.get('version', [''])[0] != result['version']:
                        result['data'] = discussion_statistics(data) if len(parts) == 2 else public_statistics(data)
                    return self.json(result)
                except ExportError as exc:
                    return self.json({'error': str(exc)}, 400)
            if path.startswith('/api/materials/'):
                try:
                    slug = path.removeprefix('/api/materials/')
                    jobs.task_path(slug)
                    with jobs.lock:
                        items = [{**jobs.materials.status(state['id']), 'entry_id': state['_identity'][1],
                                  'kind': state['_identity'][2], 'value': state['_identity'][3]}
                                 for state in jobs.materials.states.values() if state['_identity'][0] == slug]
                    return self.json({'tasks': items})
                except ExportError as exc:
                    return self.json({'error': str(exc)}, 400)
            if path.startswith('/api/material/'):
                try: return self.json(jobs.materials.status(path.removeprefix('/api/material/')))
                except ExportError as exc: return self.json({'error': str(exc)}, 404)
            if path.startswith('/api/image-failures/'):
                from .storage import Store
                from .on_demand import image_failures
                import sqlite3
                try:
                    slug = path.removeprefix('/api/image-failures/')
                    jobs.task_path(slug)
                    folder = (jobs.output / slug).resolve()
                    if not folder.is_relative_to(jobs.output.resolve()):
                        raise ExportError('Нет доступа к архиву.')
                    store = Store.reader(folder)
                    try: result = image_failures(store)
                    finally: store.close()
                    with jobs.lock:
                        active = next((item for item in reversed(list(jobs.materials.states.values()))
                                       if item['_identity'][0] == slug and item['_identity'][2] == 'browser_images'), None)
                        task = jobs.materials.status(active['id']) if active else None
                    return self.json({'items': result, 'task': task})
                except (ExportError, OSError, sqlite3.Error) as exc:
                    return self.json({'error': str(exc) if isinstance(exc, ExportError) else 'Архив не найден.'}, 400)
            if path.startswith('/api/preparation/'):
                try:
                    return self.json(jobs.preparation(path.removeprefix('/api/preparation/')))
                except ExportError as exc:
                    return self.json({'error': str(exc)}, 400)
            if path.startswith("/api/timeline/"):
                slug = path.removeprefix("/api/timeline/")
                from .storage import Store
                from .progress import timeline
                import sqlite3
                try:
                    jobs.task_path(slug)
                    folder = (jobs.output / slug).resolve()
                    if not folder.is_relative_to(jobs.output):
                        return self.json({"error": "Нет доступа."}, 403)
                    store = Store.reader(folder)
                    try:
                        data = timeline(store, task=True)
                    finally:
                        store.close()
                    state = jobs.snapshot()
                    data["active"] = state.get("entry_id") if state.get("slug") == slug and state.get("phase") not in TERMINAL else None
                    return self.json(data)
                except (ExportError, OSError, sqlite3.Error):
                    return self.json({"entries": [], "gaps": [], "known": 0, "expected": 0, "ready": 0, "partial": 0})
            if path.startswith('/api/recovery/'):
                try:
                    # whole=1: the library card, all entries; without it: the resume plan of the saved task.
                    whole = parse_qs(urlsplit(self.path).query).get('whole') == ['1']
                    return self.json(jobs.recovery_plan(path.removeprefix('/api/recovery/'), whole=whole))
                except ExportError as exc:
                    return self.json({'error': str(exc)}, 400)
            if path.startswith("/static/"):
                target = (ROOT / "static" / path.removeprefix("/static/")).resolve()
                if not target.is_relative_to((ROOT / "static").resolve()):
                    return self.json({"error": "Нет доступа."}, 403)
                return self.file(target)
            if path.startswith("/archive/"):
                relative = Path(path.removeprefix("/archive/"))
                target = (jobs.output / relative).resolve()
                icon = relative.parts[1:] in {("assets", "favicon.svg"), ("assets", "favicon.ico")}
                if any(part.startswith(".") for part in relative.parts) or not target.is_relative_to(jobs.output) or (not icon and target.suffix not in {".html", ".css", ".js", ".json", ".jpg", ".png", ".gif", ".webp", ".avif", ".mp4", ".webm", ".ogv", ".mov", ".m4v"}):
                    return self.json({"error": "Нет доступа."}, 403)
                if not (jobs.output / relative.parts[0]).is_dir():
                    return self.json({"error": "Архив не найден."}, 404)
                if len(relative.parts) == 2 and target.name == 'search.html':
                    from .render import ENV
                    slug = relative.parts[0]
                    try:
                        jobs.task_path(slug)
                    except ExportError as exc:
                        return self.json({'error': str(exc)}, 400)
                    source_info = folder_source(jobs.output / slug)
                    report = {'source':source_info, 'defer_activitystreams':not (target.parent / 'data/activitystreams.json').is_file()}
                    body = ENV.get_template('search.html').render(user=(source_info or {}).get('username') or slug, report=report, archive_slug=slug, search_api=True).replace('<body>', '<body data-library-url="/">', 1).encode()
                    self.response_headers(200, 'text/html; charset=utf-8', len(body))
                    self.wfile.write(body)
                    return
                if relative.parts[1:] == ('assets', 'fulltext.js'):
                    return self.file(ROOT / 'static/fulltext.js')
                entry_page = (len(relative.parts) == 3 and relative.parts[1] == 'entries'
                              and target.stem.isdigit() and target.suffix == '.html')
                if (len(relative.parts) == 2 and target.suffix == '.html') or entry_page:
                    try:
                        preparation = jobs.prepare_format(relative.parts[0])
                        if preparation:
                            from .render import ENV
                            body = ENV.get_template('preparing.html').render(app=True, source=True,
                                user='', report={}, slug=relative.parts[0]).encode('utf-8')
                            self.response_headers(200, 'text/html; charset=utf-8', len(body))
                            self.wfile.write(body)
                            return
                    except (ExportError, OSError, ValueError):
                        return self.json({"error": "Не удалось обновить оформление архива. Проверьте папку и свободное место."}, 409)
                snapshot = jobs.snapshot()
                active = snapshot.get("slug") == relative.parts[0] and snapshot.get("phase") not in TERMINAL
                if relative.parts[0] != '_demo' and relative.parts[1:] in {
                    ('statistics.html',), ('discussions.html',), ('assets', 'statistics-data.js'),
                    ('assets', 'discussions-data.js'), ('data', 'statistics.json')}:
                    from .statistics import statistics
                    from .live_statistics import public_statistics, discussion_statistics
                    from .storage import dumps
                    from .render import ENV
                    try:
                        result = jobs.statistics(relative.parts[0])
                    except ExportError as exc:
                        return self.json({'error': str(exc)}, 400)
                    data = result['data'] or statistics({})
                    if target.name == 'statistics.json':
                        if result['data'] is None:
                            return self.json({'error': 'Статистика пересчитывается.'}, 503)
                        return self.json(data)
                    if target.suffix == '.js':
                        name = 'ARCHIVE_STATS' if target.name == 'statistics-data.js' else 'ARCHIVE_DISCUSSIONS'
                        payload = public_statistics(data) if name == 'ARCHIVE_STATS' else discussion_statistics(data)
                        body = ('window.' + name + '=' + dumps(payload).replace('<', '\\u003c') + ';').encode('utf-8')
                        mime = 'text/javascript'
                    else:
                        body = ENV.get_template(target.name).render(user=data.get('journal', {}).get('username') or relative.parts[0],
                            vocabulary_ready=(target.parent / 'vocabulary.html').is_file(),
                            report={'status': 'partial', 'created_at': data.get('generated_at', ''),
                                    'source': folder_source(jobs.output / relative.parts[0]),
                                    'defer_activitystreams': not (target.parent / 'data/activitystreams.json').is_file()}, stats=data).encode('utf-8')
                        body = body.replace(b'<body>', b'<body data-library-url="/">', 1)
                        mime = 'text/html'
                    self.response_headers(200, mime + '; charset=utf-8', len(body))
                    self.wfile.write(body)
                    return
                if len(relative.parts) == 3 and relative.parts[1] == 'assets' and relative.parts[2] in {'statistics.js', 'statistics-live.js', 'discussions.js'}:
                    return self.file(ROOT / 'static' / relative.parts[2])
                if len(relative.parts) == 3 and relative.parts[1] == "assets" and relative.parts[2] in {"archive.css", "typography.css", "archive.js", "theme.js", "common.js", "operation-log.js", "timeline.js", "calendar.js", "calendar.css", "material-actions.js", "gallery.js", "profile.js", "favicon.svg", "favicon.ico"}:
                    if active or not target.exists():
                        return self.file(ROOT / "static" / relative.parts[2])
                live_data = len(relative.parts) == 3 and relative.parts[1] == 'assets' and target.name in ('search-data.js', 'feed-data.js', 'calendar-data.js')
                live_feed = len(relative.parts) == 4 and relative.parts[1:3] == ('assets', 'posts') and target.stem.isdigit() and target.suffix == '.js'
                live_page = entry_page or (len(relative.parts) == 2 and target.name in ("index.html", "timeline.html", "calendar.html"))
                if (active or not target.exists()) and (live_page or live_data or live_feed):
                    from .storage import Store
                    from .progress import preview_entry
                    from .render import ENV
                    from .live import preview_index, preview_search, preview_feed, preview_feed_data
                    import sqlite3
                    try:
                        store = Store.reader(jobs.output / relative.parts[0])
                        try:
                            if live_feed:
                                html = preview_feed(store, int(target.stem))
                            elif live_data:
                                if target.name == 'search-data.js':
                                    html = preview_search(store)
                                elif target.name == 'feed-data.js':
                                    html = preview_feed_data(store)
                                else:
                                    from .calendar import calendar_script
                                    html = calendar_script(store)
                            elif relative.parts[1] == "entries":
                                html = preview_entry(store, int(target.stem))
                            elif target.name == 'index.html':
                                html = preview_index(store)
                            elif target.name == 'calendar.html':
                                html = ENV.get_template('calendar.html').render(
                                    user=store.get('username'), report={'created_at': store.get('started_at', ''), 'source': stored_source(store), 'defer_activitystreams':store.get('defer_activitystreams')},
                                    report_pending=not (store.folder / 'report.html').is_file())
                            else:
                                html = ENV.get_template("timeline.html").render(user=store.get("username"), report={"created_at": store.get("started_at", ""), "source": stored_source(store), "defer_activitystreams":store.get("defer_activitystreams")}, source="/api/timeline/" + relative.parts[0])
                        finally:
                            store.close()
                        if html:
                            script = live_data or live_feed
                            body = (html if script else html.replace('<body>', '<body data-library-url="/">', 1)).encode("utf-8")
                            self.response_headers(200, ('text/javascript' if script else 'text/html') + '; charset=utf-8', len(body))
                            self.wfile.write(body)
                            return
                    except (sqlite3.Error, OSError):
                        pass
                return self.file(target, archive=True)
            if path.startswith("/download/") and path.endswith((".zip", ".json")):
                extension = ".activitystreams.json" if path.endswith(".activitystreams.json") else Path(path).suffix
                slug = path.removeprefix("/download/")[:-len(extension)]
                import re
                if not re.fullmatch(ARCHIVE_PATTERN, slug):
                    return self.json({"error": "Некорректное имя архива."}, 400)
                folder = (jobs.output / slug).resolve()
                if not folder.is_relative_to(jobs.output) or not (folder / "index.html").is_file():
                    return self.json({"error": "Архив не найден."}, 404)
                if extension in (".json", ".activitystreams.json"):
                    activity = extension == ".activitystreams.json"
                    filename = "activitystreams.json" if activity else "archive.json"
                    with jobs.lock:
                        if not (folder / "index.html").is_file():
                            return self.json({"error": "Архив не найден."}, 404)
                        if jobs.archive_busy(slug) or jobs.materials.running:
                            return self.json({"error": "Дождитесь окончания выгрузки перед скачиванием JSON."}, 409)
                        if not (folder / "archive.sqlite3").is_file():
                            target = folder / "data" / filename
                            if activity and not target.is_file():
                                from .data import write_activity
                                source = folder / "data" / "archive.json"
                                if not source.is_file():
                                    return self.json({"error": "Исходные данные архива не найдены."}, 404)
                                try:
                                    with source.open(encoding="utf-8") as stream:
                                        write_activity(target, json.load(stream))
                                except (OSError, ValueError, KeyError, TypeError):
                                    return self.json({"error": "Не удалось прочитать исходный JSON архива."}, 409)
                            return self.file(target, download=slug + ".json")
                        from .data import export_json
                        from .storage import Store
                        try:
                            store = Store(folder)
                            try:
                                target = export_json(store, format="activitystreams" if activity else "source")
                            finally:
                                store.close()
                        except ExportError as exc:
                            return self.json({"error": str(exc)}, 409)
                        return self.file(target, download=slug + ".json")
                # Hold the job lock through ZIP construction to avoid mixing snapshots.
                with jobs.lock:
                    if not (folder / "index.html").is_file():
                        return self.json({"error": "Архив не найден."}, 404)
                    if jobs.archive_busy(slug) or jobs.materials.running:
                        return self.json({"error": "Дождитесь окончания выгрузки перед скачиванием ZIP."}, 409)
                    try:
                        jobs.refresh_format(slug)
                    except (ExportError, OSError, ValueError):
                        return self.json({"error": "Не удалось обновить оформление архива."}, 409)
                    with TemporaryFile() as buffer:
                        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                            for member in folder.rglob("*"):
                                if member.is_file() and not member.is_symlink() and not member.name.startswith("archive.sqlite3-") and member.suffix not in (".sqlite3", ".tmp", ".lock") and member.relative_to(folder).parts[0] not in ("quarantine", ".video-work") and member.resolve().is_relative_to(folder):
                                    archive.write(member, str(Path(slug) / member.relative_to(folder)))
                        length = buffer.tell()
                        buffer.seek(0)
                        self.response_headers(200, "application/zip", length, download=slug + ".zip")
                        import shutil
                        shutil.copyfileobj(buffer, self.wfile)
                return
            return self.json({"error": "Страница не найдена."}, 404)

        def do_POST(self):
            jobs = self.server.jobs
            origin = self.headers.get("Origin")
            expected = {f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"}
            if not self.host_ok() or not self.authorized() or origin not in expected:
                return self.json({"error": "Запрос должен исходить из локального приложения."}, 403)
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.json({"error": "Требуется JSON."}, 415)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    return self.json({"error": "Недопустимый размер запроса."}, 400)
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError()
            except (ValueError, UnicodeDecodeError):
                return self.json({"error": "Некорректный JSON."}, 400)
            try:
                if self.path == '/api/archives/delete-preview':
                    return self.json(jobs.deletion_target(data.get('archive')))
                if self.path == '/api/archives/delete':
                    return self.json(jobs.delete_archive(data.get('archive'), data.get('token')))
                if self.path == '/api/communities/cancel':
                    return self.json(jobs.community_lookups.status(data.get('id'), cancel=True))
                if self.path == '/api/communities':
                    from .client import LiveJournalClient
                    account, password = data.get('username'), data.pop('password', None)
                    if data.get('browser_login') is True and isinstance(account, str):
                        account = username(account)
                        browser = jobs.sessions.browser_for(account)
                        if data.get('confirmed') is True:
                            browser.confirm(account)
                        if not browser.ready(account):
                            browser.open_login(account)
                            return self.json({'phase': 'browser_login'})
                        return self.json(jobs.community_lookups.start(account, '', browser=browser), 202)
                    if not isinstance(account, str) or not isinstance(password, str) or not 0 < len(password) <= 1024:
                        raise ExportError('Введите имя пользователя и пароль ЖЖ.')
                    if data.get("background") is True:
                        return self.json(jobs.community_lookups.start(account, password), 202)
                    client = LiveJournalClient(account, password, delay=1, max_attempts=1, budget=RequestBudget(6))
                    try:
                        communities = client.managed_communities(confirm_empty=True)
                    finally:
                        client.close()
                    return self.json({'communities': communities})
                if self.path == '/api/profile':
                    return self.json(jobs.materials.start({**data, 'kind': 'profile', 'entry_id': 0, 'value': 'profile'}), 202)
                if self.path in ('/api/update/check', '/api/update/install') and self.server.updater:
                    return self.json(self.server.updater.start(self.path.rsplit('/', 1)[1]), 202)
                if self.path == '/api/update/restart' and self.server.updater:
                    with jobs.lock:
                        if jobs.closing_for_work or jobs.formatting or jobs.materials.running or jobs.materials.queue or jobs.relocation['phase'] == 'copying' or (jobs.thread and jobs.thread.is_alive()):
                            raise ExportError('Дождитесь завершения текущей операции.')
                        target = self.server.updater.installed()
                        if target is None or not self.server.updater.start_installed(jobs.output, self.server.server_port, False):
                            raise ExportError('Не удалось запустить обновлённую версию.')
                        jobs.restart_until = time.monotonic() + 180
                    return self.json({'phase':'restarting', 'version':target.name, 'instance_id':instance_id}, 202)
                if self.path == '/api/update/settings' and self.server.updater:
                    return self.json(self.server.updater.set_automatic(data.get('automatic')))
                if self.path == '/api/contact':
                    return self.json(jobs.message_author(data))
                if self.path == '/api/material':
                    return self.json(jobs.materials.start(data), 202)
                if self.path == '/api/browser-images':
                    return self.json(jobs.materials.start({**data, 'kind': 'browser_images', 'entry_id': 0, 'value': 'missing'}), 202)
                if self.path == '/api/material/cancel':
                    return self.json(jobs.materials.stop(data.get('id')))
                if self.path == '/api/storage/connect':
                    from .library import connect
                    try:
                        return self.json(connect(self.server, data), 202)
                    except (OSError, ValueError, RuntimeError) as exc:
                        return self.json({'error': str(exc)}, 400)
                if self.path == "/api/storage/move":
                    return self.json(jobs.move(data.get("path")), 202)
                if self.path == "/api/export":
                    return self.json(jobs.start(data), 202)
                if self.path == '/api/browser-confirm':
                    return self.json(jobs.confirm_browser(data.get('job_id')))
                if self.path == "/api/demo":
                    return self.json(jobs.start({}, demo=True), 202)
                if self.path == "/api/cancel":
                    jobs.cancel.set()
                    jobs.progress(cancelling=True)
                    return self.json(jobs.snapshot())
                if self.path == "/api/quit":
                    with jobs.lock:
                        if data.get("expected_instance") not in (None, instance_id):
                            return self.json({"error": "Экземпляр приложения уже изменился."}, 409)
                        if jobs.stopping:
                            return self.json({"message": "Приложение завершается."})
                        jobs.stopping = True
                        jobs.cancel.set()
                        jobs.materials.shutdown()
                    def shutdown():
                        if jobs.thread and jobs.thread.is_alive():
                            jobs.thread.join()
                        if jobs.move_thread and jobs.move_thread.is_alive():
                            jobs.move_thread.join()
                        for thread in jobs.preparation_threads:
                            thread.join()
                        if jobs.materials.thread: jobs.materials.thread.join()
                        jobs.sessions.clear()
                        self.server.shutdown()
                    self.json({"message": "Сохраняем прогресс и завершаем приложение."})
                    self.wfile.flush()
                    threading.Thread(target=shutdown, daemon=True).start()
                    return
                return self.json({"error": "Неизвестный запрос."}, 404)
            except ExportError as exc:
                return self.json({"error": str(exc)}, 400)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.jobs = jobs
    server.library_registry = None
    server.offer_library = False
    server.updater = None
    server.instance_id = instance_id
    return server


def serve(output, port=8787, open_browser=True):
    server = make_server(Path(output), port)
    run_server(server, open_browser)


def run_server(server, open_browser=True):
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"Журнал / архив — {url}\nПапка архивов: {server.jobs.output}\nДля остановки: Ctrl+C", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.jobs.cancel.set()
        server.jobs.stopping = True
        server.jobs.materials.shutdown()
        if server.jobs.thread and server.jobs.thread.is_alive():
            print("Сохраняем прогресс…", flush=True)
            server.jobs.thread.join(timeout=65)
    finally:
        if server.jobs.move_thread and server.jobs.move_thread.is_alive():
            server.jobs.move_thread.join()
        for thread in server.jobs.preparation_threads:
            thread.join()
        if server.jobs.materials.thread: server.jobs.materials.thread.join()
        server.jobs.sessions.clear()
        server.server_close()
