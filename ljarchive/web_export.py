"""Resumable web reads. Save the first discussion page with each post."""
import json

from .client import AuthenticationRequired, HTTPError, IncompleteData
from .reactions import display_id
from .storage import atomic_write, dumps


def merge_entry(store, entry):
    old = store.db.execute('SELECT payload FROM entries WHERE id=?', (entry['itemid'],)).fetchone()
    if not old:
        return entry
    previous = json.loads(old[0])
    if display_id(previous) not in (None, entry['ditemid']):
        raise IncompleteData('ID записи не совпадает с сохранённым.')
    if entry['security'] == 'restricted' and previous.get('security') in ('private', 'usemask'):
        entry['security'] = previous['security']
    entry['props'] = {**(previous.get('props') or {}), **entry['props']}
    entry['props'].pop('sticky', None)  # The observed front page is authoritative.
    previous.pop('source_status', None)
    if entry['security'] == 'public':
        previous.pop('allowmask', None)
    return {**previous, **entry}


def save_first_page(job, entry, doc):
    if not job.include_comments:
        return
    from .exporter import normalize_thread
    eid = entry['itemid']
    try:
        page = doc.discussion(entry['ditemid'], 1)
        items, users = normalize_thread(page['comments'], eid)
    except IncompleteData:
        return  # The separate discussion stage will retry the missing page.
    atomic_write(job.folder / 'raw' / f'comments-{eid}-page-1.json', dumps(page))
    job.save_thread(items, users)
    ids = sorted({c['id'] for c in items})
    status = {'web_order': [c['id'] for c in items if 'body' not in c],
              'next_page': 2 if page['pages'] > 1 else 1, 'done': False, 'pages': page['pages'],
              'last_valid_page': 1, 'last_valid_ids': ids, 'valid_seen_ids': ids, 'seen_ids': ids,
              'listing_complete': page['pages'] == 1, 'listed_stubs': sorted(job.listed_stubs(items))}
    with job.store.db:
        statuses = job.store.get('entry_comments', {})
        statuses[str(eid)] = status
        job.store.set('entry_comments', statuses)


def rows(job, scope, skip):
    from .sync import url_id
    web = job.client.web
    if scope and scope.mode == 'urls':
        yield [(url_id(job.client.user, url), '') for url in scope.urls], None
        return
    seen = set()
    while True:
        job.update('posts', f'Читаем ленту · с позиции {skip + 1}')
        doc = web.read(f'/?skip={skip}') if skip else web.home
        entries, following = doc.listing(skip)
        ids = {did for did, _ in entries}
        if (ids and not ids - seen) or (not ids and following and not doc.page['entries']):
            raise IncompleteData('ЖЖ повторил страницу ленты. Прогресс сохранён.')
        seen.update(ids)
        yield entries, following
        if not following:
            return
        skip = following


def posts(job):
    web, store = job.client.web, job.store
    trial = job.entry_limit is not None
    scope = None if trial else job.scope
    if trial and store.get('posts_done'):
        job.selected_ids = set(store.get('recent_ids', []))
        return
    ids = list(store.get('web_trial_ids', [])) if trial else list(job.state['seen'])
    skip = 0 if trial else job.state.get('web_skip', 0)
    resume_tail = not trial and job.state.get('web_listed') and scope.mode != 'urls'
    # A resumed job also checks the front page for newly published posts.
    def batches():
        if skip:
            # Spend the resume budget on the saved cursor, even when a period
            # has not reached its first matching entry yet.
            yield web.home.listing()[0], skip
        if resume_tail:
            previous = set(job.state.get('web_head', []))
            for entries, following in rows(job, scope, 0):
                yield entries, None
                if not previous or any(did in previous and did != pin for did, _ in entries):
                    break
            return
        yield from rows(job, scope, skip)

    pin = web.pin
    with store.db:
        store.observe_feed_pin(pin)
    job.media()  # Before the first post's page: it can skip pictures the archive already has.
    for page_index, (entries, following) in enumerate(batches()):
        if not trial and page_index == 0 and scope.mode != 'urls' and not resume_tail:
            job.checkpoint(web_head=[did for did, _ in entries])
        if trial and pin:
            entries = [row for row in entries if row[0] != pin]
            if not following:
                entries.append((pin, ''))
        for did, day in entries:
            if trial and len(ids) >= job.entry_limit:
                break
            if did // 256 in ids or (scope and day and not scope.includes(day)):
                continue
            job.client.check()
            job.update('posts', f'Запись #{did // 256} · сохранено {len(ids)}', entry_id=did // 256)
            try:
                entry, doc = web.post(did, job.include_comments)
            except (HTTPError, AuthenticationRequired) as exc:
                if trial or exc.status not in (403, 404, 410):
                    raise
                eid = did // 256
                old = store.db.execute('SELECT payload FROM entries WHERE id=?', (eid,)).fetchone()
                if old and display_id(json.loads(old[0])) == did:
                    with store.db:
                        store.save_entry({**json.loads(old[0]), 'source_status': 'not_returned'})
                job.checkpoint(unavailable=sorted(set(job.state['unavailable']) | {did // 256}),
                               web_http={**job.state.get('web_http', {}), str(eid): exc.status},
                               web_missing={**job.state.get('web_missing', {}), str(eid): did})
                continue
            if scope and not scope.includes(entry['eventtime'][:10]):
                continue
            entry = merge_entry(store, entry)
            ids.append(entry['itemid'])
            if trial:
                with store.db:
                    store.save_entry(entry)
                    store.set('web_trial_ids', ids)
            else:
                job.accept(entry)
                job.state.get('web_http', {}).pop(str(entry['itemid']), None)
                job.state.get('web_missing', {}).pop(str(entry['itemid']), None)
            save_first_page(job, entry, doc)
            job.client.source['capabilities']['posts'] = 'available'
            job.entry_saved(entry)
        if trial and len(ids) >= job.entry_limit:
            break
        if not trial and following:
            job.checkpoint(web_skip=following)
    job.flush_reactions()
    job.selected_ids = set(ids)
    if trial:
        with store.db:
            store.set('recent_ids', ids)
            store.set('recent_expected', len(ids))
            store.set('refresh_recent', False)
            store.set('web_trial_ids', [])
            store.set('posts_done', True)
            if job.reader or len(ids) < job.entry_limit:
                from .exporter import recent_window
                chosen = [e for e in store.iter_entries() if e['itemid'] in job.selected_ids]
                window = recent_window(chosen) if len(ids) == job.entry_limit else None
                store.mark_absent_entries(job.selected_ids, within=window)
            else:
                store.retain_recent_entries(ids)
    else:
        if not resume_tail and scope.mode != 'urls':
            with store.db:
                absent = store.mark_absent_entries(job.selected_ids, includes=scope.includes)
            job.checkpoint(unavailable=sorted(set(job.state['unavailable']) | set(absent)),
                           web_absent=absent)
        job.checkpoint(phase='comments', selected=ids, web_skip=0, web_listed=True)


def discussion(job, entry, page, thread=None):
    did = display_id(entry)
    if not did:
        raise IncompleteData('В архиве отсутствует полный адрес записи.')
    suffix = f'thread={thread}' if thread else ('view=comments' if page == 1 else f'page={page}')
    try:
        doc = job.client.web.read(f'/{did}.html?{suffix}')
        return doc.discussion(did, page, thread)
    except (HTTPError, AuthenticationRequired) as exc:
        if exc.status not in (403, 404, 410):
            raise
        raise IncompleteData(str(exc)) from exc
