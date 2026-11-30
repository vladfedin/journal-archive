"""Local FTS5 indexes built lazily from each saved journal."""
import json
import re
import sqlite3
import threading
import time
from typing import NamedTuple

from .fulltext import PARTS, WORDS, fold, journal_docs, material_docs, personal_docs
from .sources import ARCHIVE_PATTERN
from .storage import Store
from .personal import account_data

PAGE_SIZE = 40
LIVE_REFRESH_SECONDS = 120


def clauses(query):
    result = []
    for phrase, word in re.findall(r'"([^"]*)"?|([^\s"]+)', fold(query).replace('«', '"').replace('»', '"')):
        tokens = WORDS.findall(phrase or word)
        result.extend([' '.join(tokens)] if phrase and tokens else tokens)
    return result


def read_archive_json(folder, name):
    path = folder/'data'/name
    if not path.resolve().is_relative_to(folder.resolve()):
        raise ValueError('Некорректный путь данных.')
    return json.loads(path.read_text(encoding='utf8'))


def load_docs(folder):
    from .gallery import inventory
    if not (folder/'archive.sqlite3').is_file():
        if not (folder/'assets/fulltext-journal-0.js').exists():
            data = read_archive_json(folder, 'archive.json')
            user = data.get('journal', {}).get('username') or folder.name
            entries, comments = data['entries'], data['comments']
            yield from journal_docs(user, entries, comments)
            yield from personal_docs(user, data.get('account', {}))
            if (folder/'data/materials.json').exists():
                yield from material_docs(read_archive_json(folder, 'materials.json')['materials'], entries, comments, user)
            return
        for part in PARTS:
            path = folder/'assets'/f'fulltext-{part}.js'
            if path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
                raise ValueError('Некорректный путь индекса.')
            payload = path.read_text(encoding='utf-8')
            yield from json.loads(payload.removeprefix('window.searchPart(').removesuffix(');'))['docs']
        return
    store = Store.reader(folder)
    try:
        store.db.execute("PRAGMA busy_timeout=100")
        if store.db.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
            # Pin one read snapshot just for the copy. Later writer commits would
            # otherwise restart the backup; indexing can take much longer than copying.
            store.db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
            snapshot = sqlite3.connect('')
            snapshot.row_factory = sqlite3.Row
            def check_backup(status, remaining, total):
                if status in (5, 6):  # SQLITE_BUSY and SQLITE_LOCKED, also on Python 3.10.
                    raise sqlite3.OperationalError('database is locked')
            try:
                store.db.backup(snapshot, pages=256, progress=check_backup)
            except BaseException:
                snapshot.close()
                raise
            store.db.close()
            store.db = snapshot
        user = store.get('username') or folder.name
        yield from journal_docs(user, store.iter_entries(), store.iter_comments())
        messages = ()
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone():
            rows = store.db.execute("""SELECT payload FROM messages ORDER BY
                COALESCE(json_extract(payload,'$.when'),0) DESC,
                COALESCE(json_extract(payload,'$.qid'),0) DESC, id""")
            messages = (json.loads(row[0]) for row in rows)
        yield from personal_docs(user, account_data(store, include_messages=False), ordered_messages=messages)
        materials = inventory(store)
        if materials:
            yield from material_docs(materials, store.iter_entries(), store.iter_comments(), user)
    finally:
        store.close()


class ArchiveStamp(NamedTuple):
    identity: tuple
    version: tuple


def writer_open(folder):
    try:
        return (folder / 'archive.lock').stat().st_size > 1
    except FileNotFoundError:
        return False


class CachedIndex(NamedTuple):
    stamp: ArchiveStamp
    db: sqlite3.Connection
    built_at: float


def archive_stamp(folder, identity):
    dbpath = folder / 'archive.sqlite3'
    if identity:
        store = Store.reader(folder)
        try:
            store.db.execute("PRAGMA busy_timeout=100")
            if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='search_revision'").fetchone():
                generation, revision = store.db.execute("SELECT generation,revision FROM search_revision").fetchone()
                return ArchiveStamp((*identity, generation), (revision,))
        finally:
            store.close()
        paths = (dbpath, folder/'archive.sqlite3-wal')
    elif (folder/'assets/fulltext-journal-0.js').exists():
        identity = ('portable',)
        paths = (folder/'assets'/f'fulltext-{part}.js' for part in PARTS)
    else:
        identity = ('json',)
        paths = (folder/'data/archive.json', folder/'data/materials.json')
    version = []
    for path in paths:
        try:
            st = path.stat()
            version.append((st.st_ino, st.st_mtime_ns, st.st_size))
        except FileNotFoundError:
            version.append(None)
    return ArchiveStamp(identity, tuple(version))


class SearchLibrary:
    def __init__(self):
        self.indexes = {}
        probe = sqlite3.connect(':memory:')
        try:
            probe.execute('CREATE VIRTUAL TABLE test USING fts5(text)')
            self.fts = True
        except sqlite3.OperationalError:
            self.fts = False
        finally:
            probe.close()
        self.lock = threading.Lock()

    def index(self, folder, live=False):
        previous = self.indexes.get(folder)
        try:
            st = (folder / 'archive.sqlite3').stat()
            identity = ('sqlite', st.st_dev, st.st_ino)
        except FileNotFoundError:
            identity = None
        try:
            stamp = archive_stamp(folder, identity)
        except sqlite3.OperationalError as exc:
            # A rollback-journal writer may temporarily exclude every reader.
            # Return the last snapshot for this file while the transaction commits.
            if (previous and identity and identity[-1] and previous.stamp.identity[:3] == identity
                    and 'locked' in str(exc).lower()):
                return previous.db
            raise
        if previous:
            if previous.stamp == stamp:
                return previous.db
            if (live and identity and stamp.identity == previous.stamp.identity and writer_open(folder)
                    and time.monotonic() - previous.built_at < LIVE_REFRESH_SECONDS):
                return previous.db
        index = sqlite3.connect('', check_same_thread=False)
        try:
            if self.fts:
                index.execute("""CREATE VIRTUAL TABLE words USING fts5(title, body, author, tags,
                                 content='', tokenize='unicode61 remove_diacritics 0')""")
            else:
                index.execute('CREATE TABLE words(title, body, author, tags)')
            index.execute('CREATE TABLE docs(id INTEGER PRIMARY KEY, kind, author, date, payload)')
            for i, d in enumerate(load_docs(folder), 1):
                fields = [fold(d[k] or '') for k in ('title','text','author','tags')]
                author = fields[2]
                if not self.fts:
                    fields = [' ' + ' '.join(WORDS.findall(field)) + ' ' for field in fields]
                index.execute('INSERT INTO words(rowid,title,body,author,tags) VALUES(?,?,?,?,?)', (i,*fields))
                index.execute('INSERT INTO docs VALUES(?,?,?,?,?)', (i,d['kind'],author,d['date'],json.dumps(d, ensure_ascii=False)))
            index.commit()
        except BaseException as exc:
            index.close()
            if (previous and previous.stamp.identity == stamp.identity and
                    isinstance(exc, sqlite3.OperationalError) and 'locked' in str(exc).lower()):
                return previous.db
            raise
        self.indexes[folder] = CachedIndex(stamp, index, time.monotonic())
        if previous:
            previous.db.close()
        return index

    def search(self, root, params, *, live=False):
        terms = clauses(params.get('q','')[:512])
        page = max(1, int(params.get('page','1')))
        result = {'rows': [], 'total': 0, 'unavailable': [], 'size': PAGE_SIZE}
        if not terms:
            return result
        if self.fts:
            predicate = ['words MATCH ?']
            args = [' AND '.join('"'+term+'"' for term in terms)]
            score = 'bm25(words,6,1,3,2)'
            weights = []
        else:
            predicate = ["instr(words.title || '|' || words.body || '|' || words.author || '|' || words.tags, ?) > 0" for _ in terms]
            args = [' '+term+' ' for term in terms]
            score = '-(' + '+'.join('(instr(words.title, ?) > 0)' for _ in terms) + ')'
            weights = list(args)
        if params.get('kind'):
            predicate.append('docs.kind = ?')
            args.append(params['kind'])
        if params.get('messages') == '0':
            predicate.append("docs.kind != 'message'")
        if params.get('author'):
            predicate.append('docs.author = ?')
            args.append(fold(params['author'].strip()))
        if params.get('year'):
            predicate.append('substr(docs.date,1,4) = ?')
            args.append(params['year'])
        sql = ' FROM words JOIN docs ON docs.id=words.rowid WHERE ' + ' AND '.join(predicate)
        folders = {p for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                   and re.fullmatch(ARCHIVE_PATTERN, p.name)
                   and not (p/'archive.sqlite3').is_symlink()
                   and ((p/'archive.sqlite3').is_file() or (p/'assets/fulltext-journal-0.js').is_file() or (p/'data/archive.json').is_file())}
        selected = sorted(folder for folder in folders if not params.get('archive') or folder.name == params['archive'])
        offset = (page - 1) * PAGE_SIZE
        matches = []
        with self.lock:
            for folder in self.indexes.keys() - folders:
                self.indexes.pop(folder).db.close()
            for folder in selected:
                try:
                    db = self.index(folder, live)
                    count = db.execute('SELECT count(*)'+sql,args).fetchone()[0]
                    result['total'] += count
                    skip = min(count, offset) if len(selected) == 1 else 0
                    if skip == count:
                        continue
                    limit = PAGE_SIZE if len(selected) == 1 else min(count, page * PAGE_SIZE)
                    rows = db.execute(f'SELECT {score}, docs.date, docs.id' + sql +
                                      ' ORDER BY 1,2 DESC,3 LIMIT ? OFFSET ?', [*weights, *args, limit, skip])
                    matches.extend((rank, date, folder, ident) for rank, date, ident in rows)
                except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
                    result['unavailable'].append(folder.name)
            matches.sort(key=lambda m: m[1] or '', reverse=True)
            matches.sort(key=lambda m: m[0])
            start = 0 if len(selected) == 1 else offset
            for _, _, folder, ident in matches[start:start+PAGE_SIZE]:
                db = self.indexes[folder].db
                payload, = db.execute('SELECT payload FROM docs WHERE id=?', (ident,)).fetchone()
                d = json.loads(payload)
                d['archive'] = folder.name
                result['rows'].append(d)
        return result
