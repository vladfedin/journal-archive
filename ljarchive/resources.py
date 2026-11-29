"""Estimate text archive space from the journal observed so far; media sizes are unknown."""
import shutil

import psutil


def estimate(store, *, comments=True, selected=None):
    rows, post_bytes = store.db.execute("SELECT count(*), total(length(CAST(payload AS BLOB))) FROM entries").fetchone()
    saved, comment_bytes = store.db.execute("SELECT count(*),total(length(CAST(payload AS BLOB))) FROM comments").fetchone()
    version_bytes = store.db.execute("SELECT total(length(CAST(payload AS BLOB))) FROM versions").fetchone()[0]
    observed = int(post_bytes + comment_bytes + version_bytes)
    remaining = replies = 0
    if comments:
        for eid, count, fetched in store.db.execute("""SELECT e.id, coalesce(json_extract(e.payload,'$.reply_count'),0),
            (SELECT count(*) FROM comments WHERE entry_id=e.id) FROM entries e
            WHERE coalesce(json_extract(e.payload,'$.repost'),0) NOT IN (1,'1')"""):
            if selected is None or eid in selected:
                try:
                    count = max(0,int(count))
                except (TypeError, ValueError, OverflowError):
                    continue
                replies += count
                remaining += max(0,count-fetched)
    # No reliable sample early in a run. Use 1 KiB per missing text until bodies arrive.
    source = observed + remaining * max(1024, comment_bytes / max(saved, 1))
    deferred = bool(store.get('defer_activitystreams'))
    disk = int(source * (5 if deferred else 9))
    memory = int(source * (4 if deferred else 6)) + (64 << 20)
    try:
        free = shutil.disk_usage(store.folder).free
    except OSError:
        free = None
    try:
        available = psutil.virtual_memory().available
    except (OSError, RuntimeError, NotImplementedError):
        available = None
    return {'entries':rows, 'expected_comments':int(replies), 'estimated_disk':disk, 'estimated_ram':memory,
            'free_disk':free, 'available_ram':available, 'low_disk':free is not None and disk > free,
            'low_ram':available is not None and memory > available}
