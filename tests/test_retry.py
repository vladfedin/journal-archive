import threading
from datetime import datetime, timezone
from email.utils import format_datetime

import pytest
from ljarchive.client import LiveJournalClient, RequestBudget, ExportError, Cancelled
from ljarchive.retry import retry_after, backoff, restored_deadline
from test_limited_export import Response


def test_retry_after_seconds_and_http_date_are_not_shortened():
    assert retry_after('7200') == 7200
    assert backoff(0, '7200', limited=True) == 7200
    assert retry_after(format_datetime(datetime.fromtimestamp(10000, timezone.utc)), now=1000) == 9000
    assert retry_after('bad') == 0
    assert backoff(1, limited=True) > backoff(0, limited=True)
    assert backoff(5) == backoff(5, limited=True) == 8


def test_upgrade_keeps_server_waits_and_discards_obsolete_local_pauses(monkeypatch):
    monkeypatch.setattr('time.time', lambda: 1000)
    saved = {'request_not_before': 5000, 'request_wait': {'reason': 'incomplete'}}
    assert restored_deadline(saved) == 0
    saved['request_wait'] = {'reason': 'http', 'server_delay': False}
    assert restored_deadline(saved) == 1008
    saved['request_wait']['server_delay'] = True
    assert restored_deadline(saved) == 5000
    saved['request_wait'] = {}
    assert restored_deadline(saved) == 5000


def test_429_retry_is_paced_counted_and_persisted(monkeypatch):
    client = LiveJournalClient('fixture','x',budget=RequestBudget(3))
    waits, deadlines, updates = [], [], []
    client.save_cooldown = deadlines.append
    client.progress = lambda **v: updates.append(v)
    monkeypatch.setattr(client, '_wait', waits.append)
    responses = iter([Response(status=429, headers={'Retry-After':'7200'}), Response(content=b'ok')])
    monkeypatch.setattr(client.session,'request',lambda *a, **k:next(responses))
    assert client._request('GET','/test') == b'ok'
    assert client.budget.used == 2
    assert max(waits) > 7190 and deadlines and updates[0]['phase']=='waiting'
    client.close()


def test_403_stops_without_automatic_retries(monkeypatch):
    client = LiveJournalClient('fixture','x',budget=RequestBudget(20))
    monkeypatch.setattr(client,'_wait',lambda _:None)
    monkeypatch.setattr(client.session,'request',lambda *a, **k:Response(status=403))
    with pytest.raises(ExportError): client._request('GET','/test')
    assert client.budget.used==1
    client.close()


def test_cancel_interrupts_long_cooldown():
    client=LiveJournalClient('fixture','x')
    client.cancel.set()
    with pytest.raises(Cancelled): client._wait(7200)
    client.close()


def test_xmlrpc_rate_limit_retries_with_new_challenge(monkeypatch):
    from legacy_fixture import LegacyFixtureClient as LiveJournalClient
    import xmlrpc.client
    client=LiveJournalClient('fixture','test',budget=RequestBudget(10))
    monkeypatch.setattr(client,'_wait',lambda _:None)
    seen=[]
    def request(method,url,**kwargs):
        params,name=xmlrpc.client.loads(kwargs['data'])
        seen.append((name,params))
        if name.endswith('getchallenge'):
            return Response({'challenge':f'challenge-{len(seen)}'})
        if len(seen)==2:
            return Response(content=xmlrpc.client.dumps(xmlrpc.client.Fault(402,'limit')).encode())
        return Response({'events':[]})
    monkeypatch.setattr(client.session,'request',request)
    assert client.call('getevents',selecttype='lastn',howmany=10)=={'events':[]}
    assert len(seen)==client.budget.used==4
    assert seen[1][1][0]['auth_challenge'] != seen[3][1][0]['auth_challenge']
    client.close()


def test_media_retry_after_uses_same_budget(tmp_path,monkeypatch):
    from ljarchive.media import Media
    from test_media_errors import ImageResponse
    budget=RequestBudget(2)
    media=Media(tmp_path,True,threading.Event(),budget=budget)
    waits=[]
    monkeypatch.setattr(media,'wait',lambda seconds:waits.append(seconds) or True)
    monkeypatch.setattr('ljarchive.media.public_url',lambda _:None)
    replies=iter([ImageResponse(status=429,headers={'Retry-After':'3600'}),
                  Response(content=b'fixture-image',headers={'Content-Type':'image/png'})])
    monkeypatch.setattr(media.session,'get',lambda *a,**k:next(replies))
    url = 'https://example.org/image.png'
    assert media.get(url) is None
    media.retry_failed()
    assert media.mapping[url].startswith('media/')
    assert budget.used==2 and max(waits)>3590
    media.close()


def test_host_deadlines_survive_resume_without_delaying_text(tmp_path, monkeypatch):
    import time
    from ljarchive.retry import restore_cooldowns
    from ljarchive.storage import Store
    store = Store(tmp_path)
    client = LiveJournalClient('fixture', 'test')
    other = LiveJournalClient('fixture', 'test')
    try:
        stamp = time.time() + 300
        with store.db:  # Existing archive with the previous single deadline format.
            store.set('request_not_before', stamp)
            store.set('request_wait', {'host':'images.example', 'reason':'http', 'server_delay':True})
        restore_cooldowns(client, store)
        client._defer(120, url='https://video.example', category='videos', reason='http', server_delay=True)
        restore_cooldowns(other, store)
        waits = []
        monkeypatch.setattr(other, '_wait', waits.append)
        monkeypatch.setattr(other.session, 'request', lambda *a, **kw: Response(content=b'ok'))
        assert other._request('GET', '/text') == b'ok' and max(waits) < 3
        assert other.budget.deadline_for('https://images.example/b') == stamp
        assert other.budget.deadline_for('https://video.example/c') > stamp - 181
    finally:
        store.close()
        client.close()
        other.close()


@pytest.mark.parametrize('limited', [False, True])
def test_first_login_keeps_server_wait_when_cancelled_and_resumed(tmp_path, monkeypatch, limited):
    from ljarchive.exporter import export
    from ljarchive.sync import sync

    sent = []
    def limited_response(*args, **kwargs):
        sent.append(True)
        return Response(status=429, headers={'Retry-After': '3600'})
    def cancel_wait(client, seconds):
        if seconds > 3500:
            raise Cancelled('Stopped')
    monkeypatch.setattr('requests.Session.request', limited_response)
    monkeypatch.setattr(LiveJournalClient, '_wait', cancel_wait)
    for _ in range(2):
        with pytest.raises(Cancelled):
            (export if limited else sync)('fixture', 'test', tmp_path)
        assert len(sent) == 1


def test_repeated_expired_challenges_stop_at_attempt_limit(monkeypatch):
    from legacy_fixture import LegacyFixtureClient as LiveJournalClient
    import xmlrpc.client
    from ljarchive.client import APIError
    client = LiveJournalClient('owner', 'fixture', budget=RequestBudget(20), max_attempts=2)
    monkeypatch.setattr(client, '_wait', lambda _: None)
    def expired(method, url, **kwargs):
        _, name = xmlrpc.client.loads(kwargs['data'])
        if name.endswith('getchallenge'):
            return Response({'challenge': 'fixture'})
        return Response(content=xmlrpc.client.dumps(xmlrpc.client.Fault(105, 'private remote text')).encode())
    monkeypatch.setattr(client.session, 'request', expired)
    try:
        with pytest.raises(APIError, match='одноразового кода') as error:
            client.call('getcomments', page=2)
        assert error.value.code == 105 and client.budget.used == 4
        assert 'private remote text' not in str(error.value)
    finally:
        client.close()


def test_login_network_log_ends_with_the_last_failure(tmp_path, monkeypatch):
    import json
    import requests
    from urllib3.exceptions import MaxRetryError, ProtocolError
    from ljarchive.server import Jobs
    from ljarchive.diagnostics import build_diagnostics

    jobs = Jobs(tmp_path)
    budget = RequestBudget(20, progress=jobs.progress)
    client = LiveJournalClient('fixture', 'password', budget=budget, progress=jobs.progress)
    monkeypatch.setattr(client, '_wait', lambda seconds: None)
    def reset(*args, **kwargs):
        cause = ConnectionResetError(104, 'private URL and token')
        cause.winerror = 10054
        raise requests.ConnectionError(MaxRetryError(None, '/private', ProtocolError('private', cause)))

    monkeypatch.setattr(client.session, 'request', reset)
    try:
        with pytest.raises(ExportError, match='Не удалось связаться'):
            client.login()
    finally:
        client.close()
    report = build_diagnostics(tmp_path, jobs.snapshot(), {})
    events = report['run']['events']
    assert [ev['attempt'] for ev in events if ev['kind'] == 'wait'] == [1, 2, 3]
    assert [ev['attempt'] for ev in events if ev['kind'] == 'request'] == [1, 2, 3, 4]
    assert events[-1]['kind'] == 'failure' and 'rpc_method' not in events[-1]
    assert events[-1]['method'] == 'GET' and events[-1]['network_error'] == 'reset'
    assert events[-1]['winerror'] == 10054 and events[-1]['errno'] == 104
    assert 'private' not in json.dumps(report)


def test_one_request_limit_has_no_future_network_wait(monkeypatch):
    import requests
    updates = []
    budget = RequestBudget(1, progress=lambda **v: updates.append(v))
    client = LiveJournalClient('fixture', 'password', budget=budget, progress=budget.progress)
    def fail(*args, **kwargs):
        raise requests.ReadTimeout()
    monkeypatch.setattr(client.session, 'request', fail)
    try:
        with pytest.raises(ExportError):
            client.login()
        assert budget.exhausted and not budget.cooldowns
        assert updates[-1]['activity']['network_error'] == 'read_timeout'
        assert all(v.get('phase') != 'waiting' for v in updates)
    finally:
        client.close()


def test_disconnect_before_response_is_distinct_from_socket_reset():
    from http.client import RemoteDisconnected
    import requests
    from urllib3.exceptions import ProtocolError
    from ljarchive.network_errors import network_details

    error = requests.ConnectionError(ProtocolError('private', RemoteDisconnected('private')))
    assert network_details(error) == {'network_error': 'closed_without_response'}
