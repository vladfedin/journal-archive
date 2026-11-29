"""Polite, finite retries, including the server's full Retry-After deadline."""
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


class SourceCoolingDown(BaseException):
    """Leave a nested browser/player read before its wait; do not count a failed attempt."""


def retry_after(value, *, now=None):
    value = str(value or "").strip()
    if value.isdigit():
        return float(value)
    try:
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return max(0.0, deadline.timestamp() - (now if now is not None else datetime.now(timezone.utc).timestamp()))
    except (ValueError, TypeError, OverflowError):
        return 0.0


def backoff(attempt, header="", *, limited=False):
    return max(retry_after(header), min(8, (2 if limited else 1) * 2 ** attempt))


def restored_deadline(store):
    """Keep server deadlines; discard obsolete long local backoffs on upgrade."""
    import time
    deadline = store.get('request_not_before', 0)
    info = store.get('request_wait', {})
    if info.get('server_delay') or info.get('reason') == 'restored' or not info:
        return deadline
    return min(deadline, time.time() + 8) if info.get('reason') != 'incomplete' else 0


def login_cooldowns(client, folder, store):
    """Persist a server wait even before a new journal is confirmed to exist."""
    if store is not None:
        restore_cooldowns(client, store)
    path = folder.parent / '.jobs' / 'login-waits.sqlite3'
    budget = client.budget
    if path.is_file():
        with closing(sqlite3.connect(path)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='waits'").fetchone():
                for host, cutoff in db.execute('SELECT host,until FROM waits WHERE archive=? AND until>?',
                                                (folder.name, time.time())):
                    if cutoff > budget.cooldowns.get(host, {}).get('retry_at', 0):
                        budget.cooldowns[host] = {'host': host, 'retry_at': cutoff, 'reason': 'restored'}
    if store is not None:
        return

    def save(deadline):
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS waits(archive TEXT, host TEXT, until REAL, PRIMARY KEY(archive,host))')
            db.execute('DELETE FROM waits WHERE until<=?', (time.time(),))
            db.executemany('INSERT INTO waits VALUES(?,?,?) ON CONFLICT(archive,host) DO UPDATE SET until=max(until,excluded.until)',
                           ((folder.name, host, info['retry_at']) for host, info in budget.cooldowns.items()))
    client.save_cooldown = budget.save_cooldown = save


def bind_cooldown_checkpoint(client, store):
    def save(deadline):
        with store.db:
            store.set('request_cooldowns', client.budget.cooldowns)
            store.set('request_not_before', deadline)
            store.set('request_wait', client.budget.wait_info)
    client.save_cooldown = client.budget.save_cooldown = save


def restore_cooldowns(client, store):
    """Older checkpoints have one wait; preserve its host, or its global scope if unknown."""
    import time
    budget = client.budget
    now = time.time()
    budget.cooldowns = {host: info for host, info in store.get('request_cooldowns', {}).items()
                        if info.get('retry_at', 0) > now}
    deadline = restored_deadline(store)
    if deadline > now:
        info = {'reason': 'restored', **store.get('request_wait', {}), 'retry_at': deadline}
        host = info.get('host') or ''
        if budget.cooldowns.get(host, {}).get('retry_at', 0) < deadline:
            budget.cooldowns[host] = info

    bind_cooldown_checkpoint(client, store)
