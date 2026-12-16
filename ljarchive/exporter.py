from __future__ import annotations

import json
import threading
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import time

from .comment_state import IDENTITY_FIELDS
from .legacy_text import unresolved_entries, encoding_issue
from .client import HTTPRateLimited, APIRateLimited, APIError, AccountChanged, AuthenticationRequired, Cancelled, ExportError, IncompleteData, InvalidCredentials, JournalNotFound, LiveJournalClient, RequestBudget, RequestLimitReached, username
from .storage import Store, atomic_write, dumps
from .comment_state import DELETED
from .entries import is_repost
from .sources import bind_source
from .retry import SourceCoolingDown, bind_cooldown_checkpoint, login_cooldowns
from .gaps import ATTEMPTS, RETRIES, closed, fail, reopen


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_entry_limit(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 50:
        raise ExportError("Число последних записей должно быть от 1 до 50.")
    return value


def archive_slug(user, entry_limit):
    return user if entry_limit is None else f"{user}-latest-{entry_limit}"


def normalize_thread(nodes, entry_id):
    """Convert the getcomments protocol's display IDs to archive IDs, iteratively."""
    result, users, stack = [], {}, list(reversed(nodes))
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            raise ExportError("ЖЖ вернул некорректный комментарий.")
        try:
            cid = int(node["dtalkid"]) // 256
            parent = int(node.get("parentdtalkid", 0)) // 256 if "parentdtalkid" in node else int(node.get("parenttalkid", 0))
            poster = int(node.get("posterid", node.get("userid", 0)) or 0)
            if cid <= 0:
                raise ValueError()
        except (KeyError, ValueError, TypeError) as exc:
            raise ExportError("ЖЖ вернул комментарий без корректного ID.") from exc
        item = {"id": cid, "jitemid": entry_id, "parentid": parent, "posterid": poster,
                "state": node.get("state") or "A", "subject": node.get("subject", ""),
                "date": node.get("datepost", ""), "props": node.get("props", {}),
                "dtalkid": int(node["dtalkid"])}
        for key in ("userpic", "poster_userpic_url", "datepostunix", "is_show", "is_loaded", *IDENTITY_FIELDS):
            if key in node:
                item[key] = node[key]
        if "body" in node and node["body"] is not None:
            item["body"] = node["body"]
        elif item["state"] not in DELETED and node.get("is_loaded", node.get("_loaded")) in (1, "1", True):
            item["body"] = ""
        name = node.get("postername", node.get("user"))
        if not poster and isinstance(name, str) and name:
            item['user'] = name
        if poster and isinstance(name, str) and name:
            users[poster] = name
        children = node.get("children") or []
        if not isinstance(children, list):
            raise ExportError("ЖЖ вернул некорректную ветку комментариев.")
        result.append(item)
        stack.extend(reversed(children))
    return result, users


def reader_thread(nodes, eid, dtalkid):
    """Restrict a targeted answer to the requested node and its descendants."""
    items, users = normalize_thread(nodes, eid)
    root = dtalkid // 256
    if not any(c['dtalkid'] == dtalkid for c in items):
        return [], {}
    children = defaultdict(set)
    stack = [(node, 0) for node in nodes]
    while stack:
        node, parent = stack.pop()
        tid = int(node['dtalkid'])
        if tid % 256 != dtalkid % 256:
            continue
        cid = tid // 256
        if parent:
            children[parent].add(cid)
        stack.extend((child, cid) for child in node.get('children') or [])
    for c in items:
        if c['dtalkid'] % 256 == dtalkid % 256:
            children[c['parentid']].add(c['id'])
    included, pending = set(), [root]
    while pending:
        cid = pending.pop()
        if cid not in included:
            included.add(cid)
            pending.extend(children.get(cid, ()))
    branch = [c for c in items if c['id'] in included and c['dtalkid'] % 256 == dtalkid % 256]
    return branch, {c['posterid']: users[c['posterid']] for c in branch if c['posterid'] in users}


def recent_window(entries):
    """Entries older than the latest selection merely left it; only gaps inside it are entries LJ no longer returns.

    LJ orders a community by posting time and a personal journal by entry date, so an entry must be inside the
    window by both to count as missing."""
    key = lambda entry, field: (entry.get(field) or entry['eventtime'], int(entry['itemid']))
    bounds = {field: min(key(e, field) for e in entries) for field in ('eventtime', 'logtime')}
    return lambda entry: all(key(entry, field) >= bound for field, bound in bounds.items())


class Exporter:
    reaction_checkpoint = "trial_reaction_counts"

    def __init__(self, folder: Path | Store, client: LiveJournalClient, *, images=True, progress=None, entry_limit=None, account=False, messages=False, videos=False, include_comments=True, defer_activitystreams=None, memories=False):
        self.client, self.images = client, images
        self.web = getattr(client, 'web', None)
        self.reader = getattr(client, 'source', {}).get('type') in ('reader', 'public')
        self.include_comments = include_comments
        self.videos = videos
        self.progress = progress or (lambda **kwargs: None)
        self.entry_limit = validate_entry_limit(entry_limit)
        self.material_sources = {}
        self.reaction_queue = []
        self.reactions_deferred = False
        self.denied_discussions = set()
        self.resource_checked_at = None
        self._store = folder if isinstance(folder, Store) else None
        self.folder = folder.folder if isinstance(folder, Store) else Path(folder)
        if self._store is None and (self.folder / 'archive.sqlite3').is_file():
            self._store = Store(self.folder, defer_migrations=True)
        self.defer_activitystreams = defer_activitystreams
        self.account, self.messages = account, messages
        self.memories = memories and getattr(client, 'source', {}).get('type', 'own') == 'own'

    @property
    def store(self):
        if self._store is None:
            self._store = Store(self.folder)
        elif self._store._lock:
            self._store.initialize()
        return self._store

    def login_for_export(self):
        if hasattr(self.client, 'not_before'):
            login_cooldowns(self.client, self.folder, self._store)
        self.progress(phase='login', message='Открываем журнал…' if self.web and self.web.anonymous else 'Входим в ЖЖ и проверяем доступ…')
        try:
            self.client.login()
        except (InvalidCredentials, Cancelled):
            raise
        except ExportError as exc:
            if self.web and not isinstance(exc, RequestLimitReached):
                # A failed web login must not reset a previous job or create an empty archive.
                raise
            # A missing journal, denied capability or exhausted budget has its
            # own existing report/resume path. Keep its original exception.
            return exc
        return None

    def update(self, phase, message, **extra):
        self.progress(phase=phase, message=message, **self.store.counts(), **extra)

    def retry_missing(self, operation, label):
        # HTTP failures already have their own retry policy. A partial successful response
        # gets RETRIES more passes over what is still missing, with no local pause: only a
        # delay requested by the server applies. Each gap counts its own
        # attempts across runs and is closed after the last one, so the passes are finite.
        for attempt in range(ATTEMPTS):
            self.client.check()
            if attempt:
                self.update("retrying", f"Повторяем недополученное: {label} · повтор {attempt} из {RETRIES}")
            try:
                return operation()
            except IncompleteData:
                if attempt == ATTEMPTS - 1:
                    raise

    def access_issues(self):
        # Missing rights are not a gap in LJ's answer: the user can update under another account.
        capabilities = (getattr(self.client, "source", None) or {}).get("capabilities", {})
        if self.include_comments and capabilities.get("comments") == "denied":
            return ["У аккаунта нет доступа к комментариям этого журнала. Записи сохранены; обновите архив под аккаунтом с доступом."]
        return []

    def media(self):
        from .media import Media
        if getattr(self, "_media", None) is None:
            self._media = Media(self.store.folder, self.images, self.client.cancel,
                                getattr(self.client, "budget", None), client=self.client)
            self._media.load_state(self.store)
            browser = getattr(self.client, 'browser_reader', None)
            if browser is not None:
                browser.picture_wanted = self.picture_wanted
        return self._media

    def picture_wanted(self, url):
        """A post's page loads only pictures this task saves and does not have yet."""
        from .media import USERPIC_HOSTS
        media = self._media
        if not self.images and urlsplit(url).hostname not in USERPIC_HOSTS:
            return False
        # A post may name a picture over HTTP; the browser asks for it over HTTPS.
        for key in dict.fromkeys((url, 'http://' + url[8:] if url.startswith('https://') else url)):
            if media.mapping.get(key) or closed(media.errors.get(key)):
                return False
        return True

    def release_browser_pictures(self):
        browser = getattr(self.client, 'browser_reader', None)
        if browser is not None and hasattr(browser, 'release_pictures'):
            browser.release_pictures()

    def refresh_feed_pin(self, *, before_posts):
        source = getattr(self.client, 'source', {}) or {}
        if source.get('access', {}).get('status') != 'verified' or not hasattr(self.client, 'journal_feed_pin'):
            return
        budget = self.client.budget
        # Limited runs spend their requests on archive content first.
        if before_posts != (budget.limit is None):
            return
        if budget.limit is not None and budget.used >= budget.limit:
            return
        self.update('posts', 'Проверяем верхнюю запись журнала…')
        try:
            did = self.client.journal_feed_pin()
        except Cancelled:
            raise
        except ExportError:
            return  # A private or unreadable journal page supplies no new observation.
        with self.store.db:
            self.store.observe_feed_pin(did)

    def reactions(self, *, entry_ids=None, checkpoint="trial_reaction_counts"):
        from .reactions import capture_reactions
        def capture():
            complete = capture_reactions(self.store, self.client, self.progress,
                                         entry_ids=entry_ids, checkpoint=checkpoint, include_comments=self.include_comments)
            if not complete and self.store.get("reaction_retryable"):
                raise IncompleteData("Не все реакции или имена авторов получены. Можно продолжить загрузку.")
            return complete
        return self.retry_missing(capture, "реакции")

    def posts(self):
        if self.web:
            from .web_export import posts
            return posts(self)
        store = self.store
        if self.entry_limit is not None:
            return self.recent_posts()
        if not store.get("days_loaded"):
            self.update("posts", "Получаем календарь всех записей…")
            response = self.client.call("getdaycounts")
            if "daycounts" not in response or not isinstance(response["daycounts"], list):
                raise ExportError("ЖЖ не вернул календарь записей.")
            with store.db:
                for day in response["daycounts"]:
                    date = datetime.strptime(day["date"], "%Y-%m-%d").strftime("%Y-%m-%d")
                    store.db.execute("INSERT OR REPLACE INTO days(day,expected) VALUES (?,?)",
                                     (date, int(day["count"])))
                store.set("days_loaded", True)
        days = store.db.execute("SELECT * FROM days ORDER BY day").fetchall()
        total = len(days)
        for index, day in enumerate(days):
            self.client.check()
            if day["done"]:
                continue
            self.update("posts", f"Записи за {day['day']} · день {index + 1} из {total}",
                        completed=index, total=total)
            year, month, date = map(int, day["day"].split("-"))
            response = self.client.call("getevents", selecttype="day", year=year, month=month, day=date,
                                        lineendings="unix", noprops=0, prefersubject=0, truncate=0)
            if "events" not in response or not isinstance(response["events"], list):
                raise ExportError("ЖЖ не вернул список записей за день.")
            entries = response["events"]
            if any(not isinstance(e, dict) or "event" not in e or "itemid" not in e or
                   not isinstance(e.get("eventtime"), str) for e in entries):
                raise ExportError("ЖЖ вернул запись без текста, даты или ID. Этот день не отмечен завершённым.")
            ids = {int(e["itemid"]) for e in entries}
            with store.db:
                for entry in entries:
                    store.save_entry(entry)
                # A truncated day remains pending, never silently considered complete.
                valid_day = len(ids) == day["expected"] and all(e["eventtime"][:10] == day["day"] for e in entries)
                store.db.execute("UPDATE days SET done=? WHERE day=?", (valid_day, day["day"]))
            atomic_write(self.folder / "raw" / f"posts-{day['day']}.json", dumps(response))
        # In rare journals a day exceeds the server's getevents limit. Discover exact IDs
        # through syncitems, then fetch missing records individually.
        if store.db.execute("SELECT 1 FROM days WHERE done=0").fetchone():
            self.reconcile_posts()
        with store.db:
            store.set("posts_done", not bool(store.db.execute("SELECT 1 FROM days WHERE done=0").fetchone()))

    def recent_posts(self):
        store = self.store
        if store.get("posts_done"):
            if self.reader:
                self.selected_ids = set(store.get('recent_ids', []))
            return
        self.update("posts", f"Получаем последние {self.entry_limit} записей…")
        response = self.client.call("getevents", selecttype="lastn", howmany=self.entry_limit,
                                    lineendings="unix", noprops=0, prefersubject=0, truncate=0)
        entries = response.get("events")
        if not isinstance(entries, list) or any(not isinstance(e, dict) or "itemid" not in e or
                "event" not in e or not isinstance(e.get("eventtime"), str) for e in entries):
            raise ExportError("ЖЖ не вернул корректный список последних записей.")
        entries = sorted({int(e["itemid"]): e for e in entries}.values(),
                         key=lambda e: (e["eventtime"], int(e["itemid"])), reverse=True)[:self.entry_limit]
        expected = len(entries) if self.reader else self.entry_limit
        replacing = store.get("refresh_recent", False)
        if len(entries) < expected:
            if not replacing:
                # Even a first, incomplete selection is useful if the calendar request fails.
                with store.db:
                    for entry in entries:
                        store.save_entry(entry)
            calendar = self.client.call("getdaycounts", refresh=True).get("daycounts")
            if not isinstance(calendar, list):
                raise ExportError("ЖЖ вернул меньше запрошенных записей; проверить размер журнала не удалось.")
            expected = min(expected, sum(int(d["count"]) for d in calendar))
        complete = len(entries) == expected
        if complete or not replacing:
            with store.db:
                if complete:
                    ids = [entry['itemid'] for entry in entries]
                    if self.reader:
                        self.selected_ids = set(ids)
                        store.set('recent_ids', ids)
                        store.mark_absent_entries(self.selected_ids, within=recent_window(entries) if len(entries) >= self.entry_limit else None)
                    else:
                        store.retain_recent_entries(ids)
                    if replacing and self.include_comments:
                        statuses = store.get('entry_comments', {})
                        for eid in ids:
                            statuses.pop(str(eid), None)
                        store.set('entry_comments', statuses)
                    store.set("refresh_recent", False)
                for entry in entries:
                    store.save_entry(entry)
                store.set("recent_expected", expected)
                store.set("posts_done", complete)
            atomic_write(self.folder / "raw" / "recent-posts.json", dumps(response))
        if not complete:
            raise IncompleteData(f"Запрошены последние {expected} записей, ЖЖ вернул {len(entries)}.")

    @staticmethod
    def excluded_reader_ids(items):
        return {item['id'] for item in items if item['state'] in ('D', 'X', 'S') or item.get('is_show') in (False, '0')}

    def listed_stubs(self, items):
        return {item['id'] for item in items if 'body' not in item} - self.excluded_reader_ids(items)

    def reader_gaps(self, entry, status):
        seen = set(status.get('seen_ids', ()))
        stubs = set(status.get('listed_stubs', ()))
        visible = 0
        missing_text = set()
        for c in self.store.comments(int(entry['itemid'])):
            cid = c['id']
            if cid not in seen or c.get('source_status') in ('not_returned', 'hidden_from_reader'):
                continue
            if c.get('state') in DELETED:
                # LJ can still list an approved stub that the web page marks as deleted.
                if cid in stubs and (c.get('deletion') or {}).get('evidence') == 'web:Site.page.comments.deleted:D':
                    visible += 1
                continue
            if c.get('state') != 'S':
                visible += 1
            if 'body' not in c or c.get('source_status') == 'body_not_returned':
                missing_text.add(cid)
        return max(0, int(entry.get('reply_count') or 0) - visible), missing_text

    def discussion_complete(self, entry, status):
        if is_repost(entry):
            return True
        if self.reader:
            short, texts = self.reader_gaps(entry, status)
            return not short and not texts
        store, eid = self.store, int(entry["itemid"])
        seen = set(status.get("seen_ids", []))
        records = [c for c in store.comments(eid) if c["id"] in seen]
        missing_bodies = any(("body" not in c or c.get("source_status") == "body_not_returned")
                             and c.get("state") not in DELETED
                             and not (self.reader and c.get("source_status") == "hidden_from_reader")
                             for c in records)
        expected = int(entry.get("reply_count", 0) or 0)
        live = sum(c['state'] not in DELETED for c in records) if self.web else len(seen)
        short = live < expected
        missing_screened = entry.get("props", {}).get("hasscreened") in (1, "1", True) and not any(
            c.get("state") == "S" for c in records)
        return not (missing_bodies or missing_screened or short)

    def review_saved_reader_discussion(self, entry, status, statuses):
        # 0.9.10 cleared seen_ids after a short read. Reuse its validated raw
        # pages only for an exhausted count/text error, never for failed paging.
        eid = int(entry['itemid'])
        if status.get('error') != f'Не все комментарии к записи #{eid} получены.':
            return
        seen, stubs, targets, older_threads = set(), set(), {}, set()
        try:
            pages = int(status['pages'])
            if pages < 1:
                return
            for page in range(1, pages + 1):
                raw = self.folder / 'raw' / f'comments-{eid}-page-{page}.json'
                data = json.loads(raw.read_text(encoding='utf-8'))
                if int(data['page']) != page or int(data['pages']) != pages or not isinstance(data['comments'], list):
                    return
                items, _ = normalize_thread(data['comments'], eid)
                ids = {c['id'] for c in items}
                if not ids - seen:
                    return
                seen.update(ids)
                page_mtime = raw.stat().st_mtime_ns
                targets.update({c['id']: (c['dtalkid'], page_mtime) for c in items if 'body' not in c})
                stubs.update(self.listed_stubs(items))
                stubs.difference_update(self.excluded_reader_ids(items))
            # A targeted reply may have subsequently returned an explicit API
            # tombstone. Only retain web deletions that both API views listed.
            for cid, (tid, page_mtime) in targets.items():
                raw = self.folder / 'raw' / f'comments-{eid}-thread-{cid}.json'
                if raw.is_file():
                    nodes = json.loads(raw.read_text(encoding='utf-8'))['comments']
                    items, _ = reader_thread(nodes, eid, tid)
                    if raw.stat().st_mtime_ns >= page_mtime:
                        # Only a branch from this pass may supply additional replies.
                        stubs.update(self.listed_stubs(items) - seen)
                        seen.update(c['id'] for c in items)
                    elif any(c['id'] not in seen for c in items):
                        older_threads.add(tid)
                    stubs.difference_update(self.excluded_reader_ids(items))
        except (KeyError, TypeError, ValueError, AttributeError, OSError, ExportError):
            return
        stored = {row[0] for row in self.store.db.execute('SELECT id FROM comments WHERE entry_id=?', (eid,))}
        if not seen <= stored:
            return
        checked = {'seen_ids': sorted(seen), 'listed_stubs': sorted(stubs)}
        short, texts = self.reader_gaps(entry, checked)
        if not short and not texts:
            reopen(status)
            status.update(checked, done=True, checked_live_count=True)
            status.pop('error', None)
            with self.store.db:
                self.store.mark_absent_comments(eid, seen)
                self.store.set('entry_comments', statuses)

        elif short and older_threads:
            # Older fetches cannot prove that their additional children are still
            # present. Recheck those branches once without restarting pagination.
            status.update(checked, closed=False, listing_complete=True, recheck_old_count=True,
                          recheck_threads=sorted(older_threads))
        elif texts and not short:
            status.update(checked, gap_reason='missing_text', error='ЖЖ не отдал текст комментария.')

    def recent_comments(self):
        from .resources import estimate
        store = self.store
        check_at = time.monotonic()
        if self.resource_checked_at is None or check_at - self.resource_checked_at >= 60:
            self.progress(resources=estimate(store, comments=self.include_comments, selected=getattr(self, "selected_ids", None)))
            self.resource_checked_at = check_at
        statuses = store.get("entry_comments", {})
        incomplete = []
        entries = sorted(store.entries(), key=lambda e: (e.get("eventtime", ""), int(e["itemid"])))
        selected = getattr(self, "selected_ids", None)
        if selected is not None:
            entries = [e for e in entries if int(e["itemid"]) in selected]
        for entry in entries:
            self.client.check()
            eid = int(entry["itemid"])
            status = statuses.setdefault(str(eid), {"next_page": 1, "done": False})
            if not self.include_comments:
                # Switching comments off affects only discussions never read; saved ones and their gaps stay as they
                # are, even when an earlier interrupted refresh reset their status.
                if not (status.get("done") or status.get("seen_ids") or status.get("error")
                        or store.db.execute("SELECT 1 FROM comments WHERE entry_id=? LIMIT 1", (eid,)).fetchone()):
                    statuses[str(eid)] = {"done": True, "skipped": "not_requested"}
                continue
            if status.get("skipped") == "not_requested":
                status = statuses[str(eid)] = {"next_page": 1, "done": False}
            if (self.reader and status.get("done") and not status.get("skipped")
                    and not status.get("checked_live_count") and "seen_ids" in status):
                if self.discussion_complete(entry, status):
                    status["checked_live_count"] = True
                else:
                    status = statuses[str(eid)] = {"next_page": 1, "done": False}
            if status.get("done") and (not is_repost(entry) or status.get("skipped") == "repost"):
                continue
            if closed(status):
                if self.reader and not status.get('reader_listing_checked'):
                    self.review_saved_reader_discussion(entry, status, statuses)
                    status['reader_listing_checked'] = True
                if closed(status) or status.get('done'):
                    continue
            if eid in self.denied_discussions:
                incomplete.append(eid)
                continue
            try:
                self.discussion(entry, status, statuses)
                if status.get("done"):
                    status.pop("error", None)
            except (IncompleteData, APIError, AuthenticationRequired) as exc:
                if isinstance(exc, APIError) and exc.code not in (203, 300):
                    raise
                status.update(done=False, error=str(exc), next_page=min(status.get("next_page", 1), max(1, status.get("pages", 1))))
                if isinstance(exc, (APIError, AuthenticationRequired)):
                    status["gap_reason"] = "denied"
                    self.denied_discussions.add(eid)
                    # A refusal concerns the account's rights, not LJ's answer: never closed by counting.
                    incomplete.append(eid)
                else:
                    fail(status)
                    if not closed(status):
                        incomplete.append(eid)
            finally:
                with store.db:
                    store.set("entry_comments", statuses)
                self.update("comments", f"Запись #{eid}: " + ("комментарии сохранены" if status.get("done") else "есть пропуски"),
                            entry_id=eid)
                self.index_entry_materials(entry)
            if self.materials_now():
                # Pictures of the comments just read, while the page's own copies are still at hand.
                self.entry_pictures(entry, 'comments')
        with store.db:
            store.set("entry_comments", statuses)
            store.set("meta_done", True)
            store.set("bodies_done", not incomplete)
        if incomplete:
            raise IncompleteData(f"Не подтверждена полнота обсуждений: {len(incomplete)}. Остальные записи обработаны; пропуски сохранены для повтора.")

    def discussion(self, entry, status, statuses):
        store, eid = self.store, int(entry["itemid"])
        if is_repost(entry):
            status.clear()
            status.update(done=True, scope="original-journal", skipped="repost", seen_ids=[])
            with store.db:
                store.set("entry_comments", statuses)
            return
        page = max(1, int(status.get("next_page", 1)))
        while not status.get('listing_complete'):
            self.update("comments", f"Комментарии к записи #{eid} · страница {page}", entry_id=eid,
                        comment_page=page, comment_pages=status.get("pages"))
            if self.web:
                from .web_export import discussion
                response = discussion(self, entry, page)
            else:
                response = self.client.call("getcomments", journal=self.client.user, itemid=eid,
                                        page=page, page_size=500, expand_strategy="expand_all", format="thread", extra=1)
            nodes = response.get("comments")
            if not isinstance(nodes, list):
                raise IncompleteData(f"ЖЖ не вернул список комментариев к записи #{eid}.")
            try:
                items, users = normalize_thread(nodes, eid)
            except ExportError as exc:
                raise IncompleteData(str(exc)) from exc
            atomic_write(self.folder / "raw" / f"comments-{eid}-page-{page}.json", dumps(response))
            self.save_thread(items, users)
            seen_before = set(status.get("seen_ids", []))
            status["seen_ids"] = sorted(seen_before | {int(c["id"]) for c in items})
            # Persist received data and the retry cursor even when pagination is broken.
            with store.db:
                store.set("entry_comments", statuses)
            try:
                pages, returned_page = int(response["pages"]), int(response["page"])
                if any(type(response[k]) not in (int, str) for k in ("pages", "page")) or pages < 0 or (pages and page > pages):
                    raise ValueError()
                if returned_page != page and not (pages == 0 and returned_page == 0 and not items):
                    raise ValueError()
                if pages == 0 and items:
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                # LJ may omit pagination for an explicitly empty discussion.
                if page == 1 and not items and entry.get("reply_count") in (0, "0") and self.discussion_complete(entry, status):
                    pages = 0
                    status["pagination"] = "empty-discussion"
                else:
                    raise IncompleteData(f"ЖЖ не подтвердил номер/число страниц комментариев к записи #{eid}. Тексты сохранены; запись отложена.") from None
            if not items and page < pages:
                raise IncompleteData(f"Пустая страница комментариев к записи #{eid} до конца списка.")
            current_ids = {int(c["id"]) for c in items}
            valid_ids = set(status.get("valid_seen_ids", status.get("last_valid_ids", [])))
            if page > 1 and items and status.get("last_valid_page") != page and not (current_ids - valid_ids):
                raise IncompleteData(f"ЖЖ повторяет страницу комментариев к записи #{eid}. Запись отложена.")
            status.update(pages=pages, next_page=page if page >= pages else page + 1, last_valid_page=page, last_valid_ids=sorted(current_ids), valid_seen_ids=sorted(valid_ids | current_ids))
            if self.reader:
                stubs = set(status.get('listed_stubs', ())) - current_ids
                status['listed_stubs'] = sorted(stubs | self.listed_stubs(items))
            if page >= pages:
                if self.reader:
                    status.update(listing_complete=True, seen_ids=status['valid_seen_ids'])
                break
            with store.db:
                store.set("entry_comments", statuses)
            page += 1
        self.finish_discussion(entry, status, statuses)

    def finish_discussion(self, entry, status, statuses):
        store, eid = self.store, int(entry['itemid'])
        missing = self.missing_comment_bodies(eid)
        if self.web:
            # Expand a parent before its descendants, in the order shown by LJ.
            order = {cid: i for i, cid in enumerate(status.get('web_order', []))}
            missing.sort(key=lambda c: order.get(c['id'], len(order)))
        forced = set(status.get('recheck_threads', ()))
        seen = set(status['seen_ids'])
        queue = deque(c for c in missing if c['id'] in seen)
        queued = {c['id'] for c in queue}
        queue.extend({'id': tid // 256, 'dtalkid': tid} for tid in sorted(forced) if tid // 256 not in queued)
        queued.update(tid // 256 for tid in forced)
        checked = set(status.get('expanded_stubs', ()))
        while queue:
            item = queue.popleft()
            if item['id'] not in seen or item['id'] in checked or not item.get('dtalkid'):
                continue
            if item['dtalkid'] not in forced:
                loaded = store.db.execute("SELECT json_type(payload,'$.body'),json_extract(payload,'$.source_status'),json_extract(payload,'$.state') FROM comments WHERE id=?", (item['id'],)).fetchone()
                if (loaded[2] in DELETED or loaded[1] == 'hidden_from_reader'
                        or (loaded[0] is not None and loaded[1] != 'body_not_returned')):
                    continue
            self.update("comments", f"Разворачиваем комментарий #{item['id']} к записи #{eid}…", entry_id=eid)
            if self.web:
                from .web_export import discussion
                expanded = discussion(self, entry, 1, item['dtalkid'])
            else:
                expanded = self.client.call("getcomments", journal=self.client.user, itemid=eid,
                                        dtalkid=item["dtalkid"], page=1, page_size=500,
                                        expand_strategy="expand_all", format="thread", extra=1)
            if not isinstance(expanded.get("comments"), list):
                raise IncompleteData("ЖЖ не вернул развёрнутую ветку.")
            atomic_write(self.folder / "raw" / f"comments-{eid}-thread-{item['id']}.json", dumps(expanded))
            try:
                if self.reader:
                    expanded_items, expanded_users = reader_thread(expanded["comments"], eid, item['dtalkid'])
                else:
                    expanded_items, expanded_users = normalize_thread(expanded["comments"], eid)
            except ExportError as exc:
                raise IncompleteData(str(exc)) from exc
            self.save_thread(expanded_items, expanded_users)
            if item['dtalkid'] in forced:
                forced.remove(item['dtalkid'])
                status['recheck_threads'] = sorted(forced)
            if self.reader:
                for child in expanded_items:
                    if (child['id'] not in queued and 'body' not in child and child['state'] not in DELETED
                            and child.get('is_show') not in (False, '0')):
                        queued.add(child['id'])
                        queue.append(child)
            returned = {c['id'] for c in expanded_items}
            new_stubs = self.listed_stubs(expanded_items) - seen if self.reader else set()
            seen.update(returned)
            status['seen_ids'] = sorted(seen)
            if self.reader and item['id'] in returned:
                checked.add(item['id'])
                status['expanded_stubs'] = sorted(checked)
                # An explicit API tombstone cannot satisfy the visible count.
                status['listed_stubs'] = sorted((set(status.get('listed_stubs', ())) | new_stubs) -
                                                self.excluded_reader_ids(expanded_items))
        web_answered = True
        if queued and not self.web:
            web_answered = self.check_web_deletions(entry, status, statuses, self.missing_comment_bodies(eid))
        if not self.reader and not self.web:
            self.confirm_deleted(eid, status)
        if self.reader:
            short, texts = self.reader_gaps(entry, status)
            status.update(done=not short and not texts, checked_live_count=not short and not texts, reader_listing_checked=True)
            if short and status.get('recheck_old_count'):
                status.update(closed=True, error=f'Не все комментарии к записи #{eid} получены.')
            if texts and not short:
                status['gap_reason'] = 'missing_text'
                status['error'] = 'ЖЖ не отдал текст комментария.'
                if texts <= checked and web_answered:
                    status.update(closed=True, closed_at=now())
                else:
                    # Retry only unanswered branches. An interruption is not an answer.
                    raise IncompleteData(status['error'])
        else:
            status['done'] = self.discussion_complete(entry, status)
        for key in ('web_order', 'listing_complete', 'expanded_stubs', 'web_checked_ids', 'recheck_old_count', 'recheck_threads'):
            status.pop(key, None)
        with store.db:
            store.set("userpic_comments_requested", sorted(set(store.get("userpic_comments_requested", [])) | {eid}))
            if status.get('done'):
                reopen(status)
                status.pop('error', None)
                status.pop('gap_reason', None)
                store.mark_absent_comments(eid, set(status['seen_ids']))
            store.set("entry_comments", statuses)
        if not status['done'] and not closed(status):
            status.pop('gap_reason', None)
            status.update(next_page=1, seen_ids=[], last_valid_page=0, last_valid_ids=[], valid_seen_ids=[])
            status.pop('listed_stubs', None)
            raise IncompleteData(f"Не все комментарии к записи #{eid} получены.")

    def material_entries(self):
        selected = getattr(self, 'selected_ids', None)
        for entry in self.store.entries():
            if selected is None or int(entry['itemid']) in selected:
                self.client.check()
                yield entry

    def index_entry_materials(self, entry):
        from .progress import entry_material_sources
        from .video import capture_videos
        eid = int(entry['itemid'])
        record, sources = entry_material_sources(self, entry)
        video_urls, embed_page = capture_videos(self, entry, discover_only=True)
        self.material_sources[eid] = sources, video_urls, embed_page
        records = self.store.get('entry_materials', {})
        if not self.include_comments:
            from .video import post_video_urls
            post_record = record
            record, _ = entry_material_sources(self, entry, include_comments=True, images=True)
            prior_urls = set(records.get(str(eid), {}).get('urls', ()))
            scoped_urls = prior_urls | set(post_record['urls'])
            record['urls'] = [url for url in record['urls'] if url in scoped_urls]
            record['requested'] = len(record['urls'])
            record['post_only'] = post_record
            record['post_video_urls'] = sorted(post_video_urls(entry, self.client.user, self.store.get('video_embeds', {})))
        if records.get(str(eid)) != record:
            records[str(eid)] = record
            with self.store.db:
                self.store.set('entry_materials', records)

    def materials_now(self):
        """Pictures and counters right after each page, unless a request limit keeps them for the end.

        With a limit (a test run always has one) posts and discussions come first."""
        budget = getattr(self.client, 'budget', None)
        return bool(self.web) and self.entry_limit is None and getattr(budget, 'limit', None) is None

    def entry_saved(self, entry):
        """A journal page just read: its pictures and reaction counters are kept before the next page."""
        if self.materials_now():
            self.entry_pictures(entry)
            if not self.reactions_deferred:
                self.queue_reactions(int(entry['itemid']))

    def entry_pictures(self, entry, phase='posts'):
        """Pictures of the saved post and its comments read so far, taken from the page or downloaded now.

        A later stop keeps them; the material stage only fetches what is still missing."""
        eid = int(entry['itemid'])
        if eid not in self.material_sources:
            self.index_entry_materials(entry)
        # Comments read later add their pictures: the material stage indexes the entry again.
        sources, _, _ = self.material_sources.pop(eid)
        queue = {url: (category, referer, item) for url, category, referer, item in sources}
        if queue:
            self.download_materials(queue, {}, phase=phase)

    def queue_reactions(self, eid):
        """Counters for read pages go out in the same batches of 50 the reaction stage uses."""
        from .reactions import BATCH_SIZE
        self.reaction_queue.append(eid)
        marks = ','.join('?' for _ in self.reaction_queue)
        comments = (self.store.db.execute(f'SELECT COUNT(*) FROM comments WHERE entry_id IN ({marks})',
                                          self.reaction_queue).fetchone()[0] if self.include_comments else 0)
        if len(self.reaction_queue) + comments >= BATCH_SIZE:
            self.flush_reactions()

    def flush_reactions(self):
        """Missing or refused counters stay open for the reaction stage, which retries them.

        Counters are a side job of reading: once the service fails or limits requests, the rest
        waits for the reaction stage instead of repeating the retries for every batch."""
        from .client import APIRateLimited, HTTPRateLimited, RequestLimitReached
        from .reactions import capture_reactions
        ids, self.reaction_queue = set(self.reaction_queue), []
        if not ids or self.reactions_deferred:
            return
        self.update('posts', f'Реакции записей · {len(ids)}')
        try:
            capture_reactions(self.store, self.client, None, entry_ids=ids, checkpoint=self.reaction_checkpoint,
                              include_comments=self.include_comments, stop_on_limits=True)
        except (HTTPRateLimited, APIRateLimited, RequestLimitReached):
            self.reactions_deferred = True
            return
        if self.store.get('reaction_retryable') is False:
            self.reactions_deferred = True

    def material_stage(self, personal=None):
        queue, videos = {}, {}
        for entry in self.material_entries():
            eid = int(entry['itemid'])
            if eid not in self.material_sources:
                self.index_entry_materials(entry)
            sources, video_urls, embed_page = self.material_sources.pop(eid)
            if self.videos:
                for url in video_urls:
                    videos.setdefault(('video', url), eid)
                if embed_page:
                    videos[('embeds', embed_page)] = entry
            for url, category, referer, eid in sources:
                queue.setdefault(url, (category, referer, eid))
        if personal:
            for url, category in personal.material_sources(self.account, self.messages):
                queue.setdefault(url, (category, None, None))
        self.download_materials(queue, videos)
        self.retry_materials(queue, videos)

    def download_materials(self, images, videos, *, retry=False, phase='materials'):
        from .media import image_url
        media = self.media()
        manager = getattr(self, '_videos', None)
        def address(job):
            return job[1] if isinstance(job, tuple) else image_url(job)
        for job in media.ready_first([*images, *videos], address):
            self.client.check()
            if job in videos:
                kind, url = job
                try:
                    if kind == 'video':
                        if retry:
                            manager.attempted.discard(url)
                        manager.download(url, videos[job])
                    else:
                        if retry:
                            manager.pages.discard(url)
                        entry = videos[job]
                        resolved, _ = manager.capture(entry, True)
                        for source in resolved:
                            videos.setdefault(('video', source), entry['itemid'])
                except SourceCoolingDown:
                    pass  # The queue has moved this job to the destination host.
                continue
            category, referer, eid = images[job]
            if retry:
                media.attempted.discard(job)
            saved = media.mapping.get(job)
            if not saved:
                label = 'Материалы записи' if phase == 'materials' else 'Картинки записи'
                self.update(phase, f'{label} #{eid}' if eid else 'Материалы профиля и переписки', entry_id=eid)
            path = media.get(job, required=category == 'userpics', category=category, referer=referer)
            if not path or path != saved:
                with self.store.db:
                    media.save_state(self.store)

    def retry_materials(self, images, videos):
        media = self.media()
        manager = getattr(self, '_videos', None)
        def retryable(record):
            return record.get('status') == 'failed' and not closed(record)
        for _ in range(RETRIES):
            if self.client.cancel.is_set() or media.budget.exhausted:
                break
            pending = {url: data for url, data in images.items()
                       if not media.stopped and retryable(media.errors.get(url, {}))}
            failed = {key for key, record in manager.records.items() if retryable(record)} if manager else set()
            pages = {key.split('#lj-embed-', 1)[0] for key in failed if '#lj-embed-' in key}
            clips = {job: data for job, data in videos.items()
                     if job[1] in (pages if job[0] == 'embeds' else failed)}
            if not pending and not clips:
                break
            self.download_materials(pending, clips, retry=True)
            videos.update(clips)

    def save_thread(self, items, users, *, evidence="getcomments"):
        store = self.store
        with store.db:
            for item in items:
                if self.reader and item.get('is_show') in (False, '0') and item.get('state') not in DELETED:
                    item = {**item, 'source_status': 'hidden_from_reader'}
                    item.pop('body', None)
                current = store.save_comment(item, evidence='web:Site.page.comments.deleted' if self.web else evidence)
                store.db.execute("INSERT OR REPLACE INTO comment_meta VALUES (?,?,?)",
                                 (current["id"], current["posterid"], current["state"]))
            for uid, name in users.items():
                store.db.execute("INSERT OR REPLACE INTO users VALUES (?,?)", (uid, name))

    def missing_comment_bodies(self, eid):
        import json
        rows = self.store.db.execute("""SELECT payload FROM comments WHERE entry_id=?
            AND (json_type(payload,'$.body') IS NULL OR json_extract(payload,'$.source_status')='body_not_returned')
            AND COALESCE(json_extract(payload,'$.source_status'),'') != 'hidden_from_reader'
            AND COALESCE(json_extract(payload,'$.state'),'A') NOT IN ('D','X')""", (eid,))
        return [json.loads(row[0]) for row in rows]

    def check_web_deletions(self, entry, status, statuses, missing):
        from .reactions import display_id
        lookup = getattr(self.client, 'web_deleted_threads', None)
        ditemid = display_id(entry)
        if not missing or not lookup or not ditemid:
            return True
        seen = set(status.get('seen_ids', []))
        targets = {c['dtalkid']: c for c in missing if c['id'] in seen and c.get('dtalkid')}
        # Resume after the last checked branch if the shared request budget runs out.
        cursor = status.get('web_checked_thread', 0)
        checked = set(status.get('web_checked_ids', ()))
        order = sorted(targets.keys() - checked, key=lambda tid: (tid <= cursor, tid))
        for tid in order:
            if tid not in targets:
                continue
            self.update('comments', f"Проверяем отметку удаления в ЖЖ · комментарий #{tid // 256}",
                        entry_id=entry['itemid'])
            try:
                deleted = lookup(ditemid, tid)
            except (Cancelled, RequestLimitReached, HTTPRateLimited, APIRateLimited):
                with self.store.db:
                    self.store.set("entry_comments", statuses)
                raise
            except AuthenticationRequired:
                if self.reader:
                    raise
                return False
            except ExportError:
                # Export metadata can still confirm deletion when the web page is unavailable.
                return False
            if self.reader:
                checked.add(tid)
                status['web_checked_ids'] = sorted(checked)
            status['web_checked_thread'] = tid
            matched = []
            for confirmed in targets.keys() & deleted:
                item = {**targets.pop(confirmed), 'state': 'D'}
                item.pop('body', None)
                matched.append(item)
            self.save_thread(matched, {}, evidence='web:Site.page.comments.deleted')
        return True

    def confirm_deleted(self, eid, status):
        """Check bodyless nodes against explicit export metadata, never infer deletion.

        At most three windows per discussion pass, through the shared budget.
        Normal discussions and explicit tombstones incur no additional requests.
        """
        if not callable(getattr(self.client, "comments", None)):
            return
        pending = {c['id']: c for c in self.store.comments(eid)
                   if c['id'] in status.get('seen_ids', []) and c.get('state') not in DELETED
                   and ('body' not in c or c.get('source_status') == 'body_not_returned')}
        for _ in range(3):
            if not pending:
                break
            start = min(pending)
            page, raw = self.client.comments('comment_meta', start)
            atomic_write(self.folder / 'raw' / f'deletion-meta-{eid}-{start}.xml', raw)
            matched = []
            for meta in page.comments:
                if meta['id'] in pending:
                    old = pending.pop(meta['id'])
                    if meta.get('state') in DELETED:
                        item = {**old, **meta}
                        item.pop('source_status', None)
                        item.pop('body', None)
                        matched.append(item)
            self.save_thread(matched, page.users, evidence="comment_meta")
            # A window that does not confirm the requested ID is not a deletion.
            boundary = max((c['id'] for c in page.comments), default=start)
            pending = {cid: c for cid, c in pending.items() if cid > boundary}

    def reconcile_posts(self):
        self.update("posts", "Проверяем записи по списку синхронизации ЖЖ…")
        cursor, seen = "1970-01-01 00:00:00", set()
        while True:
            self.client.check()
            result = self.client.call("syncitems", lastsync=cursor)
            items = result.get("syncitems")
            if not isinstance(items, list):
                raise ExportError("ЖЖ не вернул список синхронизации. Часть дней требует повторной проверки.")
            if not items:
                break
            for item in items:
                key = item.get("item", "")
                if not key.startswith("L-") or key in seen or item.get("action") == "delete":
                    continue
                seen.add(key)
                itemid = int(key[2:])
                if not self.store.db.execute("SELECT 1 FROM entries WHERE id=?", (itemid,)).fetchone():
                    response = self.client.call("getevents", selecttype="one", itemid=itemid, lineendings="unix")
                    with self.store.db:
                        for entry in response.get("events", []):
                            self.store.save_entry(entry)
            next_cursor = max(item["time"] for item in items)
            if next_cursor <= cursor:
                raise ExportError("Список синхронизации ЖЖ перестал продвигаться. Неполные дни отмечены в отчёте.")
            # Overlap the boundary second so entries with equal timestamps are not lost.
            from datetime import timedelta
            overlap = (datetime.strptime(next_cursor, "%Y-%m-%d %H:%M:%S") - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
            if overlap <= cursor:
                # A page full of the same timestamp cannot be safely skipped.
                break
            cursor = overlap
        counts = Counter(e.get("eventtime", "")[:10] for e in self.store.entries())
        with self.store.db:
            for day in self.store.db.execute("SELECT * FROM days").fetchall():
                self.store.db.execute("UPDATE days SET done=? WHERE day=?", (counts[day["day"]] == day["expected"], day["day"]))

    def comment_metadata(self):
        store = self.store
        cursor = store.get("meta_cursor", 1)
        while not store.get("meta_done", False):
            self.update("comments", f"Получаем сведения о комментариях, начиная с #{cursor}…")
            page, raw = self.client.comments("comment_meta", cursor)
            if page.maxid is None:
                raise ExportError("ЖЖ не сообщил верхнюю границу комментариев; полнота не подтверждена.")
            nextid = page.nextid or (max((c["id"] for c in page.comments), default=cursor - 1) + 1)
            if nextid <= cursor and cursor <= page.maxid:
                raise ExportError("Страница метаданных комментариев пуста до конца списка. Прогресс сохранён, повторите позже.")
            atomic_write(self.folder / "raw" / f"comment-meta-{cursor}.xml", raw)
            with store.db:
                for item in page.comments:
                    store.db.execute("INSERT OR REPLACE INTO comment_meta VALUES (?,?,?)",
                                     (item["id"], item.get("posterid", 0), item.get("state", "A")))
                for uid, name in page.users.items():
                    store.db.execute("INSERT OR REPLACE INTO users VALUES (?,?)", (uid, name))
                store.set("comment_maxid", page.maxid)
                store.set("meta_cursor", nextid)
                store.set("meta_done", nextid > page.maxid)
            cursor = nextid

    def comment_bodies(self):
        store = self.store
        cursor, maximum = store.get("body_cursor", 1), store.get("comment_maxid", 0)
        while cursor <= maximum:
            self.update("comments", f"Скачиваем тексты и ветки комментариев · ID {cursor} / {maximum}",
                        completed=cursor - 1, total=maximum)
            page, raw = self.client.comments("comment_body", cursor)
            # LJ uses ID windows, not counts of returned bodies. Target the next known
            # metadata ID after an empty window to skip gaps without skipping a comment.
            last = max((c["id"] for c in page.comments), default=cursor - 1)
            nextid = page.nextid or last + 1
            if nextid <= cursor:
                next_known = store.db.execute("SELECT MIN(id) FROM comment_meta WHERE id>?", (cursor,)).fetchone()[0]
                nextid = next_known if next_known is not None else maximum + 1
            atomic_write(self.folder / "raw" / f"comment-body-{cursor}.xml", raw)
            with store.db:
                for item in page.comments:
                    store.save_comment(item, evidence="comment_body")
                for uid, name in page.users.items():
                    store.db.execute("INSERT OR REPLACE INTO users VALUES (?,?)", (uid, name))
                store.set("body_cursor", nextid)
            cursor = nextid
        with store.db:
            store.set("bodies_done", True)

    def personal(self):
        if getattr(self.client, 'source', {}).get('type') in ('community', 'reader', 'public'):
            with self.store.db:
                self.store.set('personal_requested', {'account': False, 'messages': False})
                self.store.set('memories_requested', False)
            return
        from .personal import Personal
        with self.store.db:
            self.store.set("personal_requested", {"account": self.account, "messages": self.messages})
            self.store.set("personal_images_requested", self.images)
            self.store.set('memories_requested', self.memories)
        personal = None
        if self.account or self.messages:
            personal = Personal(self)
            personal.run(self.account, self.messages, with_media=False)
        if self.memories:
            from .memories import Memories
            Memories(self).run()
        return personal

    def report(self, error=None, cancelled=False):
        store = self.store
        entry_limit = store.get("entry_limit")
        rows = store.db.execute("""SELECT m.id,m.state,c.entry_id FROM comment_meta m
            LEFT JOIN comments c ON c.id=m.id WHERE (c.id IS NULL OR json_type(c.payload,'$.body') IS NULL)
            AND COALESCE(json_extract(c.payload,'$.source_status'),'') != 'hidden_from_reader'
            AND m.state NOT IN ('D','X') ORDER BY m.id""").fetchall()
        statuses = store.get("entry_comments", {})
        missing = [{"id": row[0], "state": row[1]} for row in rows]
        # Texts inside a discussion closed after its last attempt are reported, not chased.
        open_missing = [item for item, row in zip(missing, rows) if not closed(statuses.get(str(row[2])))]
        pending = [dict(row) for row in store.db.execute("SELECT day,expected FROM days WHERE done=0 ORDER BY day")]
        counts = store.counts()
        expected_entries = store.db.execute("SELECT COALESCE(SUM(expected),0) FROM days").fetchone()[0]
        if entry_limit is not None:
            expected_entries = store.get("recent_expected", entry_limit)
        deleted = store.db.execute("SELECT COUNT(*) FROM comment_meta WHERE state IN ('D','X')").fetchone()[0]
        screened = store.db.execute("SELECT COUNT(*) FROM comment_meta WHERE state='S'").fetchone()[0]
        orphaned = [r[0] for r in store.db.execute("SELECT DISTINCT c.entry_id FROM comments c LEFT JOIN entries e ON c.entry_id=e.id WHERE e.id IS NULL")]
        unknown_encoding = unresolved_entries(store.entries())
        issues = []
        if error:
            issues.append(error)
        issues += self.access_issues()
        if pending:
            issues.append(f"Не подтверждена полнота записей за {len(pending)} дн.")
        observed = len(store.get('recent_ids', [])) if (self.reader or self.web) and entry_limit else counts['entries']
        if observed != expected_entries:
            source = "выбранным объёмом" if entry_limit is not None else "календарём ЖЖ"
            issues.append(f"Число сохранённых записей ({counts['entries']}) не совпадает с {source} ({expected_entries}).")
        if open_missing and self.include_comments:
            issues.append(f"ЖЖ не отдал текст {len(open_missing)} неудалённых комментариев, в том числе скрытых: {sum(c['state'] == 'S' for c in open_missing)}.")
        if orphaned:
            issues.append(f"Комментарии относятся к {len(orphaned)} записям, текст которых не получен. Для них созданы отдельные страницы.")
        if unknown_encoding:
            issues.append(encoding_issue(len(unknown_encoding)))
        pending_comments, unavailable_comments = [], []
        if entry_limit is not None and self.include_comments:
            for entry in store.entries():
                eid = int(entry["itemid"])
                if is_repost(entry) or ((self.reader or self.web) and entry.get('source_status') == 'not_returned'):
                    continue
                if closed(statuses.get(str(eid))):
                    unavailable_comments.append(eid)
                    continue
                if not statuses.get(str(eid), {}).get("done"):
                    pending_comments.append(eid)
                if statuses.get(str(eid), {}).get('skipped') == 'not_requested':
                    continue
                if self.reader or self.web:
                    count = store.db.execute("""SELECT COUNT(*) FROM comments c LEFT JOIN comment_meta m ON m.id=c.id
                        WHERE entry_id=? AND COALESCE(m.state,json_extract(payload,'$.state'),'A') NOT IN ('D','X','S')
                        AND COALESCE(json_extract(payload,'$.source_status'),'') != 'not_returned'""", (eid,)).fetchone()[0]
                else:
                    count = store.db.execute("SELECT COUNT(*) FROM comments WHERE entry_id=?", (eid,)).fetchone()[0]
                if count < int(entry.get("reply_count", 0) or 0):
                    issues.append(f"К записи #{eid} получено {count} комментариев; ЖЖ сообщил как минимум {entry['reply_count']}.")
                if self.reader:
                    # Screened comments outside the reader's access are not a gap of this archive.
                    continue
                has_screened = entry.get("props", {}).get("hasscreened")
                if has_screened in (1, "1", True) and not store.db.execute("""SELECT 1 FROM comments c
                        JOIN comment_meta m ON m.id=c.id WHERE c.entry_id=? AND m.state='S'""", (eid,)).fetchone():
                    issues.append(f"ЖЖ отметил скрытые комментарии у записи #{eid}, но не вернул их. Полнота не подтверждена.")
            if pending_comments:
                issues.append(f"Обход комментариев не завершён для {len(pending_comments)} записей.")
        required = ("posts_done", "meta_done", "bodies_done") if entry_limit is not None else ("days_loaded", "posts_done", "meta_done", "bodies_done")
        done = all(store.get(k) for k in required)
        budget = getattr(getattr(self, "client", None), "budget", None)
        return {"username": store.get("username"), "created_at": now(), "started_at": store.get("started_at"),
                "status": "cancelled" if cancelled else "complete" if done and not issues else "partial",
                "entries_expected": expected_entries,
                "entries_saved": counts["entries"], "comments_saved": counts["comments"],
                "comments_metadata": counts["comment_meta"], "screened_comments": screened,
                "deleted_comments": deleted, "missing_comments": missing, "pending_days": pending,
                "orphan_entry_ids": orphaned, "unknown_encoding_entry_ids": unknown_encoding,
                "entry_limit": entry_limit, "pending_comment_entry_ids": pending_comments,
                "unavailable_comment_entry_ids": unavailable_comments,
                **(budget.snapshot() if budget else store.get("last_request_stats", {})),
                "issues": issues, "images_requested": self.images, "videos_requested": self.videos,
                "scope": (f"Пробный архив: последние {entry_limit} записей по дате публикации на момент выбора."
                          if entry_limit is not None else "Полнота журнала проверяется по календарю и метаданным API ЖЖ на момент выгрузки."),
                "limitations": "Удалённые тексты и данные, которые ЖЖ не отдаёт владельцу, восстановить нельзя. Изменения во время выгрузки могут потребовать нового снимка."}

    def run(self):
        from .render import build_archive
        store = self._store
        try:
            old_user = store and store.get('username')
            if old_user and store.get('entry_limit') != self.entry_limit:
                raise ExportError('Папка содержит архив с другим объёмом выгрузки. Используйте отдельную папку.')
            login_error = self.login_for_export()
            if store is None and isinstance(login_error, JournalNotFound):
                raise login_error
            store = self.store
            if hasattr(self.client, "not_before"):
                bind_cooldown_checkpoint(self.client, store)
            if login_error:
                with store.db:
                    bind_source(store, self.client)
                    store.set('entry_limit', self.entry_limit)
                    store.set('comments_requested', self.include_comments)
                raise login_error
            # Start a new observation cycle without discarding the previous snapshot.
            with store.db:
                bind_source(store, self.client)
                if self.defer_activitystreams is not None:
                    store.set("defer_activitystreams", self.defer_activitystreams)
                if store.get("finished", False):
                    store.db.execute("DELETE FROM days")
                    store.db.executemany("DELETE FROM settings WHERE key=?", ((key,) for key in (
                        "days_loaded", "posts_done", "meta_done", "meta_cursor", "body_cursor", "bodies_done",
                        "trial_reaction_counts", "finished", "started_at")))
                    store.set("refresh_recent", self.entry_limit is not None)
                if getattr(self.client, "journal_id", None):
                    store.set("journal_id", self.client.journal_id)
                if getattr(self.client, "userpics", None) is not None:
                    store.set("userpic_catalog", self.client.userpics)
                store.set("entry_limit", self.entry_limit)
                store.set("comments_requested", self.include_comments)
                store.set("images_requested", self.images)
                if not store.get("started_at"):
                    store.set("started_at", now())
                if store.get("bodies_done") and self.report()["issues"]:
                    # A partial run may have missed screened bodies. Re-fetch on retry.
                    store.set("body_cursor", 1)
                    store.set("bodies_done", False)
                    if self.entry_limit is not None and self.include_comments:
                        store.set("entry_comments", {})
            error, cancelled = None, False
            text_processed = False
            try:
                failures = []
                def stage(operation, label):
                    try:
                        self.retry_missing(operation, label)
                    except IncompleteData as exc:
                        failures.append(str(exc))
                self.refresh_feed_pin(before_posts=True)
                stage(self.posts, "записи")
                if self.entry_limit is not None or not self.include_comments:
                    stage(self.recent_comments, "комментарии")
                else:
                    self.comment_metadata()
                    self.comment_bodies()
                personal = self.personal()
                try:
                    if not self.reactions(entry_ids=getattr(self, 'selected_ids', None)):
                        reasons = store.get('reaction_issues') or ['Не удалось обновить реакции.']
                        failures.extend(reasons)
                except IncompleteData as exc:
                    failures.append(str(exc))
                text_processed = True
                self.material_stage(personal)
                self.refresh_feed_pin(before_posts=False)
                error = " ".join(failures) or None
            except Cancelled as exc:
                # Another account in the browser is a stop that needs the reader, not a cancellation.
                error, cancelled = str(exc), not isinstance(exc, AccountChanged)
            except (HTTPRateLimited, APIRateLimited) as exc:
                text_processed, error = False, str(exc)
            except ExportError as exc:
                error = str(exc)
            with store.db:
                source = bind_source(store, self.client)
            report = self.report(error, cancelled)
            report['source'] = source
            report['comments_requested'] = self.include_comments
            if self.reader:
                report['recent_ids'] = store.get('recent_ids', [])
                report['unavailable_entry_ids'] = sorted(e['itemid'] for e in store.entries() if e.get('source_status') == 'not_returned')
                report['scope'] = f'Последние {self.entry_limit} записей, доступных аккаунту {self.client.account}.'
                if self.web and self.web.anonymous:
                    report['scope'] = f'Последние {self.entry_limit} открытых записей.'
                report['limitations'] = 'В архив входит содержимое, доступное этому читателю на момент загрузки.'
            budget = getattr(self.client, "budget", None)
            if budget:
                with store.db:
                    store.set("last_request_stats", budget.snapshot())
            self.update("render", "Собираем страницы, поиск и отчёт о полноте…")
            report = build_archive(store, report, images=self.images and (text_processed and not cancelled), userpics=(text_processed and not cancelled),
                                   client_cancel=self.client.cancel, progress=self.progress, budget=budget, media=getattr(self, "_media", None), client=self.client)
            with store.db:
                store.set("finished", report["status"] == "complete")
                if budget:
                    store.set("last_request_stats", budget.snapshot())
            self.update(report["status"], "Архив готов." if report["status"] == "complete" else "Сохранён частичный архив. Подробности — в отчёте.", report=report)
            return report
        finally:
            if getattr(self, "_media", None):
                self._media.close()
            self.release_browser_pictures()
            self.client.close()
            if getattr(self, "_videos", None): self._videos.close()
            if self._store is not None:
                self._store.close()


def export(user, password, output, *, images=False, delay=2, cancel=None, progress=None,
           entry_limit=10, max_requests=50, account=False, messages=False, videos=False, journal=None, source_type=None, session_ready=None, include_comments=True, defer_activitystreams=None, memories=False, browser_reader=None):
    user = username(user)
    entry_limit = validate_entry_limit(entry_limit)
    from .sources import archive_base, source
    identity = source(user, journal, source_type)
    if entry_limit is None:
        from .sync import sync
        return sync(user, password, output, journal=journal, source_type=source_type, images=images, videos=videos, account=account, messages=messages, memories=memories,
                    delay=delay, max_requests=max_requests, cancel=cancel, progress=progress,
                    session_ready=session_ready, include_comments=include_comments, defer_activitystreams=defer_activitystreams, browser_reader=browser_reader)
    budget = RequestBudget(max_requests, progress=progress)
    client = LiveJournalClient(user, password, delay=delay, cancel=cancel, budget=budget, progress=progress, journal=journal, source_type=source_type, session_ready=session_ready)
    if browser_reader is not None and identity['type'] != 'public':
        client.browser_reader = client.browser = browser_reader
    folder = Path(output) / archive_slug(archive_base(identity), entry_limit)
    try:
        return Exporter(folder, client, images=images,
                        progress=progress, entry_limit=entry_limit, account=account, messages=messages, videos=videos, include_comments=include_comments, defer_activitystreams=defer_activitystreams, memories=memories).run()
    finally:
        client.close()
