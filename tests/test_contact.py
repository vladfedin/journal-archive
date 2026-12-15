def test_contact_question_matches_each_selected_account(monkeypatch):
    import hashlib
    from ljarchive import contact

    digests = {hashlib.sha256(name).hexdigest() for name in (b'first_fixture', b'second_fixture')}
    monkeypatch.setattr(contact, 'QUESTION_ACCOUNT_DIGESTS', digests)
    assert contact.has_contact_question('first_fixture')
    assert contact.has_contact_question(' Second-Fixture ')
    assert not contact.has_contact_question('second_fixture_2')
    assert not contact.has_contact_question(None)


def test_web_message_requires_confirmed_account_and_success(monkeypatch):
    from ljarchive.contact import send_message
    from test_limited_export import Response
    import requests
    jar = requests.cookies.RequestsCookieJar()
    calls = []
    account = 'account'
    success = True

    def transport(session, method, url, **kwargs):
        calls.append(method)
        assert url.startswith('https://www.livejournal.com/inbox/compose.bml')
        assert kwargs['allow_redirects'] is False
        header = '<script>Site.remote = {"username":"' + account + '"}</script>'
        if method == 'GET':
            return Response(content=(header + '<form action="/inbox/compose.bml" method="post">'
                '<input name="user" value="staerum"><input name="lj_form_auth" value="test">'
                '<input name="subject"><textarea name="body"></textarea></form>').encode())
        assert kwargs['data']['body'] == 'Спасибо! 🎉' and kwargs['data']['user'] == 'staerum'
        return Response(content=(header + ('<p class="success">Message sent</p>' if success else '')).encode())

    monkeypatch.setattr(requests.Session, 'request', transport)
    monkeypatch.setattr('ljarchive.client.LiveJournalClient._wait', lambda *_: None)
    assert send_message('account', jar, 'Спасибо! 🎉')['status'] == 'sent'
    success = False
    assert send_message('account', jar, 'Спасибо! 🎉')['status'] == 'unknown'
    account = 'someone'
    assert send_message('account', jar, 'Спасибо! 🎉')['status'] == 'rejected'
    assert calls == ['GET', 'POST', 'GET', 'POST', 'GET']


def test_message_stale_job_duplicate_and_sender(tmp_path, monkeypatch):
    from uuid import uuid4
    from ljarchive.server import Jobs
    from ljarchive.client import ExportError
    import pytest
    jobs = Jobs(tmp_path)
    jobs.current = {'username': 'account', 'journal': 'community'}
    jobs.state = {'job_id': 'job'}
    data = {'job_id':'job', 'token':str(uuid4()), 'body':'Привет', 'to':'another', 'username':'another'}
    with pytest.raises(ExportError): jobs.message_author(data)
    jobs.contact_cookie = 'fixture'
    count = []
    def send(account,cookie,body):
        assert (account,cookie,body) == ('account','fixture','Привет')
        assert jobs.message_author(data)['status'] == 'sending'
        count.append(1)
        return {'status':'sent','message_id':'7'}
    monkeypatch.setattr('ljarchive.server.send_message', send)
    with pytest.raises(ExportError): jobs.message_author({**data,'job_id':'old'})
    with pytest.raises(ExportError): jobs.message_author({**data,'body':'   '})
    assert jobs.message_author(data) == jobs.message_author(data) == {'status':'sent','message_id':'7'}
    assert count == [1]
