"""ActivityStreams 2.0 archive profile; conversion is local and independent of HTML views.

The standard projection is accompanied by an embedded JSON Document containing the
entire source snapshot. Its string content survives JSON-LD 1.0 processing, including
unknown source keys, ordered arrays, nulls and keys such as @context or @id.
"""
from collections import defaultdict
import hashlib
import html
from html.parser import HTMLParser
import json
import mimetypes
import re
from urllib.parse import quote, urljoin, urlsplit

import bleach

from .legacy_text import subject_value, readable

AS_CONTEXT = "https://www.w3.org/ns/activitystreams"
NAMESPACE = "https://github.com/vladfedin/journal-archive/blob/main/docs/activitystreams.md#"
CONTEXT = [AS_CONTEXT, {"ja": NAMESPACE}]
PROFILE_VERSION = 1
TAGS = frozenset("p br div span a b strong i em u s del blockquote pre code ul ol li h1 h2 h3 h4 h5 h6 hr img table thead tbody tr td th caption dl dt dd sub sup details summary figure figcaption".split())
ATTRS = {"a": ["href", "title"], "img": ["src", "alt", "title", "width", "height"],
         "td": ["colspan", "rowspan"], "th": ["colspan", "rowspan"]}


def http_url(value):
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https") and parts.hostname and not parts.username and not parts.password:
            return value
    except ValueError:
        pass
    return None


def profile(name):
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,15}", name):
        return f"https://{name.replace('_', '-')}.livejournal.com/"


def person(name=None, number=None):
    result = {"type": "Person"}
    if number:
        result["id"] = f"urn:livejournal:user:{quote(str(number), safe='')}"
    elif profile(name):
        result["id"] = profile(name)
    else:
        return None
    if isinstance(name, str) and name:
        result["name"] = name
    if profile(name):
        result["url"] = profile(name)
    return result


def published(value):
    """Never invent UTC for LJ's local eventtime or for a date without an offset."""
    from .dates import source_datetime
    moment = source_datetime(value)
    return moment.isoformat() if moment is not None and moment.tzinfo is not None and moment.utcoffset() is not None else None



class Content(HTMLParser):
    def __init__(self, base):
        super().__init__(convert_charrefs=False)
        self.base, self.parts, self.images = base, [], []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "lj" and profile(values.get("user") or values.get("username")):
            name = values.get("user") or values["username"]
            self.parts.append(f'<a href="{profile(name)}">{html.escape(values.get("displayusername") or name)}</a>')
        elif tag == "lj-cut":
            # Standard consumers see the entire post. The exact cut is in the source.
            return
        else:
            for key in ("src", "href"):
                if key in values:
                    value = http_url(urljoin(self.base, values[key] or ""))
                    if value:
                        values[key] = value
                        if tag == "img" and key == "src" and value not in self.images:
                            self.images.append(value)
                    else:
                        del values[key]
            attributes = "".join(f' {k}="{html.escape(v or "", quote=True)}"' for k, v in values.items())
            self.parts.append(f"<{tag}{attributes}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag not in ("lj", "lj-cut"):
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        self.parts.append(data)

    def handle_entityref(self, name):
        self.parts.append(f"&{name};")

    def handle_charref(self, name):
        self.parts.append(f"&#{name};")


def image(url, media):
    result = {"type": "Image", "url": url}
    path = media.get(url)
    if path:
        result["ja:localPath"] = path
    mime = mimetypes.guess_type(path or urlsplit(url).path)[0]
    if mime and mime.startswith("image/"):
        result["url"] = {"type": "Link", "href": url, "mediaType": mime}
    return result


def activity_projection(data, emit=None, *, picture=None):
    """Project a complete archive.json snapshot without altering or discarding it."""
    journal = data["journal"]
    user = journal["username"]
    base = profile(user) or "https://www.livejournal.com/"
    namespace = "urn:livejournal:journal:" + quote(str(user), safe="") + ":"
    identity = lambda kind, number: namespace + kind + ":" + quote(str(number), safe="")
    media = data.get("media", {})
    owner = person(user, journal.get("id"))
    journal_source = data.get('source') or {}
    community = journal_source.get('type') == 'community' or journal_source.get('is_community') is True
    if owner and community:
        owner['type'] = 'Group'
    entries = {e["itemid"]: e for e in data.get("entries", [])}
    items, replies = [], defaultdict(list)
    count = 0

    def add(obj):
        nonlocal count
        count += 1
        if emit is None:
            items.append(obj)
        else:
            emit(obj)

    for comment in data.get("comments", []):
        eid, parent = comment.get("jitemid"), comment.get("parentid")
        if eid is not None and parent is not None:
            target = ("comment", str(parent)) if parent else ("post", str(eid))
            replies[target].append(comment["id"])

    def entry_url(entry):
        if http_url(entry.get("url")):
            return entry["url"]
        number = entry.get("ditemid")
        if not number and "anum" in entry:
            number = int(entry["itemid"]) * 256 + int(entry["anum"])
        return urljoin(base, f"{number}.html") if number else None

    def message(record, kind, metadata_only=False):
        is_post = kind == "post"
        number = record["itemid" if is_post else "id"]
        oid = identity(kind, number)
        state = record.get("state") if not is_post else None
        obj = {"id": oid, "type": "Article" if is_post else "Note", "ja:kind": kind}
        if metadata_only:
            obj["ja:metadataOnly"] = True
        if state in ("D", "X"):
            obj.update(type="Tombstone", formerType="Note")
            obj["ja:contentStatus"] = "retained-before-deletion" if "body" in record else "deleted"
            deletion = record.get("deletion", {})
            if deletion.get("observed_at"):
                obj["ja:deletionObservedAt"] = deletion["observed_at"]
            obj["ja:deletedAfterArchive"] = bool(deletion.get("after_archive"))
        if isinstance(state, str):
            obj["ja:state"] = state
        if is_post:
            from .entries import is_repost, repost_url
            if is_repost(record):
                obj["ja:repost"] = True
                if repost_url(record):
                    obj["ja:originalURL"] = repost_url(record)
            from .entries import author as post_author, author_id
            author = person(post_author(record), author_id(record)) or (None if community else owner)
            url = entry_url(record)
            if isinstance(record.get("security"), str):
                obj["ja:security"] = record["security"]
                if record["security"] == "public":
                    obj["to"] = [AS_CONTEXT + "#Public"]
                elif record["security"] == "private" and owner:
                    obj["to"] = [owner["id"]]
            if isinstance(record.get("allowmask"), int):
                obj["ja:allowmask"] = record["allowmask"]
        else:
            author = person(record.get("user"), record.get("posterid"))
            if author and isinstance(record.get("identity_display"), str) and record["identity_display"]:
                author["name"] = record["identity_display"]
                author.pop("url", None)
                if http_url(record.get("identity_url")):
                    author["url"] = record["identity_url"]
            eid, parent = record.get("jitemid"), record.get("parentid")
            url = None
            if eid is not None:
                obj["context"] = identity("post", eid)
                # Missing parent information is not the same as a root comment.
                if parent is not None:
                    obj["inReplyTo"] = identity("comment", parent) if parent else identity("post", eid)
                root_url = entry_url(entries[eid]) if eid in entries else None
                if root_url and record.get("dtalkid"):
                    url = root_url + "?thread=" + str(record["dtalkid"])
        if author:
            obj["attributedTo"] = author
        if url:
            obj["url"] = url
        subject = readable(subject_value(record))
        if isinstance(subject, str):
            obj["name"] = html.unescape(bleach.clean(subject, tags=[], strip=True))
        date = record.get("eventtime" if is_post else "date")
        when = published(date)
        if when:
            obj["published"] = when
        elif isinstance(date, str) and date:
            obj["ja:localPublished"] = date
        source_body = record.get("event" if is_post else "body")
        body = readable(source_body)
        props = record.get("props") if isinstance(record.get("props"), dict) else {}
        if isinstance(body, str):
            parser = Content(url or base)
            parser.feed(body)
            parser.close()
            obj["content"] = bleach.clean("".join(parser.parts), tags=TAGS, attributes=ATTRS,
                                           protocols=["http", "https"], strip=True)
            if props.get("opt_preformatted") not in (1, "1", True) and not re.search(r"<(?:p|div|blockquote|ul|ol|li|table|h[1-6]|pre|figure|figcaption)\b", body, re.I):
                obj["content"] = obj["content"].replace("\n", "<br>\n")
            obj["mediaType"] = "text/html"
            if parser.images:
                obj["attachment"] = [image(value, media) for value in parser.images]
            from .video import VideoRefs, embed_key
            video_refs = VideoRefs(url or base)
            video_refs.feed(body); video_refs.close()
            for module in video_refs.modules:
                resolved = data.get('video_embeds', {}).get(embed_key(url or base, module))
                if resolved: video_refs.urls.add(resolved)
            for video_url in sorted(video_refs.urls):
                saved = data.get('videos', {}).get(video_url, {})
                attachment = {'type': 'Video', 'url': video_url}
                if saved.get('title'): attachment['name'] = saved['title']
                if saved.get('path'): attachment['ja:localPath'] = saved['path']
                obj.setdefault('attachment', []).append(attachment)
        elif state not in ("D", "X"):
            obj["ja:contentStatus"] = "unavailable" if source_body is None else "unknown-encoding"
        tags = props.get("taglist")
        if isinstance(tags, str):
            obj["tag"] = [{"type": "Object", "name": name.strip()} for name in tags.split(",") if name.strip()]
        pictures = data.get("userpics", {}).get(kind, {})
        if picture is None or isinstance(pictures, dict):
            pic = pictures.get(str(number)) or {}
        else:
            pic = {} if metadata_only else picture(record, kind)
        if http_url(pic.get("url")):
            obj["icon"] = image(pic["url"], media)
            if pic.get("path"):
                obj["icon"]["ja:localPath"] = pic["path"]
        if isinstance(pic.get("selection"), str):
            obj["ja:userpicSelection"] = pic["selection"]
        if isinstance(pic.get("keyword"), str):
            obj["ja:userpicKeyword"] = pic["keyword"]
        reactions = record.get("reactions")
        if isinstance(reactions, dict):
            if isinstance(reactions.get("count"), int):
                obj["ja:reactionCount"] = reactions["count"]
            if isinstance(reactions.get("groups"), list):
                obj["ja:reactionCounts"] = [{"type": "Object", "ja:reactionType": rid, "ja:count": count}
                                             for rid, count in enumerate(reactions["groups"])]
            authors = reactions.get("authors") or {}
            obj["ja:reactionAuthorsStatus"] = authors.get("status", "not_loaded")
            reaction_ids = []
            for who in authors.get("users", []):
                rid = who.get("type")
                actor = person(who.get("username"), who.get("id"))
                if actor is None:
                    continue
                reaction = {"id": oid + ":reaction:" + quote(str(rid), safe="") + ":" + quote(actor["id"], safe=""),
                            "type": "Like" if rid == 0 else "Dislike" if rid == 4 else ["Activity", "ja:Reaction"],
                            "actor": actor, "object": oid}
                if isinstance(rid, int):
                    reaction["ja:reactionType"] = rid
                when_captured = published(authors.get("captured_at") or reactions.get("captured_at"))
                if when_captured:
                    reaction["ja:capturedAt"] = when_captured
                add(reaction)
                reaction_ids.append(reaction["id"])
            if reaction_ids:
                obj["ja:reactions"] = {"type": "Collection", "items": [{"id": key, "type": "Activity"} for key in reaction_ids],
                                       "totalItems": len(reaction_ids)}
        child_ids = replies.pop((kind, str(number)), ())
        if child_ids:
            children = [identity("comment", cid) for cid in child_ids]
            obj["replies"] = {"type":"Collection", "totalItems":len(children), "items":children}
        add(obj)

    for record in data.get("entries", []):
        message(record, "post")
    known_comments = set()
    for record in data.get("comments", []):
        message(record, "comment")
        known_comments.add(str(record["id"]))
    users = {u["id"]: u.get("username") for u in data.get("users", [])}
    for meta in data.get("comment_metadata", []):
        if str(meta["id"]) not in known_comments:
            message({**meta, "user": users.get(meta.get("posterid"))}, "comment", metadata_only=True)
    account = data.get("account", {})
    sections = account.get("sections", {})
    profile_data = (sections.get("profile", {}).get("data") or {})
    if owner and profile_data:
        actor = dict(owner)
        if isinstance(profile_data.get("fullname"), str):
            actor["name"] = profile_data["fullname"]
        add(actor)
    graph = sections.get("friends", {}).get("data") or {}
    for key in ("friends", "friendofs"):
        edges = graph.get(key, [])
        for friend in edges if isinstance(edges, list) else []:
            if not isinstance(friend, dict):
                continue
            other = person(friend.get("username"), friend.get("userid"))
            if not other or not owner:
                continue
            if friend.get("type") == "community":
                other["type"] = "Group"
            add({"id": identity("follow-" + key, friend.get("username")), "type": "Follow",
                          "actor": owner if key == "friends" else other,
                          "object": other if key == "friends" else owner})
    inbox = account.get("messages", [])
    message_ids = {}
    for record in inbox:
        mid = record.get("msgid")
        if type(mid) is int:
            message_ids[mid] = None if mid in message_ids else identity("message", record["qid"])
    for record in inbox:
        outgoing = record.get("type") == 19
        obj = {"id": identity("message", record["qid"]), "type": "Note", "ja:kind": "message", "ja:security": "private"}
        sender = owner if outgoing else person(record.get("from"))
        receiver = person(record.get("to")) if outgoing else owner
        if sender:
            obj["attributedTo"] = sender
        if receiver:
            obj["to"] = [receiver]
        subject = subject_value(record)
        if isinstance(subject, str):
            obj["name"] = html.unescape(bleach.clean(subject, tags=[], strip=True))
        if isinstance(record.get("state"), str):
            obj["ja:state"] = record["state"]
        if type(record.get("when")) is int:
            from datetime import datetime, timezone
            try:
                obj["published"] = datetime.fromtimestamp(record["when"], timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        if type(record.get("parent")) is int and message_ids.get(record["parent"]):
            obj["inReplyTo"] = message_ids[record["parent"]]
        if isinstance(record.get("body"), str):
            parser = Content(base)
            parser.feed(record["body"])
            parser.close()
            obj["content"] = bleach.clean("".join(parser.parts), tags=TAGS, attributes=ATTRS, protocols=["http", "https"], strip=True)
            obj["mediaType"] = "text/html"
            if parser.images:
                obj["attachment"] = [image(value, media) for value in parser.images]
        add(obj)
    return {"@context": CONTEXT, "id": namespace + "archive", "type": "Collection", "name": user,
            **({'attributedTo': owner} if owner else {}),
            "totalItems": count, **({"items": items} if emit is None else {}), "ja:profileVersion": PROFILE_VERSION}


def to_activitystreams(data):
    result = activity_projection(data)
    source = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    result["ja:source"] = {"type": "Document", "name": "archive.json", "mediaType": "application/json", "content": source,
                          "ja:sha256": hashlib.sha256(source.encode("utf-8")).hexdigest()}
    return result


def source_snapshot(document):
    """Recover the exact source JSON values; reject an unsupported/damaged payload."""
    if document.get("ja:profileVersion") != PROFILE_VERSION:
        raise ValueError("Unsupported archive profile version")
    source = document.get("ja:source", {})
    content = source.get("content")
    if source.get("mediaType") != "application/json" or not isinstance(content, str):
        raise ValueError("Missing source JSON document")
    if hashlib.sha256(content.encode("utf-8")).hexdigest() != source.get("ja:sha256"):
        raise ValueError("Source JSON checksum mismatch")
    result = json.loads(content)
    if not isinstance(result, dict):
        raise ValueError("Invalid source snapshot")
    return result
