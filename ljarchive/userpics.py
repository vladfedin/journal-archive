"""Resolve the picture attached to each item; never substitute a comment author's current avatar.

When LJ does not say which userpic the journal owner chose, the owner's default userpic is
shown and marked as assumed. Other authors' defaults are unknown without extra requests, so
their pages show a neutral placeholder. Neither case is a gap to download again.
"""
from urllib.parse import urlsplit
from .entries import author


def picture_url(value):
    if not isinstance(value, str) or not value:
        return None
    if value.startswith('//'):
        value = 'https:' + value
    try:
        parts = urlsplit(value)
        if parts.scheme not in ('https', 'http') or not parts.hostname or parts.username or parts.password or parts.port not in (None, 80, 443):
            return None
    except ValueError:
        return None
    return value


def resolve(item, kind, catalog=None, media=None, owner=None, owner_id=None):
    props = item.get('props') if isinstance(item.get('props'), dict) else {}
    keyword = props.get('picture_keyword')
    result = {'url': None, 'path': None, 'keyword': keyword, 'selection': 'unknown'}
    # Extra=1 returns the userpic selected for this particular comment.
    for field in ('poster_userpic_url', 'userpic'):
        if field in item:
            value = item[field]
            present = bool(value)
            if isinstance(value, dict):
                value = value.get('url')
            url = picture_url(value)
            result.update(url=url, selection='selected' if url else 'unknown' if present else 'none')
            break
    else:
        if kind == 'comment':
            if not item.get('posterid') or item.get('state') in ('D', 'X'):
                result['selection'] = 'none'
        elif catalog is not None and author(item, owner) == owner:
            keywords, urls = catalog.get('pickws') or [], catalog.get('pickwurls') or []
            if keyword:
                matches = [picture_url(url) for key, url in zip(keywords, urls) if key == keyword]
                if matches and matches[0]:
                    result.update(url=matches[0], selection='keyword')
            else:
                url = picture_url(catalog.get('defaultpicurl'))
                result.update(url=url, selection='default' if url else 'none')
    if result['selection'] == 'unknown' and catalog is not None:
        mine = (author(item, owner) == owner) if kind == 'post' else (
            owner_id is not None and str(item.get('posterid')) == str(owner_id))
        default = picture_url(catalog.get('defaultpicurl')) if mine else None
        if default:
            result.update(url=default, selection='assumed_default')
    result['path'] = (media or {}).get(result['url']) if result['url'] else None
    return result


def owner_id(store, catalog):
    # The keyword catalog belongs to the login account; it is the journal itself only for own journals.
    return store.get('journal_id') if catalog is not None else None


def picture_resolver(store, media=None):
    from functools import partial
    catalog = store.get('userpic_catalog')
    mapping = store.get('media', {}) if media is None else media
    return partial(resolve, catalog=catalog, media=mapping, owner=store.get('username'),
                   owner_id=owner_id(store, catalog))


def picture_items(store, kind, records, media=None):
    picture = picture_resolver(store, media)
    key = 'itemid' if kind == 'post' else 'id'
    for item in records:
        yield str(item[key]), picture(item, kind)


def describe(store, entries=None, comments=None, media=None):
    return {
        'post': dict(picture_items(store, 'post', store.entries() if entries is None else entries, media)),
        'comment': dict(picture_items(store, 'comment', store.iter_comments() if comments is None else comments, media)),
    }


def prepare_pictures(store, entries, media, picture, selected, include_comments, download, progress):
    """Count selections by URL so references share one download and its final status."""
    from collections import Counter
    from itertools import chain
    from .gaps import closed

    wanted = Counter()
    selections = Counter()
    urls = {}
    groups = [('post', entries)]
    if include_comments:
        groups.append(('comment', store.iter_comments()))
    for kind, records in groups:
        for item in records:
            pic = picture(item, kind)
            eid = int(item['itemid'] if kind == 'post' else item.get('jitemid', 0))
            in_scope = (selected is None or eid in selected) and (
                kind == 'post' or item.get('source_status') != 'hidden_from_reader')
            if pic['url']:
                urls[pic['url']] = None
                if in_scope:
                    wanted[pic['url']] += 1
            if in_scope:
                selections[pic['selection']] += 1
    completed = saved = unavailable = 0
    for url in chain(wanted, (url for url in urls if url not in wanted)):
        required = download and url in wanted
        if required and progress:
            progress(phase='userpics', message='Юзерпики', completed=completed, total=len(wanted))
            completed += 1
        path = media.get(url, required=required, category='userpics')
        if path:
            saved += wanted[url]
        elif closed(media.errors.get(url)):
            unavailable += wanted[url]
    total = sum(wanted.values())
    missing = total - saved - unavailable
    return {'total': total, 'saved': saved, 'missing': missing, 'unavailable': unavailable,
            'unknown': selections['unknown'], 'assumed': selections['assumed_default'], 'complete': not missing}
