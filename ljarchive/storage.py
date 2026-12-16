"""Transactional checkpoints and lossless normalized source records."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import subprocess
import hashlib
from datetime import datetime, timezone
from pathlib import Path

from .comment_state import IDENTITY_FIELDS
from .client import ExportError
from .entries import is_sticky


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def atomic_write(path: Path, data: str | bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if isinstance(data, bytes):
        tmp.write_bytes(data)
    else:
        tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)


def exclusive_lock(path):
    lock = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            if not lock.read(1):
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        raise
    return lock


def local_wal_volume(folder):
    """SQLite WAL shares memory between processes on a single local filesystem."""
    if os.name == "nt":
        import ctypes
        volume = ctypes.create_unicode_buffer(32768)
        kernel = ctypes.windll.kernel32
        if not kernel.GetVolumePathNameW(str(folder.resolve()), volume, len(volume)):
            return False
        return kernel.GetDriveTypeW(volume.value) == 3
    if sys.platform == "darwin":
        try:
            devices = subprocess.check_output(["/bin/df", "-P", str(folder)], text=True, timeout=2)
            return devices.splitlines()[-1].startswith("/dev/disk")
        except (OSError, subprocess.SubprocessError, IndexError):
            return False
    if sys.platform.startswith("linux"):
        try:
            kind = subprocess.check_output(["stat", "-f", "-c", "%T", "--", str(folder)],
                                           text=True, stderr=subprocess.DEVNULL, timeout=2).strip()
            return kind in {"ext2/ext3", "xfs", "btrfs", "tmpfs", "zfs", "overlayfs"}
        except (OSError, subprocess.SubprocessError):
            pass
    return False


class Store:
    def __init__(self, folder: Path, *, defer_migrations=False):
        self.folder = folder
        self._initialized = False
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self._lock = exclusive_lock(folder / "archive.lock")
        except OSError as exc:
            raise ExportError("Этот архив уже открыт другим процессом. Дождитесь завершения другой выгрузки.") from exc
        self.db = sqlite3.connect(folder / "archive.sqlite3", timeout=120)
        self.db.row_factory = sqlite3.Row
        try:
            if not defer_migrations or not self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
                self.initialize()
        except BaseException:
            self.close()
            raise

    def initialize(self):
        if self._initialized:
            return
        mode = self.db.execute("PRAGMA journal_mode").fetchone()[0]
        desired = "wal" if local_wal_volume(self.folder) else "delete"
        if mode != desired:
            self.db.execute("PRAGMA journal_mode=" + desired).fetchone()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS days(day TEXT PRIMARY KEY, expected INTEGER, done INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS entries(id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS comment_meta(id INTEGER PRIMARY KEY, posterid INTEGER, state TEXT);
            CREATE TABLE IF NOT EXISTS comments(id INTEGER PRIMARY KEY, entry_id INTEGER, parent_id INTEGER, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS comments_entry ON comments(entry_id);
            CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE IF NOT EXISTS account_sections(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memories(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memory_comments(memory TEXT NOT NULL, id INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(memory, id));
            CREATE TABLE IF NOT EXISTS reactions(kind TEXT, object_id INTEGER, payload TEXT NOT NULL,
                PRIMARY KEY(kind, object_id));
            CREATE TABLE IF NOT EXISTS record_hashes(kind TEXT, object_id INTEGER, digest TEXT NOT NULL,
                PRIMARY KEY(kind,object_id));
            CREATE TABLE IF NOT EXISTS versions(kind TEXT, object_id INTEGER, digest TEXT, saved_at TEXT, payload TEXT,
                PRIMARY KEY(kind,object_id,digest));
        """)
        with self.db:
            self.ensure_search_revision()
            if self.get('feed_page_pin'):
                self.set('feed_pin', self.get('feed_page_pin'))
                self.db.execute("DELETE FROM settings WHERE key='feed_page_pin'")
            if self.get('sticky_entry_id') is None:
                self.set('sticky_entry_id', self.sticky_entry_id())
            if not self.feed_pin() and (eid := self.get('sticky_entry_id')):
                self.set('feed_pin', {'itemid': eid, 'source': 'getevents'})
            if self.get('username') and not self.get('source'):
                from .sources import stored_source
                self.set('source', stored_source(self))
            for kind, table in (("post", "entries"), ("comment", "comments")):
                for row in self.db.execute(f"SELECT id,payload FROM {table} WHERE id NOT IN (SELECT object_id FROM record_hashes WHERE kind=?)", (kind,)):
                    self.db.execute("INSERT INTO record_hashes VALUES (?,?,?)", (kind, row[0], hashlib.sha256(row[1].encode()).hexdigest()))

            if not self.get("comment_identity_migrated"):
                self.restore_comment_identities()
                self.set("comment_identity_migrated", True)

        # The first byte belongs to the Windows lock. A suffix lets search see
        # writers in other processes without competing for their exclusive lock.
        self._lock.truncate(1)
        self._lock.write(b'writing')
        self._lock.flush()
        self._initialized = True

    def ensure_search_revision(self):
        # Created on the first writer open. Older read-only archives keep their file stamps.
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='search_revision'").fetchone():
            return
        self.db.execute("BEGIN")
        self.db.execute("CREATE TABLE search_revision(generation TEXT, revision INTEGER)")
        self.db.execute("INSERT INTO search_revision VALUES(hex(randomblob(16)), 0)")
        tables = ('entries', 'comments', 'comment_meta', 'users', 'account_sections', 'messages',
                  'reactions', 'settings')
        settings = "('username','journal_id','userpic_catalog','media','media_errors','videos','video_embeds')"
        for table in tables:
            for event in ('INSERT', 'UPDATE', 'DELETE'):
                condition = ''
                if table == 'settings':
                    keys = {'INSERT': 'NEW.key', 'DELETE': 'OLD.key'}
                    condition = (f'WHEN {keys[event]} IN {settings}' if event in keys else
                                 f'WHEN OLD.key IN {settings} OR NEW.key IN {settings}')
                self.db.execute(f"""CREATE TRIGGER search_{table}_{event} AFTER {event} ON {table}
                    {condition} BEGIN UPDATE search_revision SET revision=revision+1; END""")

    def restore_comment_identities(self):
        from .exporter import normalize_thread
        from .client import ExportError

        rows = self.db.execute("""SELECT DISTINCT c.entry_id FROM comments c
            JOIN users u ON u.id=json_extract(c.payload,'$.posterid')
            WHERE u.name GLOB 'ext_[0-9]*' AND json_extract(c.payload,'$.identity_display') IS NULL""")
        needed = {row[0] for row in rows}
        if not needed:
            return
        for source in sorted((self.folder / "raw").glob("comments-*-*.json")):
            number = source.name.split("-", 2)[1]
            if not number.isdecimal() or (eid := int(number)) not in needed:
                continue
            try:
                document = json.loads(source.read_text(encoding="utf-8"))
                if not isinstance(document, dict) or not isinstance(document.get("comments"), list):
                    continue
                items, _ = normalize_thread(document["comments"], eid)
            except (ValueError, OSError, ExportError):
                continue
            for item in items:
                if not item.get("identity_display"):
                    continue
                row = self.db.execute("SELECT payload FROM comments WHERE id=? AND entry_id=?", (item["id"], eid)).fetchone()
                if row:
                    saved = json.loads(row[0])
                    if saved.get("posterid") == item["posterid"] and not saved.get("identity_display"):
                        self.save_comment({**saved, **{key: item[key] for key in IDENTITY_FIELDS if key in item}})

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, dumps(value)))

    def sticky_entry_id(self):
        pin = self.feed_pin()
        if pin:
            if 'ditemid' in pin:
                return self._archived_pin_id(pin['ditemid'])
            eid = pin['itemid']
            return eid if self.db.execute('SELECT 1 FROM entries WHERE id=?', (eid,)).fetchone() else 0
        saved = self.get('sticky_entry_id')
        if saved is not None:
            return saved
        # Old archives can contain observations from several selective updates.
        # Hash rowids reflect save order. A local not_returned annotation can
        # obscure that order, and an observed unpin supersedes an older mark.
        rows = self.db.execute("""WITH marked(id) AS (
                SELECT id FROM entries WHERE json_extract(payload,'$.props.sticky') IN (1, '1')
                UNION SELECT object_id FROM versions WHERE kind='post'
                    AND json_extract(payload,'$.props.sticky') IN (1, '1'))
            SELECT e.id, h.rowid AS saved_order, json_extract(e.payload,'$.props.sticky') AS sticky,
                json_extract(e.payload,'$.source_status') AS source_status
            FROM marked JOIN entries e ON e.id=marked.id
            LEFT JOIN record_hashes h ON h.kind='post' AND h.object_id=e.id
            ORDER BY h.rowid DESC""").fetchall()
        if not rows or rows[0]['sticky'] not in (1, '1'):
            return 0
        if len(rows) > 1 and (rows[0]['source_status'] == 'not_returned' or rows[-1]['saved_order'] is None):
            return 0
        return rows[0]['id']

    def _archived_pin_id(self, did):
        from .reactions import display_id
        from .sync import url_id

        if not did:
            return 0
        eid = did // 256
        row = self.db.execute('SELECT payload FROM entries WHERE id=?', (eid,)).fetchone()
        if not row:
            return 0
        entry = json.loads(row[0])
        try:
            actual = display_id(entry)
            if actual is None and entry.get('url'):
                actual = url_id(self.get('username'), entry['url'])
        except (TypeError, ValueError, ExportError):
            return 0
        if actual is None:
            # A sparse refresh of a known record need not repeat its public URL.
            prior = self.feed_pin() or {}
            return eid if prior.get('ditemid') == did and self.get('sticky_entry_id') == eid else 0
        return eid if actual == did else 0

    def feed_pin(self):
        # Read-only previews can open older archives before their first migration.
        return self.get('feed_pin') or self.get('feed_page_pin')

    def observe_feed_pin(self, did):
        if did is not None:
            eid = self._archived_pin_id(did)
            self.set('feed_pin', {'ditemid': did, 'source': 'journal_page'})
            self.set('sticky_entry_id', eid)

    def save_entry(self, item):
        from .reactions import display_id

        eid = int(item['itemid'])
        self._version("post", "entries", eid, item)
        self.db.execute("INSERT OR REPLACE INTO entries VALUES (?,?)", (eid, dumps(item)))
        if item.get('source_status') == 'not_returned':
            return
        props = item.get('props')
        if is_sticky(item):
            did = display_id(item)
            pin = {'ditemid': did} if did else {'itemid': eid}
            self.set('feed_pin', {**pin, 'source': 'getevents'})
            self.set('sticky_entry_id', eid)
        elif isinstance(props, dict) and props.get('sticky') in (0, '0') and self.sticky_entry_id() == eid:
            self.set('feed_pin', {'ditemid': 0, 'source': 'getevents'})
            self.set('sticky_entry_id', 0)
        else:
            pin = self.feed_pin()
            if pin and pin.get('ditemid', 0) // 256 == eid:
                self.set('sticky_entry_id', self.sticky_entry_id())

    def mark_absent_entries(self, seen, *, includes=lambda day: True, within=None):
        """Mark saved entries a completed read did not return; the saved text stays. Returns their IDs."""
        absent = []
        for entry in self.entries():
            if entry['itemid'] in seen or not includes(entry['eventtime'][:10]):
                continue
            if within is not None and not within(entry):
                continue
            absent.append(entry['itemid'])
            if entry.get('source_status') != 'not_returned':
                self.save_entry({**entry, 'source_status': 'not_returned'})
        return absent

    def retain_recent_entries(self, ids):
        """Replace membership only after validating the new bounded selection."""
        keep = {int(eid) for eid in ids}
        removed = [r[0] for r in self.db.execute('SELECT id FROM entries') if r[0] not in keep]
        for eid in removed:
            for table in ('reactions', 'record_hashes'):
                self.db.execute(f"DELETE FROM {table} WHERE kind='comment' AND object_id IN "
                                "(SELECT id FROM comments WHERE entry_id=?)", (eid,))
                self.db.execute(f"DELETE FROM {table} WHERE kind='post' AND object_id=?", (eid,))
            self.db.execute("DELETE FROM comment_meta WHERE id IN (SELECT id FROM comments WHERE entry_id=?)", (eid,))
            self.db.execute("DELETE FROM comments WHERE entry_id=?", (eid,))
            self.db.execute("DELETE FROM entries WHERE id=?", (eid,))
        if removed:
            self.set('retired_recent_ids', sorted(set(self.get('retired_recent_ids', [])) | set(removed)))
            for key in ('entry_comments', 'entry_materials'):
                saved = self.get(key, {})
                self.set(key, {k: v for k, v in saved.items() if int(k) in keep})
            for key in ('videos', 'external_embeds'):
                records = self.get(key, {})
                for url, record in list(records.items()):
                    if 'entries' in record:
                        record['entries'] = sorted(keep.intersection(record['entries']))
                        if not record['entries']:
                            del records[url]
                self.set(key, records)
            if self.get('sticky_entry_id') in removed:
                self.set('sticky_entry_id', 0)

    def mark_absent_comments(self, eid, seen):
        for row in self.db.execute("SELECT id, payload FROM comments WHERE entry_id=?", (eid,)):
            if row['id'] not in seen:
                previous = json.loads(row['payload'])
                if previous.get('source_status') != 'not_returned':
                    self.save_comment({**previous, 'source_status': 'not_returned'})

    def save_comment(self, item, *, evidence=None):
        if evidence:
            from .comment_state import merge_comment
            previous = self.db.execute("SELECT payload FROM comments WHERE id=?", (item["id"],)).fetchone()
            old = json.loads(previous[0]) if previous else None
            if evidence.startswith('web:') and old:
                if int(old.get('jitemid', 0)) != item['jitemid'] or old.get('dtalkid') not in (None, item.get('dtalkid')):
                    from .client import IncompleteData
                    raise IncompleteData('ID комментария не совпадает с сохранённой записью.')
                if not item.get('posterid') and old.get('posterid'):
                    item['posterid'] = old['posterid']
                for key in ('props', 'userpic', 'date', 'user'):
                    if old.get(key) and not item.get(key):
                        item[key] = old[key]
            item = merge_comment(old, item, evidence=evidence)
        self._version("comment", "comments", int(item["id"]), item)
        self.db.execute("INSERT OR REPLACE INTO comments VALUES (?,?,?,?)",
                        (int(item["id"]), int(item.get("jitemid", 0)), int(item.get("parentid", 0)), dumps(item)))
        return item

    def _version(self, kind, table, object_id, item):
        payload = dumps(item)
        old = self.db.execute(f"SELECT payload FROM {table} WHERE id=?", (object_id,)).fetchone()
        if old and json.loads(old[0]) != item:
            self.db.execute("INSERT OR IGNORE INTO versions VALUES (?,?,?,?,?)",
                            (kind, object_id, hashlib.sha256(old[0].encode()).hexdigest(),
                             datetime.now(timezone.utc).isoformat(timespec="seconds"), old[0]))
        self.db.execute("INSERT OR REPLACE INTO record_hashes VALUES (?,?,?)",
                        (kind, object_id, hashlib.sha256(payload.encode()).hexdigest()))

    def counts(self):
        return {table: self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("entries", "comments", "comment_meta")}

    def entries(self):
        return list(self.iter_entries())

    def iter_entries(self, ids=None):
        if ids is not None:
            # A few posts out of a large archive: read only those.
            ids = sorted(ids)
            for start in range(0, len(ids), 500):
                part = ids[start:start + 500]
                yield from self._entries(' WHERE e.id IN (' + ','.join('?' * len(part)) + ')', part)
            return
        yield from self._entries('', ())

    def _entries(self, condition, params):
        rows = self.db.execute("""SELECT e.payload, r.payload FROM entries e LEFT JOIN reactions r
            ON r.kind='post' AND r.object_id=json_extract(e.payload,'$.itemid')""" + condition + " ORDER BY e.id", params)
        for payload, reactions in rows:
            entry = json.loads(payload)
            if reactions is not None:
                entry["reactions"] = json.loads(reactions)
            yield entry

    def reactions(self, kind, ids=None):
        if ids is None:
            return {row[0]: json.loads(row[1]) for row in self.db.execute(
                "SELECT object_id,payload FROM reactions WHERE kind=?", (kind,))}
        ids, found = sorted(set(ids)), {}
        for start in range(0, len(ids), 500):
            part = ids[start:start + 500]
            found.update((row[0], json.loads(row[1])) for row in self.db.execute(
                "SELECT object_id,payload FROM reactions WHERE kind=? AND object_id IN (" + ','.join('?' * len(part)) + ")",
                (kind, *part)))
        return found

    def save_reactions(self, kind, object_id, payload):
        self.db.execute("INSERT OR REPLACE INTO reactions VALUES (?,?,?)", (kind, object_id, dumps(payload)))

    def comments_for_download(self, entry_id=None):
        return [item for item in self.comments(entry_id) if item.get('source_status') != 'hidden_from_reader']

    def comments(self, entry_id=None):
        return list(self.iter_comments(entry_id))

    def iter_comments(self, entry_id=None, *, shard=None):
        condition, params = "", ()
        if entry_id is not None:
            condition, params = " WHERE c.entry_id=?", (entry_id,)
        elif shard is not None:
            index, count = shard
            condition, params = " WHERE c.entry_id % ? = ?", (count, index)
        rows = self.db.execute("""SELECT c.payload, m.state, m.posterid, u.name,r.payload FROM comments c
            LEFT JOIN comment_meta m ON m.id=c.id
            LEFT JOIN reactions r ON r.kind='comment' AND r.object_id=c.id
            LEFT JOIN users u ON u.id=COALESCE(m.posterid,json_extract(c.payload,'$.posterid'))"""
            + condition + " ORDER BY c.id", params)
        for row in rows:
            item = json.loads(row[0])
            item["state"] = row[1] or item.get("state", "A")
            if item["state"] in ("D", "X"):
                # Older versions kept the latest state in comment_meta only.
                # Do not present that confirmed tombstone as a failed download.
                item.pop("source_status", None)
            poster = row[2] if row[2] is not None else item.get("posterid", 0)
            item["posterid"] = poster
            item["user"] = row[3] or item.get("user") or None
            if row[4] is not None:
                item["reactions"] = json.loads(row[4])
            yield item

    def close_database(self):
        if self.db is None:
            return
        if self._lock and self._initialized and not self.db.in_transaction:
            # A finished archive may be copied to a read-only disk without WAL sidecars.
            try:
                self.db.execute("PRAGMA busy_timeout=0")
                self.db.execute("PRAGMA journal_mode=DELETE").fetchone()
            except sqlite3.OperationalError:
                # A concurrent snapshot still needs the current journal.
                pass
        self.db.close()
        self.db = None
        if self._lock and self._initialized:
            self._lock.truncate(1)

    def close(self):
        self.close_database()
        if self._lock:
            self._lock.close()

    @classmethod
    def reader(cls, folder):
        """A consistent read transaction, also available while the exporter owns the lock."""
        store = cls.__new__(cls)
        store.folder, store._lock = Path(folder), None
        store.db = sqlite3.connect((store.folder / "archive.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
        store.db.row_factory = sqlite3.Row
        store.db.execute("BEGIN")
        return store
