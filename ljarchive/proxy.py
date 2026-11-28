"""One explicit HTTP proxy for archive downloads and the managed browser."""
import os
import re
from urllib.parse import urlsplit


def archive_proxy():
    value = os.environ.get('LJARCHIVE_PROXY', '').strip()
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'http' or not parsed.hostname or not parsed.port
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment
                or not re.fullmatch(r'[a-zA-Z0-9.:\[\]-]+', parsed.netloc)):
            raise ValueError()
    except ValueError:
        from .client import ExportError
        raise ExportError('Укажите HTTP-прокси в LJARCHIVE_PROXY в формате http://127.0.0.1:1234.') from None
    return 'http://' + parsed.netloc


def configure_session(session):
    proxy = archive_proxy()
    if proxy:
        session.trust_env = False
        session.proxies.update(http=proxy, https=proxy)
