"""Public diagnostic fields for requests/urllib3 transport failures."""
from http.client import RemoteDisconnected
import socket
import ssl

import requests
from urllib3 import exceptions as transport

# The first matching type is the most informative, including wrapped errors.
ERROR_TYPES = (
    (socket.gaierror, 'dns'),
    (ssl.SSLCertVerificationError, 'certificate'),
    (RemoteDisconnected, 'closed_without_response'),
    (ConnectionResetError, 'reset'),
    (ConnectionRefusedError, 'refused'),
    (ConnectionAbortedError, 'aborted'),
    (BrokenPipeError, 'broken_pipe'),
    (requests.ConnectTimeout, 'connect_timeout'),
    (transport.ReadTimeoutError, 'read_timeout'),
    (requests.ReadTimeout, 'read_timeout'),
    (TimeoutError, 'timeout'),
    (requests.Timeout, 'timeout'),
    (requests.exceptions.ProxyError, 'proxy'),
    (requests.exceptions.SSLError, 'tls'),
    (requests.exceptions.ChunkedEncodingError, 'transfer'),
    (requests.ConnectionError, 'connection'),
)
NETWORK_ERRORS = {key for _, key in ERROR_TYPES} | {'tls_timeout'}


def network_details(error):
    # requests and urllib3 can wrap a socket error in args or MaxRetryError.reason.
    pending = [error]
    seen = set()
    chain = []
    while pending:
        exc = pending.pop()
        if not isinstance(exc, BaseException) or id(exc) in seen:
            continue
        seen.add(id(exc))
        chain.append(exc)
        pending.extend((*exc.args, getattr(exc, 'reason', None),
                        exc.__cause__ or exc.__context__))

    details = {}
    for kind, name in ERROR_TYPES:
        if any(isinstance(exc, kind) for exc in chain):
            details['network_error'] = name
            break
    if any(isinstance(exc, TimeoutError) and 'handshake' in str(exc).lower() for exc in chain):
        details['network_error'] = 'tls_timeout'
    for exc in chain:
        if isinstance(exc, OSError):
            for key in ('winerror', 'errno'):
                code = getattr(exc, key, None)
                if type(code) is int:
                    details[key] = code
            if 'errno' in details or 'winerror' in details:
                break
    return details
