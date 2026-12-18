"""Retrieve LJ images in a separate, interactive Chrome/Edge session.

The browser manages site data in a dedicated local profile per LJ account.
"""
from __future__ import annotations

import base64
from collections import OrderedDict, deque
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from websockets.sync.client import connect
from websockets.protocol import State
from websockets.exceptions import WebSocketException

from .client import Cancelled, ExportError, RequestLimitReached

MAX_IMAGE = 20 * 1024 * 1024
# A body arrives in one message: base64 for images, JSON-escaped text for pages, where one byte
# of text can take six. The peer is the local browser and bodies are limited to MAX_IMAGE.
SOCKET_LIMIT = 7 * MAX_IMAGE
# A page's pictures wait in memory only until the entry is saved; older ones give way.
PAGE_IMAGE_CACHE = 96 * 1024 * 1024
# After the page itself has arrived, its pictures get this long to finish.
PAGE_IMAGE_SETTLE = 15
# Without pictures every file the page asks for is refused at once, so its load event follows quickly.
PAGE_SETTLE = 3
LIKES_URL = 'https://likes.services.livejournal.com/get'
API_METHODS = frozenset(('likes.get_user_list', 'profile.get_friends', 'memories.get_feed_items'))


def page_image(url):
    """Pictures a journal page may load: LJ's own image hosts over TLS, as the archive downloads them."""
    from .media import authenticated_image_host
    return authenticated_image_host(url)


def read_only_payload(url, payload):
    """POST bodies the browser may send: LJ's read-only API methods and the reaction counter query."""
    try:
        body = json.loads(payload)
    except (TypeError, ValueError):
        return False
    if url == 'https://www.livejournal.com/__api/':
        return (isinstance(body, list) and bool(body)
                and all(isinstance(item, dict) and item.get('method') in API_METHODS for item in body))
    if url == LIKES_URL:
        items = body.get('items') if isinstance(body, dict) else None
        return (set(body) == {'mode', 'items'} and body['mode'] == 0 and isinstance(items, list) and 0 < len(items) <= 50
                and all(isinstance(item, dict) and set(item) <= {'journal', 'item', 'thread'}
                        and {'journal', 'item'} <= set(item) and all(type(v) is int for v in item.values())
                        for item in items))
    return False


def safe_url(url):
    """Request evidence must not preserve SSO tokens in redirect queries."""
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.hostname or '', parts.path, '', ''))
    except ValueError:
        return ''


class BrowserLoginRequired(ExportError):
    def __init__(self):
        super().__init__('Проверьте вход в открытом окне ЖЖ и нажмите «Продолжить».')


class BrowserFailure(ExportError):
    def __init__(self, reason, trace=(), http_status=None):
        self.reason, self.trace, self.http_status = reason, list(trace), http_status
        message = {
            'browser_missing': 'Для загрузки через браузер установите Chrome или Edge.',
            'browser_start': 'Не удалось запустить Chrome или Edge.',
            'browser_profile': 'Не удалось открыть профиль браузера. Проверьте доступ к папке и закройте другие экземпляры Архива ЖЖ.',
            'browser_closed': 'Окно браузера закрыто. Повторите загрузку — окно ЖЖ откроется снова.',
            'browser_disconnected': 'Связь с браузером прервалась. Повторите загрузку — архив подключится к окну снова.',
            'browser_unresponsive': 'Браузер не отвечает. Повторите загрузку; если ошибка повторится, перезапустите «Архив ЖЖ».',
            'browser_timeout': 'Браузер не завершил запрос за 45 секунд.',
            'browser_network': 'Браузер сообщил об ошибке соединения.',
            'browser_dns': 'Не удалось определить адрес сервера.',
            'browser_login': 'Войдите в ЖЖ в окне браузера и повторите загрузку.',
            'browser_type': 'Браузер получил ответ неподходящего типа.',
            'browser_redirect': 'Браузер вернулся к уже запрошенному адресу.',
            'browser_large': 'Изображение превышает 20 МБ.',
            'browser_empty': 'Браузер получил пустой файл.',
            'browser_http': f'Браузер получил HTTP {http_status}.',
            'browser_address': 'Перенаправление на неподдерживаемый адрес остановлено.',
        }.get(reason, 'Ошибка получения файла через браузер.')
        super().__init__(message)


def browser_executable():
    candidates = []
    if os.name == 'nt':
        for root in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
            if os.environ.get(root):
                for suffix in ('Microsoft/Edge/Application/msedge.exe', 'Google/Chrome/Application/chrome.exe'):
                    candidates.append(Path(os.environ[root]) / suffix)
    else:
        candidates.extend(Path(p) for p in (
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
            '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
        ))
        for name in ('google-chrome', 'google-chrome-stable', 'microsoft-edge', 'chromium', 'chromium-browser'):
            path = shutil.which(name)
            if path:
                candidates.append(Path(path))
    return next((p for p in candidates if p.is_file()), None)


def debugging_endpoint(path):
    """Chromium may still hold its port file exclusively while starting on Windows."""
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
        if (len(lines) >= 2 and 1 <= int(lines[0]) <= 65535
                and re.fullmatch(r'/devtools/browser/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', lines[1])):
            return f'ws://127.0.0.1:{int(lines[0])}{lines[1]}'
    except (OSError, UnicodeError, ValueError):
        pass
    return None


class BrowserBridge:
    def __init__(self, account, profile_dir, *, executable=None, headless=False, validate_url=None,
                 login_url='https://www.livejournal.com/', page_image_url=None):
        # Overrides are for local integration tests, never accepted from HTTP.
        self.executable, self.headless, self.validate_url = executable, headless, validate_url
        self.login_url = login_url
        self.page_image_url = page_image_url or page_image
        # Pictures a journal page loaded from LJ image hosts, kept until the archive takes them.
        self.page_images, self.page_image_bytes = OrderedDict(), 0
        # Set by the running export: the pictures it saves and does not have yet. None loads no pictures.
        self.picture_wanted = None
        self._page_bytes = 0
        self.account, self.profile_dir = account, Path(profile_dir)
        self.process = self.socket = self.profile_lock = None
        self.target, self.confirmed = None, False
        # Reading tabs whose closing did not reach the browser; closed once it answers again.
        self.stray_targets = set()
        self.serial = 0
        self.events = deque()
        self.last_request = 0
        self.lock = threading.RLock()

    def _send(self, method, params=None, session=None):
        self.serial += 1
        packet = {'id': self.serial, 'method': method, 'params': params or {}}
        if session:
            packet['sessionId'] = session
        self.socket.send(json.dumps(packet))
        return self.serial

    def _call(self, method, params=None, session=None, timeout=5):
        try:
            wanted = self._send(method, params, session)
            deadline = time.monotonic() + timeout
            while True:
                packet = json.loads(self.socket.recv(timeout=max(.01, deadline - time.monotonic())))
                if packet.get('id') == wanted:
                    if 'error' in packet:
                        # The tab or window the command addressed no longer exists.
                        raise BrowserFailure('browser_closed')
                    return packet.get('result', {})
                if 'method' in packet:
                    self.events.append(packet)
                if time.monotonic() >= deadline:
                    raise BrowserFailure('browser_unresponsive')
        except BrowserFailure:
            raise
        except TimeoutError as exc:
            raise BrowserFailure('browser_unresponsive') from exc
        except Exception as exc:
            raise BrowserFailure(self._lost()) from exc

    def _lost(self):
        """Why a command failed: the browser exited (its window is gone) or only the connection ended."""
        if self._connected():
            return 'browser_closed'
        if not self.process:
            return 'browser_closed'
        try:
            # The browser drops the connection just before it exits.
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            return 'browser_disconnected'
        return 'browser_closed'

    def _close_strays(self):
        for target in list(self.stray_targets):
            try:
                self._call('Target.closeTarget', {'targetId': target})
            except BrowserFailure as exc:
                if exc.reason != 'browser_closed':
                    return  # Kept until the browser answers again.
            self.stray_targets.discard(target)

    def _connected(self):
        return bool(self.process and self.process.poll() is None and self.socket and self.socket.state == State.OPEN)

    def _connect(self, endpoint, open_timeout):
        # No keepalive: the browser is local, and a computer that sleeps longer than the ping
        # timeout would otherwise lose the connection while the browser and its window remain.
        return connect(endpoint, proxy=None, max_size=SOCKET_LIMIT, ping_interval=None, open_timeout=open_timeout)

    def _reconnect(self):
        """The browser still runs but its debugging connection ended: connect again and keep the window."""
        if not (self.process and self.process.poll() is None):
            return False
        endpoint = debugging_endpoint(self.profile_dir / 'DevToolsActivePort')
        if not endpoint:
            return False
        if self.socket:
            try:
                self.socket.close()
            except Exception:
                pass
        self.socket = None
        self.events.clear()
        try:
            self.socket = self._connect(endpoint, 5)
        except (OSError, WebSocketException, TimeoutError):
            return False
        self._close_strays()
        return self._connected()

    def _launch(self):
        if self._connected() or self._reconnect():
            return
        self.close()
        executable = self.executable or browser_executable()
        if not executable:
            raise BrowserFailure('browser_missing')
        from .proxy import archive_proxy
        proxy = archive_proxy()
        from .storage import exclusive_lock
        try:
            self.profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.profile_lock = exclusive_lock(self.profile_dir / 'archive-browser.lock')
        except OSError as exc:
            raise BrowserFailure('browser_profile') from exc
        args = [str(executable), '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
                '--user-data-dir=' + str(self.profile_dir), '--no-first-run', '--no-default-browser-check',
                '--disable-background-networking', '--disable-sync', '--no-startup-window']
        if proxy:
            args.append('--proxy-server=' + proxy)
        if self.headless:
            args.insert(1, '--headless=new')
        try:
            port_file = self.profile_dir / 'DevToolsActivePort'
            # A previous process may have left this file behind.
            port_file.unlink(missing_ok=True)
            self.process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL)
            # A cold Windows browser can take longer than subsequent launches.
            started = time.monotonic()
            deadline = started + 30
            endpoint_seen = False
            while time.monotonic() < deadline and self.process.poll() is None:
                endpoint = debugging_endpoint(port_file)
                if endpoint:
                    endpoint_seen = True
                    try:
                        self.socket = self._connect(endpoint, max(.01, min(2, deadline - time.monotonic())))
                        return
                    except (OSError, WebSocketException, TimeoutError):
                        pass  # The file can precede the listening debugging endpoint.
                time.sleep(.1)
        except Exception as exc:
            self.close()
            raise BrowserFailure('browser_start') from exc
        elapsed, returncode = time.monotonic() - started, self.process.poll()
        self.close()
        raise BrowserFailure('browser_start') from RuntimeError(
            f'Browser startup: {elapsed:.1f}s; exit={returncode}; endpoint_seen={endpoint_seen}')

    def ready(self, account):
        return bool(account == self.account and self.confirmed and self.process and self.process.poll() is None)

    def open_login(self, account):
        if account != self.account:
            raise BrowserFailure('browser_profile')
        with self.lock:
            self._launch()
            self.confirmed = False
            if self.target:
                try:
                    self._call('Target.activateTarget', {'targetId': self.target})
                    return
                except BrowserFailure:
                    self.target = None
            # The first window of a cold browser can take longer than later commands.
            self.target = self._call('Target.createTarget', {
                'url': self.login_url, 'newWindow': True,
            }, timeout=30)['targetId']
            for tab in self._call('Target.getTargets').get('targetInfos', []):
                if tab.get('type') == 'page' and tab.get('url') == 'about:blank' and tab['targetId'] != self.target:
                    self._call('Target.closeTarget', {'targetId': tab['targetId']})

    def confirm(self, account):
        with self.lock:
            if account != self.account or not self.process or self.process.poll() is not None or not self.target:
                self.open_login(account)
                raise BrowserLoginRequired()
            self.confirmed = True

    def forget(self, account):
        """The window no longer shows this account: the next task asks the reader to check the sign-in."""
        with self.lock:
            if account == self.account:
                self.confirmed = False
                self.page_images.clear()
                self.page_image_bytes = 0

    def take_page_image(self, account, url):
        """A picture the journal page already loaded: saved without another request."""
        from .media import image_url
        with self.lock:
            for key in dict.fromkeys(((account, url), (account, image_url(url)))):
                if key in self.page_images:
                    body, ext, trace = self.page_images.pop(key)
                    self.page_image_bytes -= len(body)
                    return body, ext, trace
        return None

    def release_pictures(self):
        """The task is over: pictures it did not take are not kept for the next one."""
        with self.lock:
            self.picture_wanted = None
            self.page_images.clear()
            self.page_image_bytes = 0

    def _keep_page_image(self, account, url, body, ext, trace):
        key = (account, url)
        if key in self.page_images:
            self.page_image_bytes -= len(self.page_images.pop(key)[0])
        self.page_images[key] = body, ext, trace
        self.page_image_bytes += len(body)
        while self.page_image_bytes > PAGE_IMAGE_CACHE and self.page_images:
            self.page_image_bytes -= len(self.page_images.popitem(last=False)[1][0])

    def image(self, account, url, referer, budget, cancel, category='images'):
        from .media import TYPES
        return self._document(account, url, referer, budget, cancel, category, TYPES)

    def document(self, account, url, referer, budget, cancel, category='videos'):
        """Read an authenticated page without executing its scripts or subrequests."""
        body, _, trace = self._document(account, url, referer, budget, cancel, category,
                                       {'text/html': '', 'application/json': '', 'text/plain': ''}, allow_empty=True)
        return body, trace

    def journal_page(self, account, url, budget, cancel, category, payload=None):
        """Use the interactive profile without extracting credentials or running page scripts.

        Without a request limit a post's page may load its pictures from LJ image hosts; they wait in
        take_page_image(). Listing pages show posts outside the task, so they load none. With a limit
        the posts come first and pictures are downloaded one by one."""
        if payload is not None and not read_only_payload(url, payload):
            raise BrowserFailure('browser_address')
        post = re.fullmatch(r'/[0-9]+\.html', urlsplit(url).path) is not None
        # FOAF is RDF and the userpic list is an Atom feed.
        types = dict.fromkeys(('text/html', 'application/json', 'text/plain', 'text/xml',
                               'application/xml', 'application/rdf+xml', 'application/atom+xml'), '')
        body, _, trace = self._document(account, url, '', budget, cancel, category, types,
                                        allow_empty=True, journal=True, payload=payload,
                                        capture=(payload is None and post and budget.limit is None
                                                 and self.picture_wanted is not None))
        return body, trace

    def _document(self, account, url, referer, budget, cancel, category, types, *, allow_empty=False,
                  journal=False, payload=None, capture=False):
        with self.lock:
            # A confirmed window whose connection ended (the computer slept) is reached again silently.
            if not self.ready(account) or not (self._connected() or self._reconnect()):
                self.open_login(account)
                raise BrowserLoginRequired()
            self._close_strays()
            from .media import TYPES, public_url
            def validate(address):
                if journal and not self.validate_url:
                    # Journal pages are limited to LiveJournal itself. The browser resolves the name; a local
                    # lookup would only fail on DNS hiccups or fake-IP VPN resolvers.
                    parsed = urlsplit(address)
                    if (parsed.scheme != 'https' or not (parsed.hostname or '').endswith('.livejournal.com')
                            or parsed.port not in (443, None) or parsed.username or parsed.password):
                        raise ValueError()
                    return
                (self.validate_url or public_url)(address)
            try:
                validate(url)
            except socket.gaierror as exc:
                raise BrowserFailure('browser_dns') from exc
            except (ValueError, OSError) as exc:
                raise BrowserFailure('browser_address') from exc
            target = self._call('Target.createTarget', {
                'url': 'about:blank', 'background': True,
            }, timeout=30)['targetId']
            trace, status, session = [], None, None
            try:
                session = self._call('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
                # The login window remains interactive. A download target only reads
                # an image: unexpected HTML must not start scripts, workers or sockets
                # outside Fetch interception and the request budget.
                # The first renderer command also waits for the new tab to start.
                self._call('Emulation.setScriptExecutionDisabled', {'value': True}, session, timeout=30)
                self._call('Network.enable', {'maxTotalBufferSize': 24 * 1024 * 1024,
                                              'maxResourceBufferSize': 22 * 1024 * 1024}, session)
                self._call('Network.setCacheDisabled', {'cacheDisabled': True}, session)
                self._call('Network.setBypassServiceWorker', {'bypass': True}, session)
                if allow_empty:
                    # Chrome's tab icon can start after document completion, as the
                    # interception session closes. Document reads never need this icon.
                    self._call('Network.setBlockedURLs', {'urls': ['*/favicon.ico']}, session)
                patterns = [{'urlPattern': '*', 'requestStage': 'Request'}]
                if capture:
                    patterns.append({'urlPattern': '*', 'resourceType': 'Image', 'requestStage': 'Response'})
                self._call('Fetch.enable', {'patterns': patterns}, session)
                # The load event comes once every file the page asked for has arrived or been refused.
                # Closing the tab earlier would end interception and let waiting requests go out
                # outside the request budget.
                self._call('Page.enable', {}, session)
                self._send('Page.navigate', {'url': url, 'referrer': referer or ''}, session)
                deadline, response_id, mime, visits = time.monotonic() + 45, None, '', {}
                # The page's own document: a page target's main frame shares its target ID.
                # Embedded frames (video players, inserted posts) are neither loaded nor read.
                main_requests, pictures, page, loaded = set(), {}, None, False
                self._page_bytes = 0
                while time.monotonic() < deadline:
                    if cancel.is_set():
                        raise Cancelled('Загрузка остановлена.')
                    try:
                        event = self.events.popleft() if self.events else json.loads(self.socket.recv(timeout=.2))
                    except TimeoutError:
                        continue
                    if event.get('sessionId') != session:
                        continue
                    method, p = event.get('method'), event.get('params', {})
                    if method == 'Fetch.requestPaused' and ('responseStatusCode' in p or 'responseErrorReason' in p):
                        self._picture_answer(account, p, pictures, budget, session)
                        if page is not None and loaded and not pictures:
                            return page
                    elif method == 'Page.loadEventFired':
                        loaded = True
                        if page is not None and not pictures:
                            return page
                    elif method == 'Fetch.requestPaused':
                        address, request_id = p['request']['url'], p['requestId']
                        if p.get('resourceType') == 'Image' and capture and p.get('frameId') == target:
                            self._picture_request(account, address, p, pictures, budget, session)
                            continue
                        # A direct image load needs only its document and redirects.
                        # Favicon, scripts, frames and login-page subresources are not downloads;
                        # nor is a refresh the page asks for once it has arrived.
                        if (p.get('resourceType') != 'Document' or p.get('frameId', target) != target
                                or page is not None):
                            self._send('Fetch.failRequest', {'requestId': request_id, 'errorReason': 'Aborted'}, session)
                            continue
                        try:
                            validate(address)
                        except socket.gaierror as exc:
                            raise BrowserFailure('browser_dns', trace, status) from exc
                        except (ValueError, OSError) as exc:
                            raise BrowserFailure('browser_address', trace, status) from exc
                        if payload is not None and (trace or address != url):
                            raise BrowserFailure('browser_redirect', trace, status)
                        visits[address] = visits.get(address, 0) + 1
                        if visits[address] > 2 or len(trace) >= 8:
                            raise BrowserFailure('browser_redirect', trace, status)
                        retry_at = budget.deadline_for(address)
                        wait = max(0, self.last_request + budget.delay - time.monotonic(), retry_at - time.time())
                        if wait:
                            if retry_at > time.time() and budget.before_host_wait:
                                budget.before_host_wait(address)
                            message = 'ЖЖ запросил паузу перед следующим запросом' if retry_at > time.time() else 'Пауза между запросами'
                            budget.progress(phase='waiting', message=message, retry_at=time.time() + wait)
                            deadline += wait
                            if cancel.wait(wait):
                                raise Cancelled('Загрузка остановлена.')
                        if time.monotonic() >= deadline:
                            break
                        budget.consume(category)
                        trace.append({'url': safe_url(address), 'transport': 'browser', 'http_status': None,
                                      'at': int(time.time())})
                        budget.progress(phase='running', message='Браузер: ' + safe_url(address))
                        command = {'requestId': request_id}
                        if payload is not None:
                            command.update(method='POST', postData=base64.b64encode(payload.encode()).decode('ascii'),
                                           headers=[{'name':'Content-Type', 'value':'text/plain;charset=UTF-8'}])
                        budget.event('request', category, address, method=command.get('method', 'GET'),
                                     transport='browser', request_url=safe_url(address))
                        self._send('Fetch.continueRequest', command, session)
                        self.last_request = time.monotonic()
                    elif method == 'Network.requestWillBeSent':
                        if p.get('type') != 'Document' or p.get('frameId', target) != target:
                            continue
                        main_requests.add(p.get('requestId'))
                        if p.get('redirectResponse'):
                            redirect = p['redirectResponse']
                            status = int(redirect['status'])
                            for item in reversed(trace):
                                if item['url'] == safe_url(redirect['url']):
                                    item['http_status'] = status
                                    break
                    elif (method == 'Network.responseReceived' and p.get('type') == 'Document'
                          and p.get('frameId', target) == target and page is None):
                        response_id, response = p['requestId'], p['response']
                        status, mime = int(response['status']), response.get('mimeType', '').lower()
                        if trace:
                            trace[-1].update(http_status=status, content_type=mime)
                        budget.event('response', category, url, http_status=status, transport='browser')
                        if status in (429, 503):
                            from .retry import backoff
                            retry_after = next((v for k, v in response.get('headers', {}).items() if k.lower() == 'retry-after'), None)
                            if retry_after is not None or status == 429:
                                retry_at = time.time() + backoff(0, retry_after, limited=status == 429)
                                budget.describe_wait(retry_at, 'http', category, response['url'], http_status=status,
                                                     server_delay=bool(retry_after))
                                budget.save_cooldown(budget.not_before)
                        if status >= 400:
                            raise BrowserFailure('browser_http', trace, status)
                        login = mime == 'text/html' and urlsplit(response['url']).path in ('/login.bml', '/login', '/login/onclick.bml')
                        if mime not in types or login:
                            raise BrowserFailure('browser_login' if login else 'browser_type', trace, status)
                        length = next((v for k, v in response.get('headers', {}).items() if k.lower() == 'content-length'), '')
                        if str(length).isdigit() and int(length) > MAX_IMAGE:
                            raise BrowserFailure('browser_large', trace, status)
                    elif method == 'Network.dataReceived' and p.get('requestId') == response_id and page is None:
                        if trace:
                            trace[-1]['bytes'] = trace[-1].get('bytes', 0) + p.get('dataLength', 0)
                            if trace[-1]['bytes'] > MAX_IMAGE:
                                raise BrowserFailure('browser_large', trace, status)
                    elif method == 'Network.loadingFinished' and p.get('requestId') == response_id and page is None:
                        result = self._call('Network.getResponseBody', {'requestId': response_id}, session)
                        body = base64.b64decode(result['body']) if result.get('base64Encoded') else result['body'].encode()
                        if not body and not allow_empty:
                            raise BrowserFailure('browser_empty', trace, status)
                        if len(body) > MAX_IMAGE:
                            raise BrowserFailure('browser_large', trace, status)
                        page = body, types[mime], trace
                        if loaded and not pictures:
                            return page
                        # The page is complete; its pictures still loading get a short, bounded wait.
                        deadline = min(deadline, time.monotonic() + (PAGE_IMAGE_SETTLE if capture else PAGE_SETTLE))
                    elif method == 'Network.loadingFailed' and p.get('requestId') in pictures:
                        pictures.pop(p['requestId'], None)
                        if page is not None and loaded and not pictures:
                            return page
                    elif (method == 'Network.loadingFailed' and p.get('type') == 'Document'
                          and p.get('requestId') in main_requests and page is None):
                        if trace:
                            # Only Chromium's error code, never an arbitrary server string.
                            code = p.get('errorText', '')
                            trace[-1]['network_error'] = code if code.startswith('net::ERR_') and len(code) < 100 else 'network_error'
                        raise BrowserFailure('browser_network', trace, status)
                if page is not None:
                    return page
                raise BrowserFailure('browser_timeout', trace, status)
            except (Cancelled, RequestLimitReached) as exc:
                exc.trace, exc.http_status = trace, status
                raise
            except BrowserFailure:
                raise
            except Exception as exc:
                raise BrowserFailure(self._lost(), trace, status) from exc
            finally:
                try:
                    self._call('Target.closeTarget', {'targetId': target})
                except BrowserFailure:
                    self.stray_targets.add(target)
                self.events.clear()

    def _picture_request(self, account, address, p, pictures, budget, session):
        """A picture of the page itself, from an LJ image host: counted, then read at the response."""
        request_id, network = p['requestId'], p.get('networkId') or p['requestId']
        # A redirect hop keeps the address the page asked for: the archive looks the picture up by it.
        hop = network in pictures
        # Already kept, already asked for by this page, unwanted, or its host asked for a pause:
        # the archive downloads it later in the usual way if it needs it.
        skip = not hop and ((account, address) in self.page_images or address in pictures.values()
                            or self.picture_wanted is None or not self.picture_wanted(address))
        if (self.page_image_url(address) and not skip and (hop or len(pictures) < 200)
                and budget.deadline_for(address) <= time.time()
                and self._page_bytes < PAGE_IMAGE_CACHE // 2
                and (budget.limit is None or budget.used < budget.limit)):
            budget.consume('images')
            budget.event('request', 'images', address, method='GET', transport='browser',
                         request_url=safe_url(address))
            pictures.setdefault(network, address)
            self._send('Fetch.continueRequest', {'requestId': request_id}, session)
        else:
            pictures.pop(network, None)
            self._send('Fetch.failRequest', {'requestId': request_id, 'errorReason': 'Aborted'}, session)

    def _picture_answer(self, account, p, pictures, budget, session):
        from .media import TYPES
        request_id, network = p['requestId'], p.get('networkId') or p['requestId']
        status = p.get('responseStatusCode')
        if isinstance(status, int) and 300 <= status < 400 and network in pictures:
            self._send('Fetch.continueRequest', {'requestId': request_id}, session)
            return
        address = pictures.pop(network, None)
        headers = {h.get('name', '').lower(): h.get('value', '') for h in p.get('responseHeaders') or []}
        if address and status in (429, 503):
            # The image host asked for a pause: later pictures from it wait, as downloads do.
            from .retry import backoff
            retry_after = headers.get('retry-after')
            if retry_after is not None or status == 429:
                budget.describe_wait(time.time() + backoff(0, retry_after, limited=status == 429), 'http', 'images',
                                     p['request']['url'], http_status=status, server_delay=retry_after is not None)
                budget.save_cooldown(budget.not_before)
        mime = headers.get('content-type', '').split(';', 1)[0].strip().lower()
        length = headers.get('content-length', '')
        # Without a declared size the body could exceed one protocol message and end the connection:
        # such a picture is downloaded on its own later, with its size counted as it arrives.
        if address and status == 200 and mime in TYPES and length.isdigit() and int(length) <= MAX_IMAGE:
            try:
                result = self._call('Fetch.getResponseBody', {'requestId': request_id}, session)
                body = base64.b64decode(result['body']) if result.get('base64Encoded') else result['body'].encode()
            except (BrowserFailure, KeyError, ValueError):
                body = b''
            if 0 < len(body) <= MAX_IMAGE:
                self._page_bytes += len(body)
                # Loaded with the journal page: no request of its own.
                trace = [{'url': safe_url(address), 'transport': 'browser', 'with_page': True, 'http_status': status,
                          'content_type': mime, 'bytes': len(body), 'at': int(time.time())}]
                self._keep_page_image(account, address, body, TYPES[mime], trace)
        self._send('Fetch.continueRequest', {'requestId': request_id}, session)

    def close(self):
        with self.lock:
            if self.socket:
                try:
                    self._call('Browser.close', timeout=2)
                except BrowserFailure:
                    pass
                self.socket.close()
            if self.process:
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=3)
            if self.profile_lock:
                self.profile_lock.close()
            self.socket = self.process = self.profile_lock = None
            self.target, self.confirmed = None, False
            self.stray_targets.clear()
            self.events.clear()
            self.page_images.clear()
            self.page_image_bytes = 0
