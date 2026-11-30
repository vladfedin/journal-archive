"""Deterministic, offline statistics derived from the portable source snapshot."""
from collections import defaultdict
from datetime import datetime, timezone
from html import unescape
from itertools import pairwise
import re

from .legacy_text import subject_value, readable


def date_of(record, field='date'):
    from .dates import source_datetime
    moment = source_datetime(record.get(field))
    if moment is not None:
        return moment.date()
    if field == 'date' and record.get('datepostunix'):
        try:
            return datetime.fromtimestamp(int(record['datepostunix']), timezone.utc).date()
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return None


def title_of(entry):
    return unescape(re.sub(r'<[^>]*>', '', str(readable(subject_value(entry)) or 'Без заголовка'))).strip()


def statistics(data, *, read_comments=None, save_discussion=None):
    from .comment_state import comment_view
    entries = {int(e['itemid']): e for e in data.get('entries', [])}
    from .entries import is_repost
    repost_ids = {eid for eid, entry in entries.items() if is_repost(entry)}
    if read_comments is None:
        unique = {int(c['id']): c for c in data.get('comments', []) if int(c.get('jitemid') or 0) not in repost_ids}
        read_comments = unique.values

    def records():
        return (c for c in read_comments() if int(c.get('jitemid') or 0) not in repost_ids)
    journal = data.get('journal', {})
    names = {int(u['id']): u.get('username') for u in data.get('users', [])}
    owner_name = (journal.get('username') or '').lower().replace('-', '_')
    owner_id = journal.get('id')
    people, yearly, edges = {}, {}, {}
    events, by_entry = defaultdict(list), defaultdict(list)
    comment_index = []
    source = data.get("source") or {}
    personal_journal = source.get("type") != "community" and not source.get("is_community")
    exchange = {}
    def count_exchange(person, year, field):
        row = exchange.setdefault(person, {})
        counts = row.setdefault(year or 'unknown', {'received': 0, 'answered': 0})
        counts[field] += 1
    unknown_dates = anonymous = deleted = dangling = 0

    def author_key(c):
        uid = int(c.get('posterid') or 0)
        name = c.get('user') or names.get(uid)
        if not uid and not name:
            return None
        canonical = (name or '').lower().replace('-', '_')
        owner = bool((owner_id and uid == int(owner_id)) or (canonical and canonical == owner_name))
        return 'owner' if owner else f'user:{uid}' if uid else 'name:' + canonical

    def author(c):
        key = author_key(c)
        if key is None:
            return None
        uid = int(c.get('posterid') or 0)
        name = c.get('user') or names.get(uid)
        owner = key == 'owner'
        if key not in people:
            people[key] = {'id': key, 'name': c.get('identity_display') or name or f'Пользователь #{uid}', 'owner': owner,
                           'comments': 0, 'posts': set(), 'years': {}, 'first': None, 'last': None}
        elif c.get('identity_display'):
            people[key]['name'] = c['identity_display']
        return key

    # Resolve parents even when a child appears earlier in ID order.
    parents_needed = {int(c['parentid']) for c in records() if c.get('parentid')}
    parents = {}
    for c in records():
        person = author(c)
        cid = int(c['id'])
        if cid in parents_needed:
            parents[cid] = int(c.get('jitemid') or 0), person
    del parents_needed
    count = 0
    for c in records():
        count += 1
        cid, eid = int(c['id']), int(c.get('jitemid') or 0)
        day, person = date_of(c), author_key(c)
        year = str(day.year) if day else None
        link = f'entries/{eid}.html#comment-{cid}'
        view = comment_view(c)
        excerpt = unescape(re.sub(r'<[^>]*>', ' ', str(view['display_body'] or '')))
        excerpt = ' '.join(excerpt.split())
        discussion = {'id': cid, 'entry': eid, 'person': person, 'year': year,
                              'date': str(c.get('date') or (day.isoformat() if day else '')),
                              'day': day.isoformat() if day else '', 'url': link,
                              'excerpt': excerpt[:180] + ('…' if len(excerpt) > 180 else ''),
                              'state': c.get('state', 'A'), 'state_label': view['state_label']}
        deleted += c.get('state') in ('D', 'X')
        unknown_dates += day is None
        anonymous += person is None
        if year:
            totals = yearly.setdefault(year, {'comments': 0, 'identified': 0, 'posts': set()})
            totals['comments'] += 1
            totals['identified'] += person is not None
            totals['posts'].add(eid)
        if person:
            p = people[person]
            p['comments'] += 1
            p['posts'].add(eid)
            if day:
                stamp = day.isoformat()
                p['first'] = min(p['first'] or stamp, stamp)
                p['last'] = max(p['last'] or stamp, stamp)
                bucket = p['years'].setdefault(year, {'comments': 0, 'posts': set(), 'url': link})
                bucket['comments'] += 1
                bucket['posts'].add(eid)
                events[person].append((day, cid, eid))
        if day:
            by_entry[eid].append((day, cid, person))
        if personal_journal and person != 'owner':
            count_exchange(person or 'anonymous', year, 'received')
        parent = parents.get(int(c.get('parentid') or 0))
        target = None
        if c.get('parentid') and (parent is None or parent[0] != eid):
            dangling += 1
            if personal_journal and person == 'owner':
                count_exchange('missing_parent', year, 'answered')
                discussion['reply_to'] = 'missing_parent'
        elif parent:
            target = parent[1]
            if personal_journal and person == 'owner' and target != 'owner':
                count_exchange(target or 'anonymous', year, 'answered')
                discussion['reply_to'] = target or 'anonymous'
        if save_discussion is None:
            comment_index.append(discussion)
        else:
            save_discussion(discussion)
        if person and target and person != target:
            edge = edges.setdefault((person, target), {'source': person, 'target': target,
                                                       'count': 0, 'years': {}, 'examples': []})
            edge['count'] += 1
            bucket = edge['years'].setdefault(year or 'unknown', {'count': 0, 'url': link})
            bucket['count'] += 1
            if len(edge['examples']) < 5:
                edge['examples'].append(link)

    for p in people.values():
        p['posts'] = len(p['posts'])
        for bucket in p['years'].values():
            bucket['posts'] = len(bucket['posts'])
    for totals in yearly.values():
        totals['posts'] = len(totals['posts'])
    published_counts = {}
    for entry in entries.values():
        day = date_of(entry, 'eventtime')
        if day:
            year = str(day.year)
            published_counts[year] = published_counts.get(year, 0) + 1
    revivals = []
    for eid, rows in by_entry.items():
        if eid not in entries:
            continue
        rows.sort()
        published = date_of(entries[eid], 'eventtime')
        previous_day, previous_id = published, None
        best = None
        for day, cid, person in rows:
            if previous_day and (day - previous_day).days >= 365:
                finding = {'entry': eid, 'title': title_of(entries[eid]), 'days': (day - previous_day).days,
                           'date': day.isoformat(), 'person': person,
                           'url': f'entries/{eid}.html#comment-{cid}',
                           'previous_url': f'entries/{eid}.html' + (f'#comment-{previous_id}' if previous_id else ''),
                           'first_comment': previous_id is None}
                if best is None or finding['days'] > best['days']:
                    best = finding
            previous_day, previous_id = day, cid
        if best:
            revivals.append(best)
    returns = []
    for person, rows in events.items():
        rows.sort()
        if len(rows) < 2:
            continue
        gap, a, b = max((b[0] - a[0], a, b) for a, b in pairwise(rows))
        if gap.days >= 365:
            returns.append({'person': person, 'days': gap.days, 'date': b[0].isoformat(),
                            'url': f'entries/{b[2]}.html#comment-{b[1]}',
                            'previous_url': f'entries/{a[2]}.html#comment-{a[1]}'})
    coverage = data.get('coverage', {})
    discussions = coverage.get('discussions', {})
    confirmed = sum(eid in repost_ids or bool(discussions.get(str(eid), {}).get('done')) for eid in entries)
    # A period refresh may be complete while other discussions remain unknown.
    complete = confirmed == len(entries) if discussions else bool(coverage.get('comments_done'))
    post_years = [d.year for e in entries.values() if (d := date_of(e, 'eventtime'))]
    years = sorted(set(map(int, yearly)) | set(post_years))
    years = list(range(years[0], years[-1] + 1)) if years and years[-1] - years[0] <= 300 else years
    return {'schema_version': 1, 'journal': journal, 'years': list(map(str, years)), 'yearly': yearly,
            'published': published_counts, 'exchange': exchange,
            'totals': {'posts': len(entries), 'reposts': len(repost_ids), 'comments': count, 'people': len(people),
                       'deleted': deleted, 'unknown_dates': unknown_dates, 'anonymous': anonymous,
                       'missing_parents': dangling},
            'coverage': {'discussions_complete': complete, 'confirmed_posts': confirmed,
                         'posts_complete': bool(coverage.get('posts_done')), 'scope': data.get('scope', {})},
            'people': sorted(people.values(), key=lambda p: (-p['comments'], p['id'])),
            'edges': sorted(edges.values(), key=lambda e: (-e['count'], e['source'], e['target'])),
            'discussions': {'posts': [{'id': eid, 'title': title_of(entry), 'date': entry.get('eventtime', ''),
                                       'url': f'entries/{eid}.html'} for eid, entry in sorted(entries.items())],
                            'comments': sorted(comment_index, key=lambda c: (c['day'], c['id']))},
            'revivals': sorted(revivals, key=lambda r: (-r['days'], r['entry']))[:30],
            'returns': sorted(returns, key=lambda r: (-r['days'], r['person']))[:30]}


def statistics_source(store, *, include_comments=True):
    return {'source': store.get('source'), 'journal': {'username': store.get('username'), 'id': store.get('journal_id')},
                       'entries': store.entries(), 'comments': store.comments() if include_comments else [],
                       'scope': {'entry_limit': store.get('entry_limit'),
                                 'last_sync': store.get('sync_job', {}).get('scope')},
                       'coverage': {'posts_done': store.get('posts_done'),
                                    'comments_done': store.get('bodies_done'),
                                    'discussions': store.get('entry_comments', {})}}


def write_statistics(store, report):
    import sqlite3
    from contextlib import closing
    from .storage import dumps

    # Sort the reader's discussion index on disk; its excerpts can exceed the size of the database.
    with closing(sqlite3.connect('')) as db:
        db.execute("CREATE TABLE discussion(day TEXT, id INTEGER, payload TEXT, PRIMARY KEY(day,id)) WITHOUT ROWID")
        def save(row):
            db.execute("INSERT INTO discussion VALUES(?,?,?)", (row['day'], row['id'], dumps(row)))
        source = statistics_source(store, include_comments=False)
        read_comments = store.iter_comments
        if store.db.execute("SELECT 1 FROM comments WHERE id != CAST(json_extract(payload,'$.id') AS INTEGER) LIMIT 1").fetchone():
            # A damaged archive can contain the same logical ID twice. As in snapshot
            # statistics, its first position and last eligible value both matter.
            import json
            from .entries import is_repost
            repost_ids = {int(e['itemid']) for e in source['entries'] if is_repost(e)}
            db.execute("CREATE TABLE deduplicated(id INTEGER PRIMARY KEY, position INTEGER, payload TEXT)")
            db.executemany("INSERT INTO deduplicated VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                           ((int(c['id']), i, dumps(c)) for i, c in enumerate(store.iter_comments())
                            if int(c.get('jitemid') or 0) not in repost_ids))
            def read_comments():
                return (json.loads(payload) for payload, in db.execute("SELECT payload FROM deduplicated ORDER BY position"))
        data = statistics(source, read_comments=read_comments, save_discussion=save)
        data['generated_at'] = datetime.now(timezone.utc).isoformat()
        def records():
            return (r[0] for r in db.execute("SELECT payload FROM discussion ORDER BY day,id"))
        write_statistics_data(store.folder, data, report, discussion_records=records)


def write_statistics_data(folder, data, report, *, discussion_records=None):
    """Publish derived statistics without writing the source snapshot or SQLite."""
    from .render import ENV
    from .storage import atomic_write, dumps
    from .data import json_file
    summary = {k: v for k, v in data.items() if k != 'discussions'}
    discussion = data.get('discussions', {})

    def emit_group(stream, fields, *, script=False):
        stream.write('{')
        for key, value in fields.items():
            stream.write(dumps(key) + ':')
            encoded = dumps(value)
            stream.write(encoded.replace('<', '\\u003c') if script else encoded)
            stream.write(',')
        stream.write('"comments":[')
        rows = discussion_records() if discussion_records is not None else map(dumps, discussion.get('comments', []))
        for index, row in enumerate(rows):
            if index:
                stream.write(',')
            stream.write(row.replace('<', '\\u003c') if script else row)
        stream.write(']}')

    with json_file(folder / 'data/statistics.json', mode=0o666) as stream:
        stream.write(dumps(summary)[:-1] + ',"discussions":')
        emit_group(stream, {'posts': discussion.get('posts', [])})
        stream.write('}')
    atomic_write(folder / 'assets' / 'statistics-data.js',
                 'window.ARCHIVE_STATS=' + dumps(summary).replace('<', '\\u003c') + ';')
    with json_file(folder / 'assets/discussions-data.js', newline=False, mode=0o666) as stream:
        stream.write('window.ARCHIVE_DISCUSSIONS=')
        emit_group(stream, {'posts': discussion.get('posts', []),
                            'people': [{'id': p['id'], 'name': p['name']} for p in data['people']],
                            'generated_at': data.get('generated_at')}, script=True)
        stream.write(';')
    from pathlib import Path
    atomic_write(folder / 'assets' / 'discussions.js', (Path(__file__).parent / 'static' / 'discussions.js').read_bytes())
    atomic_write(folder / 'discussions.html', ENV.get_template('discussions.html').render(
        user=report['username'], report=report))
    from .fulltext import JOURNAL_PARTS
    atomic_write(folder / 'assets' / 'vocabulary.js', (Path(__file__).parent / 'static' / 'vocabulary.js').read_bytes())
    atomic_write(folder / 'vocabulary.html', ENV.get_template('vocabulary.html').render(
        user=report['username'], report=report, stats=data, parts=JOURNAL_PARTS))
    atomic_write(folder / 'statistics.html', ENV.get_template('statistics.html').render(
        user=report['username'], report=report, stats=data))
