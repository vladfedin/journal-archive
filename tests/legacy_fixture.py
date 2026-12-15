"""Only for exercising archived protocol fixtures against the storage and sync code.

This adapter is not packaged with the application and cannot access the network.
"""
import hashlib
from ljarchive.retry import backoff
import json
import re
import time
import xmlrpc.client
from copy import deepcopy
from datetime import date

from ljarchive.client import (LiveJournalClient, APIError, APIRateLimited, AuthenticationRequired,
    ExportError, HTTPError, IncompleteData, InvalidCredentials, JournalNotFound, WebLoginRequired,
    journal_base, username, normalized as legacy_bytes, BASE_URL)


def normalized(value):
    if isinstance(value, xmlrpc.client.Binary):
        return legacy_bytes(value.data)
    if isinstance(value, dict):
        return {key: normalized(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalized(item) for item in value]
    return value


class LegacyFixtureClient(LiveJournalClient):
    def __init__(self, user, password, **kwargs):
        super().__init__(user, password, **kwargs)
        self.web = None
        self.session.adapters.clear()
        self._calendar = None
        self._password_hash = hashlib.md5(password.encode("utf-8")).hexdigest()

    def close(self):
        self._password_hash = ''
        self._calendar = None
        super().close()

    def _rpc(self, method: str, args: dict | None = None) -> dict:
        body = xmlrpc.client.dumps(() if args is None else (args,),
                                   methodname="LJ.XMLRPC." + method, allow_none=False).encode("utf-8")
        data = self._request("POST", "/interface/xmlrpc", rpc_method=method, data=body, headers={"Content-Type": "text/xml"})
        try:
            result = normalized(xmlrpc.client.loads(data)[0][0])
            if not isinstance(result, dict):
                raise ValueError("not a struct")
            return result
        except xmlrpc.client.Fault as exc:
            self.budget.event('failure', 'livejournal', BASE_URL, rpc_method=method,
                              rpc_code=exc.faultCode if type(exc.faultCode) is int else None)
            if exc.faultCode == 402:
                raise APIRateLimited("ЖЖ сообщил об ограничении частоты запросов XML-RPC (402).") from exc
            # Never echo a remote fault string: it can contain request credentials.
            if method == "login" and exc.faultCode == 101:
                raise InvalidCredentials() from exc
            raise APIError(method, exc.faultCode) from exc
        except Exception as exc:
            raise ExportError(f"ЖЖ вернул некорректный ответ на {method}. Прогресс сохранён.") from exc

    def call(self, method: str, *, refresh=False, foreign=False, **params) -> dict:
        """foreign: a read of another journal's entry from the owner's memories; it says nothing about the archived journal."""
        standard_calendar = method == 'getdaycounts' and not params
        capability = None if foreign else {'getdaycounts': 'calendar', 'getevents': 'posts', 'getcomments': 'comments', 'syncitems': 'sync'}.get(method)
        if foreign and (self.source['type'] != 'own' or method not in ('getevents', 'getcomments')):
            raise ExportError('Записи других журналов читаются только для избранного своего журнала.')
        if self.source['type'] == 'reader' and method not in ('login', 'sessiongenerate', 'getevents', 'getcomments'):
            raise ExportError('Метод недоступен в режиме чтения.')
        if self.source['type'] != 'own':
            if method in ('getfriends', 'getfriendof', 'getinbox', 'getusertags'):
                raise ExportError('Личные данные аккаунта не входят в архив сообщества.')
            if capability:
                if self.source['access']['status'] != 'verified':
                    raise ExportError('Права доступа к журналу ещё не подтверждены.')
                key = 'journal' if method == 'getcomments' else 'usejournal'
                if any(params.get(k, self.user) != self.user for k in ('journal', 'usejournal')):
                    raise ExportError('Запрос относится к другому журналу.')
                if 'journalid' in params and params['journalid'] != self.journal_id:
                    raise ExportError('ID запроса относится к другому журналу.')
                params[key] = self.user
        if standard_calendar and refresh:
            self._calendar = None
        if standard_calendar and self._calendar and time.monotonic() < self._calendar[0]:
            self.check()
            self.budget.event('step', 'livejournal', rpc_method=method, message='Календарь из текущей выгрузки')
            return deepcopy(self._calendar[1])
        for attempt in range(self.max_attempts):
            try:
                if attempt:
                    self.progress(phase="retrying", message=f"Повтор запроса XML-RPC · попытка {attempt + 1} из {self.max_attempts}")
                challenge = self._rpc("getchallenge").get("challenge")
                if not isinstance(challenge, str) or not challenge:
                    raise ExportError("ЖЖ не выдал challenge для входа.")
                response = hashlib.md5((challenge + self._password_hash).encode("utf-8")).hexdigest()
                result = self._rpc(method, {**params, "username": self.account, "ver": 1, "auth_method": "challenge",
                                          "auth_challenge": challenge, "auth_response": response})
                if method == 'getevents' and self.source['type'] != 'own':
                    self._validate_entries(result)
                if capability:
                    self.source['capabilities'][capability] = 'available'
                if standard_calendar and self._valid_calendar(result):
                    self._calendar = (time.monotonic() + 60, deepcopy(result))
                return result
            except APIRateLimited:
                self._defer(backoff(attempt, limited=True), reason="api_limit", category="livejournal",
                            url=BASE_URL, attempt=attempt + 1, max_attempts=self.max_attempts)
                if attempt == self.max_attempts - 1:
                    raise
            except APIError as exc:
                if exc.code == 105 and exc.method == method and method != 'getchallenge':
                    # The server rejected authentication before executing the method.
                    if attempt + 1 < self.max_attempts:
                        self.budget.event('step', 'livejournal', BASE_URL, rpc_method=method, rpc_code=105,
                                          message='Истёк срок одноразового кода ЖЖ. Запрашиваем новый.')
                        continue
                    raise APIError(method, 105, f'Истёк срок одноразового кода ЖЖ при запросе {method} (105). '
                                               'Продолжите выгрузку с сохранённого места.') from exc
                if capability:
                    self.source['capabilities'][capability] = 'denied' if exc.code in (300, 301, 302, 303, 304) else 'error'
                raise

    @staticmethod
    def _valid_calendar(result):
        days = result.get('daycounts')
        if not isinstance(days, list):
            return False
        try:
            return all(date.fromisoformat(day['date']).isoformat() == day['date']
                       and str(day['count']).isascii() and str(day['count']).isdecimal()
                       for day in days)
        except (ValueError, TypeError, KeyError):
            return False

    def _validate_entries(self, result):
        from urllib.parse import urlsplit
        entries = result.get('events')
        if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
            raise ExportError('ЖЖ не вернул список записей журнала.')
        for entry in entries:
            if self.source['type'] == 'reader' and not entry.get('url') and not entry.get('journalid'):
                raise ExportError('ЖЖ не указал журнал полученной записи.')
            if entry.get('journalid') and entry['journalid'] != self.journal_id:
                raise ExportError('ЖЖ вернул запись из другого журнала. Данные не смешаны.')
            if entry.get('url') and not entry.get('repost'):
                parsed = urlsplit(entry['url'])
                directory = (journal_base(self.user).startswith('https://users.livejournal.com/')
                             and parsed.hostname == 'users.livejournal.com'
                             and parsed.path.startswith('/' + self.user + '/'))
                if not directory and parsed.hostname not in (self.user + '.livejournal.com', self.user.replace('_', '-') + '.livejournal.com'):
                    raise ExportError('Адрес полученной записи относится к другому журналу.')

    def login(self):
        self._calendar = None
        self.progress(phase='login', message='Вход в ЖЖ…')
        external = self.source['type'] != 'own'
        self.source['access']['status'] = 'unverified'
        result = self.call("login", clientversion="Python-LJLocalArchive/0.4", **({} if external else {'getpickws': 1, 'getpickwurls': 1}))
        if result.get('username') and username(result['username']) != self.account:
            raise ExportError('ЖЖ вернул другой аккаунт при входе.')
        self.profile = {} if external else {key: result[key] for key in (
            "username", "userid", "fullname", "friendgroups", "usejournals", "caps",
            "is_validated", "is_identity", "identity_type", "identity_value", "identity_display") if key in result}
        self.userpics = None if external else {key: result.get(key) for key in ("pickws", "pickwurls", "defaultpicurl")}
        uid = result.get("userid")
        if not external and isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
            self.journal_id = uid
        self.generate_session()
        if self.source['type'] == 'reader':
            base = journal_base(self.user)
            try:
                raw = self._request('GET', '/', base_url=base, headers={'Cookie': 'ljsession=' + self._cookie})
                try:
                    self.read_journal_identity(raw)
                except ExportError:
                    from ljarchive.web_session import LoginForm
                    form = LoginForm()
                    form.feed(raw.decode('utf-8', errors='replace'))
                    if not form.token:
                        raise
                    raise AuthenticationRequired('ЖЖ запросил веб-вход для чтения журнала.') from None
            except AuthenticationRequired:
                if not self.ensure_web_session(base + '/'):
                    raise
                self.read_journal_identity(self._request('GET', '/', base_url=base))
            except HTTPError as exc:
                if exc.status in (404, 410):
                    raise JournalNotFound(f'ЖЖ не нашёл журнал {self.user}: имя введено с ошибкой, или журнал удалён или переименован.') from None
                raise
        elif self.source['type'] == 'community':
            self.source['access']['status'] = 'unconfirmed'
            if self.user not in self.managed_communities(confirm_empty=True):
                raise ExportError('ЖЖ не подтвердил управление этим сообществом. Проверьте аккаунт и права на странице «Мои сообщества»; право публикации или модерации недостаточно.')
            identity = self.call('login', usejournal=self.user, getcaps=1)
            if identity.get('username') != self.user or type(identity.get('userid')) is not int or identity['userid'] <= 0 or 'caps' not in identity:
                self.source['access']['status'] = 'unconfirmed'
                raise ExportError('ЖЖ не подтвердил ID и права управления сообществом. Выгрузка не начата.')
            self.journal_id = identity['userid']
        self.source['id'] = self.journal_id
        self.source['access']['status'] = 'verified'
        if self.session_ready:
            self.session_ready(self)

    def generate_session(self):
        cookie = self.call("sessiongenerate", expiration="short", ipfixed=1).get("ljsession")
        if not isinstance(cookie, str) or not cookie or any(c in cookie for c in "\r\n;"):
            raise ExportError("ЖЖ не выдал сессию для этого аккаунта.")
        self._cookie = cookie

    def managed_communities(self, *, confirm_empty=False):
        from ljarchive.sources import managed_communities
        if not self._cookie:
            self.generate_session()
        path = '/community/manage.bml'
        try:
            page = self._request('GET', path, headers={'Cookie': 'ljsession=' + self._cookie})
            # LJ can serve its sign-in form with HTTP 200 to an XML-RPC session.
            from ljarchive.web_session import LoginForm
            names = managed_communities(page) - {self.account}
            if not names and not re.search(rb'Site\.remote\s*=\s*\{[^}]*"username"\s*:\s*"[^"]+"', page):
                form = LoginForm()
                form.feed(page.decode('utf-8', errors='replace'))
                if form.token:
                    self.budget.event('step', 'livejournal', BASE_URL, message='ЖЖ вернул форму входа вместо списка сообществ.')
                    raise AuthenticationRequired('ЖЖ вернул форму входа.')
        except AuthenticationRequired:
            try:
                if not self.ensure_web_session(BASE_URL + path):
                    raise WebLoginRequired()
            except WebLoginRequired:
                raise AuthenticationRequired('ЖЖ не подтвердил вход для просмотра сообществ.') from None
            page = self._request('GET', path)
            names = managed_communities(page) - {self.account}
        if confirm_empty and not names:
            text = page.decode('utf-8', errors='replace')
            remote = re.search(r'\bSite\.remote\s*=\s*(\{)', text)
            try:
                identity = json.JSONDecoder().raw_decode(text[remote.start(1):])[0] if remote else {}
            except ValueError:
                identity = {}
            from ljarchive.fulltext import visible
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

    def journal_feed_pin(self):
        from ljarchive.feed_pin import page_pin
        from ljarchive.web_session import ready

        base = journal_base(self.user)
        def read(path, headers):
            raw = self._request('GET', path, base_url=base, headers=headers, attempts=1)
            return page_pin(raw, self.user, self.journal_id, self.account, requested_home=True)

        home = base + '/'
        signed = ready(self, home)
        for path in ('/', '/?style=mine'):
            if self.budget.limit is not None and self.budget.used >= self.budget.limit:
                break
            try:
                did = read(path, {} if signed else {'Cookie': 'ljsession=' + self._cookie})
            except AuthenticationRequired:
                if signed or not self.ensure_web_session(home):
                    return None
                signed = True
                did = read(path, {})
            if did is not None:
                return did
        return None

    def memories_page(self):
        """The owner's /memories/ page as the signed-in owner sees it: keywords and a JSON-RPC token."""
        from ljarchive.memories import memories_page
        if self.source['type'] != 'own':
            raise ExportError('Избранное сохраняется только в архиве своего журнала.')
        if not self._cookie:
            self.generate_session()
        base = journal_base(self.user)
        def read(headers):
            return memories_page(self._request('GET', '/memories/', base_url=base, category='personal', headers=headers))
        try:
            page = {**read({'Cookie': 'ljsession=' + self._cookie}), 'web': False}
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
