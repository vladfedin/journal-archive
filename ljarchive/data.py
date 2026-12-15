"""Portable, lossless source data. No HTML templates, CSS, renderer or network calls."""
import filecmp
import hashlib
import json
import os
from contextlib import contextmanager
from uuid import uuid4
from pathlib import Path

from .reactions import reaction_report
from .storage import atomic_write
from .userpics import picture_items, picture_resolver

SCHEMA_VERSION = 1


def memory_data(store):
    from .memories import memory_records
    records, comments = memory_records(store)
    return {"entries": sorted(records, key=lambda r: r["id"]),
            "comments": {key: sorted(items, key=lambda c: c["id"]) for key, items in sorted(comments.items())}}


class _Rows:
    """Repeatable SQLite-backed JSON array, or object when keyed by record ID."""

    def __init__(self, records, keyed=False):
        self.records = records
        self.keyed = keyed

    def __iter__(self):
        return iter(self.records())


def snapshot(store, *, streaming=False):
    from .personal import account_data
    from .sources import stored_source
    entries = sorted(store.entries(), key=lambda item: int(item["itemid"]))
    def rows(records, *, keyed=False):
        if streaming:
            return _Rows(records, keyed)
        return dict(records()) if keyed else list(records())

    comments = rows(store.iter_comments)
    def read_comments():
        return store.iter_comments() if streaming else comments

    def picture_rows(kind, records, mismatch_query):
        def items():
            return picture_items(store, kind, records())
        # Old or repaired databases may repeat a logical ID under a different
        # SQLite key. A JSON object retains that key's first position and last value.
        if streaming and store.db.execute(mismatch_query).fetchone():
            return dict(items())
        return rows(items, keyed=True)

    def versions():
        for row in store.db.execute("SELECT kind,object_id,saved_at,payload FROM versions ORDER BY saved_at,kind,object_id,digest"):
            yield {"kind": row[0], "id": row[1], "saved_at": row[2], "record": json.loads(row[3])}

    return {
        "source": stored_source(store),
        "account": account_data(store),
        **({"memories": memories} if (memories := memory_data(store))["entries"] else {}),
        "schema_version": SCHEMA_VERSION,
        "journal": {"username": store.get("username"), "id": store.get("journal_id"),
                    **({"feed_pin": pin} if (pin := store.feed_pin()) else {})},
        "scope": {"entry_limit": store.get("entry_limit"), "started_at": store.get("started_at"),
                  "comments_requested": store.get("comments_requested", True),
                  "last_sync": store.get("sync_job", {}).get("scope")},
        "entries": entries,
        "comments": comments,
        "comment_metadata": rows(lambda: map(dict, store.db.execute("SELECT * FROM comment_meta ORDER BY id"))),
        "users": rows(lambda: map(dict, store.db.execute("SELECT id,name AS username FROM users ORDER BY id"))),
        "media": store.get("media", {}),
        "media_errors": store.get("media_errors", {}),
        "media_downloads": store.get("media_downloads", {}),
        "videos": store.get("videos", {}),
        "video_embeds": store.get("video_embeds", {}),
        "external_embeds": store.get("external_embeds", {}),
        "userpics": {
            "post": picture_rows("post", lambda: entries,
                                 "SELECT 1 FROM entries WHERE id IS NOT CAST(json_extract(payload,'$.itemid') AS INTEGER) LIMIT 1"),
            "comment": picture_rows("comment", read_comments,
                                    "SELECT 1 FROM comments WHERE id IS NOT CAST(json_extract(payload,'$.id') AS INTEGER) LIMIT 1"),
        },
        "versions": rows(versions),
        "coverage": {"posts_done": bool(store.get("posts_done")), "comments_done": bool(store.get("bodies_done")),
                     "reactions": reaction_report(store, entries, read_comments()), "discussions": store.get("entry_comments", {}),
                     "reaction_count_attempts": store.get('reaction_count_attempts', {}),
                     "unavailable_entries": {str(eid): store.get('sync_job', {}).get('unavailable_attempts', {}).get(str(eid), 1)
                                             for eid in store.get('sync_job', {}).get('unavailable', [])},
                     "personal_requested": store.get("personal_requested", {})},
    }


@contextmanager
def json_file(path, *, newline=True, keep_identical=False, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    import psutil
    prefix = ".journal-archive-" + hashlib.sha256(os.fsencode(path.name)).hexdigest()[:20] + "."
    for leftover in path.parent.glob(prefix + "*.tmp"):
        process = leftover.name[len(prefix):].split(".",1)[0]
        if process.isascii() and process.isdigit() and len(process) <= 9 and not psutil.pid_exists(int(process)):
            leftover.unlink(missing_ok=True)
    tmp = path.parent / f"{prefix}{os.getpid()}.{uuid4().hex}.tmp"
    stream = open(tmp, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, mode))
    try:
        with stream:
            yield stream
            if newline:
                stream.write("\n")
        if not (keep_identical and path.is_file() and filecmp.cmp(stream.name, path, shallow=False)):
            os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def source_chunks(data, *, compact):
    """Encode the same ordered source for a file or the lossless ActivityStreams envelope."""
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":") if compact else None, allow_nan=False)
    separator = "," if compact else ",\n"
    colon = ":" if compact else ": "

    def chunks(value):
        if isinstance(value, _Rows):
            yield "{" if value.keyed else "["
            for index, record in enumerate(value):
                if index:
                    yield separator
                if value.keyed:
                    key, record = record
                    yield encoder.encode(key) + colon
                yield encoder.encode(record)
            yield "}" if value.keyed else "]"
        elif isinstance(value, dict) and any(isinstance(item, _Rows) for item in value.values()):
            yield "{"
            for index, (key, item) in enumerate(value.items()):
                if index:
                    yield separator
                yield encoder.encode(key) + colon
                yield from chunks(item)
            yield "}"
        else:
            yield from encoder.iterencode(value)
    yield from chunks(data)


def write_streamed_document(path, data):
    with json_file(path) as stream:
        stream.writelines(source_chunks(data, compact=False))


def write_activity(path, data, *, picture=None):
    from .activitystreams import activity_projection

    with json_file(path) as stream:
        stream.write('{"items":[')
        first = True
        def emit_item(item):
            nonlocal first
            if not first:
                stream.write(",")
            first = False
            stream.write(json.dumps(item, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
        header = activity_projection(data, emit_item, picture=picture)
        stream.write("],")
        for name, value in header.items():
            stream.write(json.dumps(name) + ":")
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            stream.write(",")
        stream.write('"ja:source":{"type":"Document","name":"archive.json","mediaType":"application/json","content":"')
        digest = hashlib.sha256()
        # Hash and quote the same UTF-8 source in bounded batches.
        chunks = []
        size = 0
        def emit():
            block = "".join(chunks)
            digest.update(block.encode("utf-8"))
            stream.write(json.dumps(block, ensure_ascii=False)[1:-1])
            chunks.clear()

        for part in source_chunks(data, compact=True):
            chunks.append(part)
            size += len(part)
            if size >= 65536:
                emit()
                size = 0
        emit()
        stream.write('","ja:sha256":"' + digest.hexdigest() + '"}}')


def export_json(store, path=None, *, split=False, format="source", include_activity=None):
    """Can run independently of rendering, including before any HTML exists."""
    if format not in ("source", "activitystreams"):
        raise ValueError("Unknown JSON format")
    if include_activity is None:
        include_activity = not store.get("defer_activitystreams")
    data = snapshot(store, streaming=True)
    picture = picture_resolver(store, data['media'])
    folder = store.folder / "data"
    filename = "activitystreams.json" if format == "activitystreams" else "archive.json"
    path = Path(path) if path else folder / filename
    if format == "activitystreams":
        write_activity(path, data, picture=picture)
    else:
        write_streamed_document(path, data)
    if split:
        for name, key in (("entries", "entries"), ("comments", "comments"), ("comment-metadata", "comment_metadata")):
            write_streamed_document(folder / f"{name}.json", data[key])
        if include_activity and (format != "activitystreams" or path.resolve() != (folder / "activitystreams.json").resolve()):
            write_activity(folder / "activitystreams.json", data, picture=picture)
        atomic_write(folder / "activitystreams-context.json",
                     (Path(__file__).parent / "schemas" / "activitystreams-context.json").read_bytes())
    return path
