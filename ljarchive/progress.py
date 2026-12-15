"""Chronological progress derived from durable checkpoints; no network on reads."""
import json
from collections import Counter, defaultdict
from html.parser import HTMLParser
from urllib.parse import urljoin

from .legacy_text import subject_value
from .storage import atomic_write, dumps
from .entries import is_repost, repost_url
from .gaps import discussion_reason, closed
from .sources import stored_source


class Images(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base, self.urls = base, set()
        self.captions = {}

    def handle_starttag(self, tag, attrs):
        if tag == 'img':
            src = dict(attrs).get('src')
            if src:
                url = urljoin(self.base, src)
                self.urls.add(url)
                caption = dict(attrs).get('alt') or dict(attrs).get('title')
                if caption:
                    self.captions[url] = caption


def entry_material_sources(exporter, entry, *, include_comments=None, images=None):
    from .render import original_url, text_value
    from .userpics import resolve, owner_id
    store, eid = exporter.store, int(entry['itemid'])
    if include_comments is None:
        include_comments = getattr(exporter, "include_comments", True)
    comments = store.comments_for_download(eid) if include_comments else []
    parser = Images(original_url(exporter.client.user, entry))
    pictures = set()
    catalog = store.get('userpic_catalog')
    uid = owner_id(store, catalog)
    for kind, items in (('post', [entry]), ('comment', comments)):
        for item in items:
            parser.feed(text_value(item.get('event' if kind == 'post' else 'body')))
            pic = resolve(item, kind, catalog, owner=exporter.client.user, owner_id=uid)
            if pic['url']:
                pictures.add(pic['url'])
    parser.close()
    requested = [(url, 'userpics') for url in sorted(pictures)]
    if exporter.images if images is None else images:
        requested += [(url, 'images') for url in sorted(parser.urls - pictures)]
    record = {'images': len(parser.urls), 'userpics': len(pictures), 'requested': len(requested),
              'urls': [url for url, _ in requested]}
    return record, [(url, category, parser.base, eid) for url, category in requested]


def material_progress(record, mapping, errors=None):
    from .media import settle_browser_answer
    result = {key: value for key, value in record.items() if key != 'urls'}
    if 'urls' in record:
        urls = [url for url in record['urls'] if mapping.get(url) or
                settle_browser_answer(url, (errors or {}).get(url, {})).get('availability') != 'unavailable']
        result['requested'] = max(0, result.get('requested', len(record['urls'])) - (len(record['urls']) - len(urls)))
        result['saved'] = sum(bool(mapping.get(url)) for url in urls)
        # Asked for several times and not given: shown as links to the original, not chased.
        result['unavailable'] = sum(not mapping.get(url) and closed(settle_browser_answer(url, (errors or {}).get(url, {}))) for url in urls)
    result['missing'] = max(0, result.get('requested', 0) - result.get('saved', 0))
    return result


def coverage_notice(status, materials, *, repost=False, videos=0):
    parts = []
    if status.get('error') and not repost:
        parts.append(discussion_reason(status) or ('ЖЖ отдал не все комментарии' if closed(status) else 'Комментарии получены не полностью'))
    label = 'изображения и юзерпики' if materials.get('userpics') else 'изображения'
    lost = materials.get('unavailable', 0)
    if materials.get('missing', 0) - lost > 0:
        parts.append(f"Не загружены {label}: {materials['missing'] - lost}")
    if lost:
        parts.append(f"Попытки завершены · {label}: {lost}")
    if videos:
        parts.append(f"Не загружены видео: {videos}")
    return ' · '.join(parts)


def timeline(store, *, task=False):
    from .video import missing_by_entry
    missing_videos = missing_by_entry(store)
    statuses = store.get('entry_comments', {})
    materials = store.get('entry_materials', {})
    sync_state = store.get('sync_job', {})
    selected = sync_state.get('selected')
    selected = set(selected) if selected is not None else None
    bodies_done = store.get('bodies_done', False)
    mapping, errors = store.get('media', {}), store.get('media_errors', {})
    counts, authors, screened = defaultdict(int), defaultdict(Counter), defaultdict(int)
    # Aggregate in SQLite; neither HTML bodies nor full threads enter the progress API.
    for row in store.db.execute('''SELECT c.entry_id, u.name, COUNT(*), SUM(CASE WHEN COALESCE(m.state,json_extract(c.payload,'$.state'))='S' THEN 1 ELSE 0 END) FROM comments c
            LEFT JOIN comment_meta m ON m.id=c.id
            LEFT JOIN users u ON u.id=COALESCE(m.posterid,json_extract(c.payload,'$.posterid'))
            GROUP BY c.entry_id,u.name'''):
        counts[row[0]] += row[2]
        screened[row[0]] += row[3]
        if row[1]:
            authors[row[0]][row[1]] += row[2]
    items, by_day = [], Counter()
    scope = sync_state.get('scope') or {}
    def in_period(date):
        return not ((scope.get('start') and date[:10] < scope['start']) or (scope.get('end') and date[:10] > scope['end']))
    linked = None
    if task and scope.get('mode') == 'urls':
        # Until the posts phase has chosen its entries, a link update covers the entries of its links.
        from .client import ExportError
        from .sync import url_id
        linked = set()
        for url in scope.get('urls') or []:
            try:
                linked.add(url_id(store.get('username') or '', url) // 256)
            except ExportError:
                pass
    def in_task(eid, date):
        if selected is not None and sync_state.get('phase') != 'posts':
            return eid in selected
        if linked is not None:
            return eid in linked
        return scope.get('mode') != 'period' or in_period(date)
    from .render import plain
    for row in store.db.execute('''SELECT id,json_extract(payload,'$.eventtime'),
            json_extract(payload,'$.subject'),json_extract(payload,'$.reply_count'),json_extract(payload,'$.repost'),
            CASE WHEN json_type(payload,'$.subject')='object' THEN payload END FROM entries ORDER BY 2,id'''):
        eid, date, title, expected, repost, legacy = row
        if legacy:
            title = subject_value(json.loads(legacy))
        repost = is_repost({"repost": repost})
        if repost:
            expected = 0
        date = date or ''
        # The whole history is always shown; the task's own entries only drive its counts.
        scoped = not task or in_task(eid, date)
        by_day[date[:10]] += 1
        status = statuses.get(str(eid), {})
        mat = material_progress(materials.get(str(eid), {}), mapping, errors)
        # A new run resets bodies_done; entries outside it keep what earlier runs saved.
        done = repost or status.get('done', bodies_done if scoped else True)
        state = 'pending' if not done else 'ready'
        if (status.get('error') and not repost) or (done and mat['missing'] > mat.get('unavailable', 0)) or missing_videos.get(eid):
            state = 'partial'
        elif not done and counts[eid]:
            # Outside the current run nothing is loading: an earlier run left it incomplete.
            state = 'loading' if scoped else 'partial'
        items.append({'id': eid, 'date': date, 'title': plain(title) or 'Без заголовка',
                      'url': f'entries/{eid}.html', 'state': state, 'repost': repost, 'error': None if repost else status.get('error'),
                      'discussion_reason': discussion_reason(status), 'settled': closed(status), 'videos': missing_videos.get(eid, 0),
                      'comments_complete': bool(done), 'comments_skipped': status.get('skipped') == 'not_requested',
                      'screened': 0 if repost else screened[eid],
                      'notice': coverage_notice(status, mat, repost=repost, videos=missing_videos.get(eid, 0)),
                      'comments': 0 if repost else counts[eid], 'expected_comments': expected, 'pages': status.get('pages'),
                      'page': status.get('last_valid_page', max(0, status.get('next_page', 1) - 1)), 'materials': mat,
                      'top': [] if repost else authors[eid].most_common(3)})
        if not scoped:
            items[-1]['outside'] = True
    gaps = []
    for row in store.db.execute('SELECT day,expected FROM days ORDER BY day'):
        missing = max(0, row[1] - by_day[row[0]])
        if missing:
            gaps.append({'date': row[0], 'count': missing})
    items.sort(key=lambda item: (item['date'], item['id']))
    result = {'entries': items, 'gaps': gaps, 'known': len(items), 'expected': len(items) + sum(g['count'] for g in gaps),
              'ready': sum(i['state'] == 'ready' for i in items), 'partial': sum(i['state'] == 'partial' for i in items)}
    if task:
        # Progress of the current (or last) task: its entries and the days of its period still missing entries.
        mine = [i for i in items if not i.get('outside')]
        missing = sum(g['count'] for g in gaps if scope.get('mode') != 'period' or in_period(g['date']))
        result['task'] = {'expected': len(mine) + missing, 'ready': sum(i['state'] == 'ready' for i in mine)}
        if linked is not None and (selected is None or sync_state.get('phase') == 'posts'):
            # Links to entries not saved yet are part of the run too.
            result['task']['expected'] = max(result['task']['expected'], len(linked))
    return result


def write_timeline(store, report):
    from .render import ENV
    data = timeline(store)
    atomic_write(store.folder / 'assets' / 'timeline-data.js', 'window.TIMELINE=' + dumps(data).replace('<', '\\u003c') + ';')
    atomic_write(store.folder / 'timeline.html', ENV.get_template('timeline.html').render(user=report['username'], report=report))


def preview_entry(store, eid):
    """Render one committed post while the writer continues. Never fetch media here."""
    from .render import ENV, safe_content, original_url, plain, threaded, prose_format
    from .userpics import describe
    from .presentation import reaction_view
    from .video import missing_by_entry
    from .comment_state import comment_view
    from .media import Media
    import threading
    row = store.db.execute('SELECT payload FROM entries WHERE id=?', (eid,)).fetchone()
    if not row:
        return None
    entry, user = json.loads(row[0]), store.get('username')
    comments = [] if is_repost(entry) else threaded(store.comments(eid))
    pictures = describe(store, [entry], comments)
    media = Media(store.folder, False, threading.Event())
    media.mapping = store.get('media', {})
    media.videos, media.video_embeds = store.get('videos', {}), store.get('video_embeds', {})
    media.external_embeds = store.get('external_embeds', {})
    url = original_url(user, entry)
    try:
        names = {c['id']: c.get('identity_display') or c.get('user') or 'Аноним' for c in comments}
        settled = closed(store.get('entry_comments', {}).get(str(eid)))
        for c in comments:
            c.update(comment_view(c, settled=settled))
            c.update(user=c.get('user') or 'Аноним', parent_user=names.get(c.get('parentid')), by_owner=c.get('user') == user,
                     userpic_view=pictures['comment'].get(str(c['id'])),
                     subject_text=plain(subject_value(c)), prose_format=prose_format(c.get('body'), c.get('props')),
                     reaction_view=reaction_view(c.get('reactions')),
                     html=safe_content(c['display_body'], url, {}, media, set(), thread_id=c.get('dtalkid')))
        security = entry.get('security', 'public')
        summary = {'title': plain(subject_value(entry)) or 'Без заголовка', 'date': entry.get('eventtime', ''),
                   'security': security, 'security_label': {'private': 'Личная', 'usemask': 'Для друзей / группы', 'restricted': 'Ограниченный доступ'}.get(security, security),
                   'repost': is_repost(entry), 'repost_url': repost_url(entry), 'userpic': pictures['post'].get(str(eid)), 'tags': [], 'reactions': reaction_view(store.reactions('post').get(eid))}
        return ENV.get_template('entry.html').render(user=user, entry=entry, summary=summary, comments=comments,
                     comments_skipped=store.get('entry_comments', {}).get(str(eid), {}).get('skipped') == 'not_requested',
                     content=safe_content(entry.get('event'), url, {}, media, set(), expand_cuts=True), original=url,
                     post_format=prose_format(entry.get('event'), entry.get('props')), current=[], newer=None, older=None,
                     coverage_notice=coverage_notice(store.get('entry_comments', {}).get(str(eid), {}),
                         material_progress(store.get('entry_materials', {}).get(str(eid), {}), media.mapping, store.get('media_errors', {})), repost=is_repost(entry),
                         videos=missing_by_entry(store).get(eid, 0)),
                     preview=True, report={'created_at': store.get('started_at', ''), 'source': stored_source(store), 'defer_activitystreams':store.get('defer_activitystreams')})
    finally:
        media.close()
