"""Portable, lossless source data. No HTML templates, CSS, renderer or network calls."""
import hashlib
import json
import os
from contextlib import contextmanager
from tempfile import NamedTemporaryFile
from pathlib import Path

from .reactions import reaction_report
from .storage import atomic_write
from .userpics import describe

SCHEMA_VERSION = 1


def snapshot(store):
    from .personal import account_data
    from .sources import stored_source
    entries = sorted(store.entries(), key=lambda item: int(item["itemid"]))
    comments = store.comments()
    return {
        "source": stored_source(store),
        "account": account_data(store),
        "schema_version": SCHEMA_VERSION,
        "journal": {"username": store.get("username"), "id": store.get("journal_id"),
                    **({"feed_pin": pin} if (pin := store.feed_pin()) else {})},
        "scope": {"entry_limit": store.get("entry_limit"), "started_at": store.get("started_at"),
                  "comments_requested": store.get("comments_requested", True),
                  "last_sync": store.get("sync_job", {}).get("scope")},
        "entries": entries,
        "comments": comments,
        "comment_metadata": [dict(row) for row in store.db.execute("SELECT * FROM comment_meta ORDER BY id")],
        "users": [dict(row) for row in store.db.execute("SELECT id,name AS username FROM users ORDER BY id")],
        "media": store.get("media", {}),
        "media_errors": store.get("media_errors", {}),
        "media_downloads": store.get("media_downloads", {}),
        "videos": store.get("videos", {}),
        "video_embeds": store.get("video_embeds", {}),
        "external_embeds": store.get("external_embeds", {}),
        "userpics": describe(store, entries, comments),
        "versions": [{"kind": r[0], "id": r[1], "saved_at": r[2], "record": json.loads(r[3])}
                     for r in store.db.execute("SELECT kind,object_id,saved_at,payload FROM versions ORDER BY saved_at,kind,object_id,digest")],
        "coverage": {"posts_done": bool(store.get("posts_done")), "comments_done": bool(store.get("bodies_done")),
                     "reactions": reaction_report(store, entries, comments), "discussions": store.get("entry_comments", {}),
                     "reaction_count_attempts": store.get('reaction_count_attempts', {}),
                     "unavailable_entries": {str(eid): store.get('sync_job', {}).get('unavailable_attempts', {}).get(str(eid), 1)
                                             for eid in store.get('sync_job', {}).get('unavailable', [])},
                     "personal_requested": store.get("personal_requested", {})},
    }


@contextmanager
def json_file(path, *, newline=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    import psutil
    prefix = ".journal-archive-" + hashlib.sha256(os.fsencode(path.name)).hexdigest()[:20] + "."
    for leftover in path.parent.glob(prefix + "*.tmp"):
        process = leftover.name[len(prefix):].split(".",1)[0]
        if process.isascii() and process.isdigit() and len(process) <= 9 and not psutil.pid_exists(int(process)):
            leftover.unlink(missing_ok=True)
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=prefix + str(os.getpid()) + ".", suffix=".tmp", delete=False)
    try:
        with stream:
            yield stream
            if newline:
                stream.write("\n")
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def write_document(path, data):
    with json_file(path) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)


def write_activity(path, data):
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
        header = activity_projection(data, emit_item)
        stream.write("],")
        for name, value in header.items():
            stream.write(json.dumps(name) + ":")
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            stream.write(",")
        stream.write('"ja:source":{"type":"Document","name":"archive.json","mediaType":"application/json","content":"')
        digest = hashlib.sha256()
        encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        # Hash and quote the same UTF-8 source in bounded batches.
        chunks = []
        size = 0
        def emit():
            block = "".join(chunks)
            digest.update(block.encode("utf-8"))
            stream.write(json.dumps(block, ensure_ascii=False)[1:-1])
            chunks.clear()

        for part in encoder.iterencode(data):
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
    data = snapshot(store)
    folder = store.folder / "data"
    filename = "activitystreams.json" if format == "activitystreams" else "archive.json"
    path = Path(path) if path else folder / filename
    if format == "activitystreams":
        write_activity(path, data)
    else:
        write_document(path, data)
    if split:
        for name, key in (("entries", "entries"), ("comments", "comments"), ("comment-metadata", "comment_metadata")):
            write_document(folder / f"{name}.json", data[key])
        if include_activity and (format != "activitystreams" or path.resolve() != (folder / "activitystreams.json").resolve()):
            write_activity(folder / "activitystreams.json", data)
        atomic_write(folder / "activitystreams-context.json",
                     (Path(__file__).parent / "schemas" / "activitystreams-context.json").read_bytes())
    return path
