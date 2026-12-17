"""Read-only LJ protocol client. Credentials never enter persistent storage."""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests
from .network_errors import network_details
from .sources import journal_base
from .retry import backoff
from defusedxml import ElementTree

BASE_URL = "https://www.livejournal.com"
LIKES_URL = "https://likes.services.livejournal.com"


class ExportError(Exception):
    """An actionable, credential-free error safe to show in the UI."""


class AuthenticationRequired(ExportError):
    """An HTTP access refusal or login redirect, distinct from transport failure."""
    def __init__(self, message, *, status=None):
        self.status = status
        super().__init__(message)


class HTTPError(ExportError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"ЖЖ вернул HTTP {status}. Прогресс сохранён.")


class JournalNotFound(ExportError):
    """The journal named for a reader archive does not exist; nothing was read."""


class APIError(ExportError):
    def __init__(self, method, code, message=None):
        self.method, self.code = method, code
        super().__init__(message or f"ЖЖ отклонил запрос {method} (код {code}).")


class InvalidCredentials(APIError):
    def __init__(self):
        super().__init__('login', 101, 'ЖЖ отклонил вход (код 101). Проверьте логин и пароль.')


class Cancelled(ExportError):
    pass


class AccountChanged(Cancelled):
    """LiveJournal now shows pages for another account. The task stops as on cancellation,
    so no page of that account is saved or recorded as an access refusal."""


class RequestLimitReached(ExportError):
    pass


class HTTPRateLimited(ExportError):
    """The HTTP transport has already exhausted the attempts for a 429."""


class APIRateLimited(ExportError):
    pass


class IncompleteData(ExportError):
    """A successful response omitted requested data; retry only the pending objects."""


class WebLoginRequired(AuthenticationRequired):
    def __init__(self):
        super().__init__('ЖЖ не подтвердил веб-вход. Проверьте логин и пароль и откройте страницу входа в ЖЖ.')


class RequestBudget:
    """One hard limit for all outbound HTTP attempts in an export, including retries."""
    def __init__(self, limit=50, progress=None):
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000):
            raise ExportError("Предел запросов должен быть целым числом от 1 до 10000.")
        self.limit, self.used = limit, 0
        self.categories = {}
        self.exhausted = False
        self.progress = progress or (lambda **kwargs: None)
        self.lock = threading.Lock()
        self.delay = 2.0
        self.not_before = 0.0
        self.wait_info = {}
        self.cooldowns = {}
        self.before_host_wait = None
        self.save_cooldown = lambda deadline: None

    def event(self, kind, category, url="", **values):
        from urllib.parse import urlsplit
        self.progress(activity={"kind": kind, "category": category,
                                "host": urlsplit(url).hostname or "", "at": time.time(), **values})

    def describe_wait(self, deadline, reason, category, url="", **values):
        from urllib.parse import urlsplit
        host = urlsplit(url).hostname or ""
        self.cooldowns = {h: wait for h, wait in self.cooldowns.items() if wait["retry_at"] > time.time()}
        previous = self.cooldowns.get(host, {})
        self.wait_info = previous if previous.get("retry_at", 0) > deadline else {
            "reason": reason, "category": category, "host": host, "retry_at": deadline, **values}
        self.cooldowns[host] = self.wait_info
        self.not_before = self.wait_info["retry_at"]

    def wait_for(self, url):
        from urllib.parse import urlsplit
        host = urlsplit(url).hostname or ""
        info = self.cooldowns.get(host, {})
        general = self.cooldowns.get("", {})
        if general.get("retry_at", 0) > info.get("retry_at", 0):
            info = general
        if not self.cooldowns and self.not_before and self.wait_info.get("host", host) in (host, ""):
            return {**self.wait_info, "retry_at": self.not_before}
        return info

    def deadline_for(self, url):
        return self.wait_for(url).get("retry_at", 0)

    def announce_wait(self, progress=None, *, url=None, yieldable=True):
        info = self.wait_for(url) if url is not None else self.wait_info
        deadline = info.get("retry_at", 0)
        if deadline <= time.time():
            return
        if yieldable and url is not None and self.before_host_wait:
            self.before_host_wait(url)
        reason = info.get("reason")
        message = {"timeout": "Сервер не ответил вовремя. Повторим запрос.",
                   "connection": "Не удалось соединиться. Повторим запрос.",
                   "transfer": "Передача прервалась. Повторим запрос.",
                   "api_limit": "ЖЖ ограничил частоту запросов (402).",
                   "incomplete": "Получены не все данные. Повторим загрузку.",
                   "restored": "Ожидание перед продолжением загрузки."}.get(reason)
        if reason == "http":
            message = f"Сервер вернул HTTP {info.get('http_status')}. Повторим запрос."
        (progress or self.progress)(phase="waiting", message=message or "Ожидание повтора.",
                                   wait=info, retry_at=deadline)

    def consume(self, category):
        with self.lock:
            if self.limit is not None and self.used >= self.limit:
                self.exhausted = True
                raise RequestLimitReached(f"Достигнут предел {self.limit} HTTP-запросов. Новые запросы не отправлены; полученные данные сохранены.")
            self.used += 1
            self.categories[category] = self.categories.get(category, 0) + 1
            snapshot = self.snapshot()
        self.progress(**snapshot)

    def snapshot(self):
        return {"requests_used": self.used, "request_limit": self.limit,
                "requests_remaining": None if self.limit is None else self.limit - self.used,
                "request_limit_reached": self.exhausted, "request_categories": dict(self.categories)}


def username(value: str) -> str:
    value = value.strip().lower().replace("-", "_")
    if not re.fullmatch(r"[a-z0-9_]{1,15}", value):
        raise ExportError("Укажите имя пользователя ЖЖ (до 15 букв, цифр или подчёркиваний), без адреса сайта.")
    return value


def normalized(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        # LJ returns base64 for some old posts; retain undecodable bytes in JSON.
        import base64
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return {"base64": base64.b64encode(value).decode("ascii"), "encoding_unknown": True}
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalized(v) for v in value]
    return value


@dataclass
class CommentPage:
    comments: list[dict]
    users: dict[int, str]
    maxid: int | None
    nextid: int | None


def parse_comments(data: bytes) -> CommentPage:
    try:
        root = ElementTree.fromstring(data)
        if root.tag != "livejournal" or root.find("comments") is None:
            raise ValueError("not an export")
        comments = []
        for node in root.findall("./comments/comment"):
            item = dict(node.attrib)
            for key in ("id", "posterid", "jitemid", "parentid"):
                if key in item:
                    item[key] = int(item[key] or 0)
            if int(item.get("id", 0)) <= 0:
                raise ValueError("invalid ID")
            for key in ("body", "subject", "date"):
                child = node.find(key)
                if child is not None:
                    item[key] = "".join(child.itertext())
            item["props"] = {p.attrib["name"]: p.text or "" for p in node.findall("./properties/property")}
            comments.append(item)
        users = {int(n.attrib["id"]): n.attrib["user"] for n in root.findall(".//usermap")}
        def number(key):
            text = root.findtext(key)
            return int(text) if text is not None else None
        return CommentPage(comments, users, number("maxid"), number("nextid"))
    except Exception as exc:
        raise ExportError("ЖЖ вернул некорректный XML комментариев или страницу входа. Выгрузка не отмечена полной; повторите вход.") from exc


class LiveJournalClient:
    def __init__(self, user: str, password: str, *, delay: float = 2.0,
                 cancel: threading.Event | None = None, budget: RequestBudget | None = None,
                 progress=None, max_attempts=4, journal=None, source_type=None, session_ready=None):
        from .sources import source
        self.source = source(user, journal, source_type)
        self.session_ready = session_ready
        self.account = self.source['login_username']
        self.user = self.source['username']
        from .web_journal import WebJournal
        self.web = WebJournal(self)
        self._web_password = '' if self.web.anonymous else password
        self._web_login_attempted = False
        self.browser_reader = None
        self.delay = max(1.0, float(delay))
        self.cancel = cancel or threading.Event()
        self.budget = budget or RequestBudget()
        self.budget.delay = self.delay
        self.session = requests.Session()
        from .proxy import configure_session
        configure_session(self.session)
        self.session.headers["User-Agent"] = "LiveJournalLocalArchive/0.4 (personal backup)"
        self._last_request = 0.0
        self._cookie = None
        self.journal_id = None
        self.userpics = None
        self._reaction_token = None
        self.progress = progress or (lambda **kwargs: None)
        self.deadline = None
        self.max_attempts = max_attempts
        self.not_before = 0.0
        self.save_cooldown = lambda deadline: None

    def check(self):
        if self.deadline and time.monotonic() >= self.deadline:
            raise ExportError("Истекло время поиска сообществ. Попробуйте ещё раз позже.")
        if self.cancel.is_set():
            raise Cancelled("Выгрузка остановлена. Уже полученные данные сохранены; можно продолжить после повторного входа.")

    def _wait(self, seconds: float):
        self.check()
        deadline = time.monotonic() + max(0, seconds)
        if self.deadline and deadline >= self.deadline:
            raise ExportError("Ожидание превышает время поиска сообществ. Попробуйте позже.")
        while time.monotonic() < deadline:
            if self.cancel.wait(min(30, deadline - time.monotonic())):
                self.check()

    def _defer(self, seconds, **details):
        attempt = details.get('attempt')
        last_attempt = attempt is not None and attempt == details.get('max_attempts')
        no_budget = self.budget.limit is not None and self.budget.used >= self.budget.limit
        retry = not last_attempt and not no_budget
        # A server restriction still applies to subsequent manual requests.
        if not retry and (self.deadline or details.get('reason') not in ('http', 'api_limit')):
            return
        self.budget.describe_wait(time.time() + seconds, **details)
        self.save_cooldown(self.budget.not_before)
        if retry:
            self.budget.announce_wait(self.progress)

    def _request(self, method: str, path: str, *, base_url=BASE_URL, category="livejournal", accepted_statuses=(200,), attempts=None, rpc_method=None, foreign_journal=None, **kwargs) -> bytes:
        user_directory = (base_url == 'https://users.livejournal.com'
                          and (path == f'/{self.user}/profile/subslist/' or base_url + path == journal_base(self.user) + '/')
                          and (self.user.startswith('_') or self.user.endswith('_')))
        foreign = (foreign_journal and self.source['type'] == 'own' and method == 'GET'
                   and base_url == journal_base(username(foreign_journal))
                   and re.fullmatch(r'/[0-9]+\.html(?:\?(?:view=comments|(?:page|thread)=[0-9]+))?', path))
        if not foreign and not user_directory and base_url not in (BASE_URL, LIKES_URL, journal_base(self.user)):
            raise ExportError("Неподдерживаемый адрес сервиса ЖЖ.")
        if self.browser_reader:
            # A computer that signs in through the browser often cannot reach LJ directly:
            # the reaction counters are read through the same window.
            return self._browser_request(method, base_url, path, category, attempts, kwargs)
        attempts = self.max_attempts if attempts is None else attempts
        from .browser_bridge import safe_url
        endpoint = {'method': method, 'request_url': safe_url(base_url + path)}
        if rpc_method:
            endpoint['rpc_method'] = rpc_method
        for attempt in range(attempts):
            self.check()
            if self.budget.limit is not None and self.budget.used >= self.budget.limit:
                self.budget.consume(category)  # Raise before waiting for a request that cannot be sent.
            self.budget.announce_wait(self.progress, url=base_url, yieldable=path != '/login.bml')
            self._wait(self.budget.deadline_for(base_url) - time.time())
            self._wait(self.delay - (time.monotonic() - self._last_request))
            if attempt:
                self.progress(phase="retrying", message=f"Повтор запроса к ЖЖ · попытка {attempt + 1} из {attempts}")
            self.budget.consume(category)
            self.budget.event("request", category, base_url, **endpoint, attempt=attempt + 1, max_attempts=attempts)
            self._last_request = time.monotonic()
            try:
                timeout = (15, 60)
                if self.deadline:
                    left = max(.1, self.deadline - time.monotonic())
                    timeout = (min(8, left), min(12, left))
                with self.session.request(method, base_url + path, timeout=timeout,
                                          allow_redirects=False, stream=True, **kwargs) as response:
                    if response.status_code >= 400:
                        self.budget.event('failure', category, base_url, **endpoint, reason='http', http_status=response.status_code)
                    if response.status_code in (429, 500, 502, 503, 504):
                        self._defer(backoff(attempt, response.headers.get("Retry-After"), limited=response.status_code == 429),
                                    reason="http", category=category, url=base_url, http_status=response.status_code,
                                    attempt=attempt + 1, max_attempts=attempts,
                                    server_delay=bool(response.headers.get("Retry-After")))
                        if attempt == attempts - 1:
                            if response.status_code == 429:
                                raise HTTPRateLimited("HTTP 429 · ЖЖ ограничил частоту запросов. Срок повтора сохранён.")
                            raise ExportError("ЖЖ временно ограничивает запросы или недоступен. Данные сохранены, продолжите позже.")
                        continue
                    if response.status_code in (401, 403):
                        raise AuthenticationRequired("ЖЖ отказал в доступе (HTTP 401/403). Проверьте вход в браузере; при ограничении запросов продолжите позже.", status=response.status_code)
                    if 300 <= response.status_code < 400 and response.status_code not in accepted_statuses:
                        self.budget.event('failure', category, base_url, **endpoint, reason='redirects', http_status=response.status_code)
                        raise AuthenticationRequired("ЖЖ перенаправил запрос. Возможно, требуется вход или подтверждение в браузере.", status=response.status_code)
                    if response.status_code not in accepted_statuses:
                        raise HTTPError(response.status_code)
                    self.budget.event('response', category, base_url, **endpoint, http_status=response.status_code)
                    chunks, size = [], 0
                    for chunk in response.iter_content(65536):
                        self.check()
                        size += len(chunk)
                        if size > 64 * 1024 * 1024:
                            raise ExportError("Ответ ЖЖ превышает 64 МБ. Выгрузка остановлена без потери прогресса.")
                        chunks.append(chunk)
                    self.budget.event("success", category, base_url, **endpoint, http_status=response.status_code, bytes=size)
                    if attempt:
                        self.progress(phase="loading", message="Ответ ЖЖ получен. Продолжаем загрузку.")
                    return b"".join(chunks)
            except requests.exceptions.SSLError as exc:
                details = network_details(exc)
                self.budget.event('failure', category, base_url, **endpoint, reason='tls', **details)
                if details.get('network_error') == 'certificate':
                    raise ExportError("Не удалось проверить TLS-сертификат ЖЖ. Проверьте часы и сертификаты системы.") from exc
                raise ExportError("Не удалось установить защищённое соединение с ЖЖ.") from exc
            except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
                self.budget.event('failure', category, base_url, **endpoint,
                                  reason='timeout' if isinstance(exc, requests.Timeout) else 'connection',
                                  **network_details(exc))
                self._defer(backoff(attempt), reason="timeout" if isinstance(exc, requests.Timeout) else "connection",
                            category=category, url=base_url, attempt=attempt + 1, max_attempts=attempts)
                if attempt == attempts - 1:
                    if network_details(exc).get('network_error') == 'tls_timeout':
                        raise ExportError('Истекло время установки защищённого соединения с ЖЖ (TLS). Ответ HTTP не получен.') from exc
                    raise ExportError("Не удалось связаться с ЖЖ. Проверьте соединение и продолжите выгрузку.") from exc
        raise ExportError("Не удалось получить ответ ЖЖ.")

    def _browser_request(self, method, base_url, path, category, attempts, kwargs):
        """Read a page in the reader's signed-in browser, with the same retries as the HTTP transport."""
        from urllib.parse import urlencode
        from .browser_bridge import BrowserFailure, BrowserLoginRequired, safe_url as safe_browser_url
        read_only_post = method == 'POST' and ((base_url, path) in ((BASE_URL, '/__api/'), (LIKES_URL, '/get')))
        if method != 'GET' and not read_only_post:
            raise ExportError('В браузере доступны только запросы чтения ЖЖ.')
        url = base_url + path
        if kwargs.get('params'):
            url += ('&' if '?' in path else '?') + urlencode(kwargs['params'])
        payload = kwargs.get('data') if method == 'POST' else None
        attempts = self.max_attempts if attempts is None else attempts
        for attempt in range(attempts):
            self.check()
            if self.budget.limit is not None and self.budget.used >= self.budget.limit:
                self.budget.consume(category)  # Raise before waiting for a request that cannot be sent.
            self.budget.announce_wait(self.progress, url=base_url)
            self._wait(self.budget.deadline_for(base_url) - time.time())
            if attempt:
                self.progress(phase="retrying", message=f"Повтор запроса к ЖЖ · попытка {attempt + 1} из {attempts}")
            try:
                raw, _ = self.browser_reader.journal_page(self.account, url, self.budget, self.cancel, category, payload)
            except BrowserLoginRequired as exc:
                # The window was closed or its sign-in is no longer confirmed: the next start opens it again.
                raise AccountChanged('Окно ЖЖ закрыто или вход в нём не подтверждён. '
                                     'Запустите загрузку снова и войдите в открывшемся окне.') from exc
            except BrowserFailure as exc:
                reason = (exc.trace[-1].get('network_error') if exc.trace else None) or exc.reason
                status = exc.http_status
                self.budget.event('failure', category, base_url, transport='browser', reason=reason,
                                  http_status=status, request_url=safe_browser_url(url))
                if exc.reason == 'browser_login':
                    # LiveJournal sent the window to its sign-in page: a stop, not a refusal for this page.
                    self._signed_out()
                if status in (401, 403):
                    raise AuthenticationRequired(str(exc), status=status) from exc
                if status in (429, 500, 502, 503, 504):
                    kind = 'http'
                elif not status and exc.reason in ('browser_network', 'browser_timeout', 'browser_dns',
                                                   'browser_disconnected', 'browser_unresponsive'):
                    # A lost connection to the window is reached again by the next attempt.
                    kind = ('timeout' if exc.reason in ('browser_timeout', 'browser_unresponsive') or reason == 'net::ERR_TIMED_OUT'
                            else 'connection')
                else:
                    if status and status >= 400:
                        raise HTTPError(status) from exc
                    raise
                self._defer(backoff(attempt, limited=status == 429), reason=kind, category=category, url=base_url,
                            http_status=status, attempt=attempt + 1, max_attempts=attempts)
                if attempt == attempts - 1:
                    if status == 429:
                        raise HTTPRateLimited("HTTP 429 · ЖЖ ограничил частоту запросов. Срок повтора сохранён.") from exc
                    if status:
                        raise ExportError("ЖЖ временно ограничивает запросы или недоступен. Данные сохранены, продолжите позже.") from exc
                    if exc.reason in ('browser_disconnected', 'browser_unresponsive'):
                        raise
                    raise ExportError(f"Браузер не получил ответ ЖЖ ({reason}). Проверьте соединение и продолжите выгрузку.") from exc
                continue
            self.check_browser_page(raw)
            if attempt:
                self.progress(phase="loading", message="Ответ ЖЖ получен. Продолжаем загрузку.")
            return raw
        raise ExportError("Не удалось получить ответ ЖЖ.")

    def check_browser_page(self, raw):
        """The reader can sign out or sign in to another account in the same window while the archive is loading."""
        from .web_journal import page_account
        shown = page_account(raw)
        if shown is None or shown == self.account:
            return
        if not shown:
            self._signed_out()
        self._forget()
        raise AccountChanged(f'В окне браузера выполнен вход не в аккаунт {self.account}. '
                             'Войдите в нужный аккаунт и запустите загрузку снова.')

    def _forget(self):
        forget = getattr(self.browser_reader, 'forget', None)
        if forget:
            forget(self.account)  # The next start asks to check the sign-in in the window.

    def _signed_out(self):
        self._forget()
        raise AccountChanged('Вход в ЖЖ в окне браузера завершён. Запустите загрузку снова и войдите в открывшемся окне.')

    def generate_session(self):
        if self.browser_reader:
            if self.web.anonymous or not self.browser_reader.ready(self.account):
                raise AuthenticationRequired('Сначала войдите в ЖЖ в окне браузера.')
            return
        if self.source['type'] == 'public':
            raise WebLoginRequired()
        try:
            signed_in = self.ensure_web_session(BASE_URL + '/')
        except ExportError as exc:
            if type(exc) is not ExportError or not network_details(exc).get('network_error'):
                raise
            # The app cannot reach LJ directly, while a browser on the same computer often can.
            raise ExportError(f'{exc} Если ЖЖ открывается в браузере, запустите загрузку снова '
                              'и выберите вход «В Chrome или Edge».') from exc
        if not signed_in:
            raise WebLoginRequired()
        self._cookie = next((c.value for c in self.session.cookies if c.name == 'ljsession'), None)

    def login(self):
        self.source['access']['status'] = 'unverified'
        if not self.web.anonymous:
            self.generate_session()
        if self.source['type'] == 'community' and self.user not in self.managed_communities(confirm_empty=True):
            raise ExportError('ЖЖ не подтвердил управление этим сообществом.')
        self.web.open()
        self.source['access']['status'] = 'verified'
        if self.session_ready:
            self.session_ready(self)

    def managed_communities(self, *, confirm_empty=False):
        from bs4 import BeautifulSoup
        from .web_journal import site_data, verify_account
        from .sources import managed_communities
        if not self._cookie:
            self.generate_session()
        page = self._request('GET', '/community/manage.bml')
        verify_account(site_data(BeautifulSoup(page, 'html.parser')), self.account)
        names = managed_communities(page) - {self.account}
        if confirm_empty and not names:
            text = page.decode('utf-8', errors='replace')
            remote = re.search(r'\bSite\.remote\s*=\s*(\{)', text)
            try:
                identity = json.JSONDecoder().raw_decode(text[remote.start(1):])[0] if remote else {}
            except ValueError:
                identity = {}
            from .fulltext import visible
            empty_message = re.search(
                r"you (?:do not|don't|currently do not) (?:manage|maintain) any communit(?:y|ies)"
                r"|you are not managing any communities|вы не управляете сообществами"
                r"|you are not (?:a |the )?(?:maintainer|owner) of any communit(?:y|ies)"
                r"|вы не (?:управляете ни одним сообществом|являетесь смотрителем ни одного сообщества)"
                r"|у вас нет (?:управляемых сообществ|сообществ, которыми вы управляете)",
                visible(text), re.I)
            if identity.get('username') != self.account or not empty_message:
                raise IncompleteData('ЖЖ не подтвердил список управляемых сообществ.')
        return sorted(names)

    def ensure_web_session(self, url="https://ic.pics.livejournal.com/"):
        from .web_session import establish
        return establish(self, url)

    def personal_page(self, path):
        if self.source['type'] != 'own':
            raise ExportError('Личные настройки аккаунта не входят в архив сообщества.')
        raw = self._request("GET", path, category="personal", headers={})
        self._own_page(raw)
        return raw

    def _own_page(self, raw):
        """Settings and subscription pages describe the signed-in account, so it must be named on the page."""
        if self.browser_reader:
            from .web_journal import page_account
            if page_account(raw) != self.account:
                raise AuthenticationRequired('ЖЖ не подтвердил нужный аккаунт на странице. Проверьте вход в окне браузера.')

    def subscription_preview(self):
        from .social import subscription_page
        if self.source['type'] != 'own':
            raise ExportError('Подписки доступны в профиле своего журнала.')
        from urllib.parse import urlsplit
        from .social import social_profile_url
        profile = urlsplit(social_profile_url({}, self.user))
        raw = self._request('GET', profile.path + 'subslist/', base_url='https://' + profile.netloc, category='personal',
                            headers={})
        self._own_page(raw)
        return subscription_page(raw, self.user)

    def full_subscription_list(self, name, token):
        from .social import SUBSCRIPTIONS, subscription_data
        if self.source['type'] != 'own' or name not in (*SUBSCRIPTIONS.values(), 'friends', 'friendsof', 'cfriends', 'member') or not token:
            raise IncompleteData('ЖЖ не предоставил полный список подписок.')
        batch = [{'jsonrpc': '2.0', 'id': 1, 'method': 'profile.get_friends',
                  'params': {'user': self.user, 'get_list': name, 'mode_full': True, 'auth_token': token}}]
        raw = self._request('POST', '/__api/', category='personal', data=json.dumps(batch),
                            headers={'Content-Type': 'text/plain;charset=UTF-8'})
        try:
            reply, = json.loads(raw)
            if reply.get('id') != 1 or reply.get('error') or reply['result'].get('status') != 'ok':
                raise ValueError()
            return subscription_data(reply['result'], name)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise IncompleteData('ЖЖ не вернул полный список подписок.') from exc

    def personal_feed(self, name):
        if self.source['type'] != 'own':
            raise ExportError('Личный профиль аккаунта не входит в архив сообщества.')
        if name not in ("foaf", "userpics"):
            raise ExportError("Неизвестный раздел профиля.")
        return self._request("GET", "/data/" + name, category="personal",
                             base_url=journal_base(self.user),
                             headers={})

    def memories_page(self):
        """The owner's /memories/ page as the signed-in owner sees it: keywords and a JSON-RPC token."""
        from .memories import memories_page
        if self.source['type'] != 'own':
            raise ExportError('Избранное сохраняется только в архиве своего журнала.')
        if not self._cookie:
            self.generate_session()
        base = journal_base(self.user)
        def read(headers):
            return memories_page(self._request('GET', '/memories/', base_url=base, category='personal', headers=headers))
        try:
            page = {**read({}), 'web': True}
        except AuthenticationRequired:
            page = {'remote': None}
        if page['remote'] != self.account:
            # Without the owner's sign-in LJ lists only public memories; never take that for the whole list.
            try:
                signed = self.ensure_web_session(base + '/memories/')
            except AuthenticationRequired:
                signed = False
            if not signed:
                raise AuthenticationRequired('ЖЖ не подтвердил вход на странице избранного.')
            page = {**read({}), 'web': True}
        if page['remote'] != self.account or not page['token']:
            raise IncompleteData('ЖЖ не показал избранное владельцу: вход не подтверждён.')
        return page

    def memories_feed(self, page, skip, keyword=None):
        """One page of memories.get_feed_items, the read-only method of LJ's memories page."""
        params = {'user': self.user, 'skip': int(skip), 'auth_token': page['token']}
        if keyword is not None:
            params['user_keyword'] = keyword
        headers = {'Content-Type': 'text/plain;charset=UTF-8'}
        if not page.get('web'):
            headers['Cookie'] = 'ljsession=' + self._cookie
        raw = self._request('POST', '/__api/', category='personal', rpc_method='memories.get_feed_items', headers=headers,
                            data=json.dumps([{'jsonrpc': '2.0', 'id': 1, 'method': 'memories.get_feed_items', 'params': params}]))
        try:
            reply, = json.loads(raw)
            items = reply['result']['items']
            if reply.get('id') != 1 or reply.get('error') or not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                raise ValueError()
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise IncompleteData('ЖЖ не вернул страницу избранного.') from exc
        return items

    def reaction_counts(self, entities):
        # The read-only service used by LJ.LikeReaction.callGetLikesRaw.
        # No password or write/vote method is sent to this service. Over HTTP no session cookie
        # either; a browser sign-in sends the window's LJ cookies, as LJ's own page does.
        raw = self._request("POST", "/get", base_url=LIKES_URL, category="reactions",
                            data=json.dumps({"mode": 0, "items": entities}),
                            headers={"Content-Type": "text/plain;charset=UTF-8", **({"Cookie": ""} if self.session.cookies else {})})
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ExportError("ЖЖ вернул некорректный ответ с реакциями.") from exc
        if not isinstance(result, list):
            raise ExportError("ЖЖ не вернул список реакций.")
        return result

    def journal_feed_pin(self):
        return self.web.pin

    def web_deleted_threads(self, ditemid, dtalkid):
        from .comment_page import deleted_threads
        from .web_session import cookie_header
        base = journal_base(self.user)
        headers = {"Accept": "text/html"}
        if self._cookie and not cookie_header(self, base + "/"):
            headers["Cookie"] = "ljsession=" + self._cookie
        raw = self._request("GET", f"/{int(ditemid)}.html?thread={int(dtalkid)}",
                            base_url=base, category="livejournal", headers=headers)
        return deleted_threads(raw, self.user, ditemid)

    def discover_journal_id(self, display_id):
        """Resolve an old archive without a stored user ID, using one public page."""
        raw = self._request("GET", f"/{int(display_id)}.html", category="reactions",
                            base_url=journal_base(self.user))
        return self.read_journal_identity(raw)

    def read_journal_identity(self, raw):
        source = raw.decode("utf-8", errors="replace")
        match = re.search(r"\bSite\.journal\s*=\s*(\{)", source)
        try:
            if not match:
                raise ValueError()
            data, _ = json.JSONDecoder().raw_decode(source[match.start(1):])
            uid = data["id"]
            if username(data["username"]) != self.user or type(uid) is not int or uid <= 0:
                raise ValueError()
        except (ValueError, KeyError, TypeError) as exc:
            raise ExportError("ЖЖ не подтвердил имя и ID запрошенного журнала.") from exc
        community = data.get('is_community')
        if community in (True, False, 1, 0, '1', '0'):
            self.source['is_community'] = community in (True, 1, '1')
        elif data.get('is_personal') is True:
            self.source['is_community'] = False
        self.journal_id = uid
        return uid

    def reaction_authors(self, entities):
        """Batch only the read-only method used by LJ's reaction details popup."""
        if not entities:
            return []
        headers = {"Content-Type": "text/plain;charset=UTF-8"}
        if not self._reaction_token:
            # The JSON-RPC token belongs to the site session, not an entry. Journal
            # subdomains can redirect private entries even with a valid API session.
            raw = self._request("GET", "/", category="reaction_authors", headers=headers)
            match = re.search(r'"auth_token"\s*:\s*("(?:[^"\\]|\\.)*")', raw.decode("utf-8", errors="replace"))
            if not match:
                raise ExportError("ЖЖ не выдал токен для чтения авторов реакций. Попробуйте выгрузку со входом.")
            self._reaction_token = json.loads(match[1])
        batch = [{"jsonrpc": "2.0", "method": "likes.get_user_list", "id": index,
                  "params": {**entity, "type": "all", "auth_token": self._reaction_token}}
                 for index, entity in enumerate(entities, 1)]
        raw = self._request("POST", "/__api/", category="reaction_authors", data=json.dumps(batch), headers=headers)
        try:
            responses = json.loads(raw)
            if not isinstance(responses, list):
                raise ValueError()
        except (ValueError, UnicodeError) as exc:
            raise ExportError("ЖЖ вернул некорректный список авторов реакций.") from exc
        by_id = {}
        for response in responses:
            if isinstance(response, dict) and type(response.get("id")) is int:
                by_id.setdefault(response["id"], []).append(response)
        result = []
        for index in range(1, len(entities) + 1):
            matches = by_id.get(index, [])
            response = matches[0] if len(matches) == 1 else {}
            inner = response.get("result")
            users = inner.get("result") if isinstance(inner, dict) else None
            if response.get("error") or not isinstance(users, list) or inner.get("error"):
                result.append({"error": "ЖЖ не вернул авторов этой реакции. Может потребоваться вход владельца."})
            else:
                result.append({"users": users})
        return result

    def comments(self, kind: str, start: int) -> tuple[CommentPage, bytes]:
        if not self._cookie:
            raise ExportError("Сначала войдите в ЖЖ.")
        if self.source['type'] in ('reader', 'public'):
            raise ExportError('Общий экспорт комментариев доступен только владельцу или управляющему.')
        if self.source['type'] == 'community' and self.source['access']['status'] != 'verified':
            raise ExportError('Права доступа к журналу ещё не подтверждены.')
        raw = self._request("GET", "/export_comments.bml", params={"get": kind, "startid": start,
                            "numitems": 1000 if kind == "comment_meta" else 500, "props": 1,
                            **({'authas': self.user} if self.source['type'] == 'community' else {})},
                            headers={})
        page = parse_comments(raw)
        self.source['capabilities']['comments'] = 'available'
        return page, raw

    def close(self):
        if self.web:
            self.web.home = None
        self._web_password = ""
        self._cookie = None
        self._reaction_token = None
        self.session.cookies.clear()
        self.session.close()
