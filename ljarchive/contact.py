import hashlib
import re

from .client import ExportError, LiveJournalClient


QUESTION_ACCOUNT_DIGESTS = frozenset({
    '8433356a0e771648b8f9b583e76c9c34408490a078efab0ce80f68e763023b97',
    '758b24ef9838e4bc52561dd4f22becdfb7c70ebd344092626d4bc41f3c00ade7',
})


def has_contact_question(account):
    if not account:
        return False
    normalized = account.strip().lower().replace('-', '_')
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest() in QUESTION_ACCOUNT_DIGESTS


def send_message(account, cookie, body):
    """Submit only the verified recipient's LJ compose form, once."""
    from bs4 import BeautifulSoup
    from .web_journal import site_data, verify_account
    client = LiveJournalClient(account, '', max_attempts=1)
    rejected = {'status': 'rejected', 'message': 'Форма ЖЖ недоступна. Откройте личные сообщения в ЖЖ.'}
    unknown = {'status': 'unknown', 'message': 'ЖЖ не подтвердил отправку. Проверьте папку «Отправленные» в ЖЖ.'}
    path = '/inbox/compose.bml'
    sending = False
    try:
        if not hasattr(cookie, 'get_dict'):
            return rejected
        client.session.cookies.update(cookie)
        page = client._request('GET', path + '?user=staerum')
        soup = BeautifulSoup(page, 'html.parser')
        verify_account(site_data(soup), account)
        for form in soup.find_all('form'):
            if (form.get('method', '').lower() != 'post' or form.get('action') not in
                    (path, 'https://www.livejournal.com' + path, 'compose.bml')):
                continue
            fields = {e['name']: e.get('value', '') for e in form.select('input[name]')}
            recipient = next((k for k in ('to', 'user', 'recipients') if fields.get(k) == 'staerum'), None)
            text = form.select_one('textarea[name="body"], textarea[name="message"]')
            if not (recipient and text and fields.get('lj_form_auth') and 'subject' in fields):
                continue
            data = {recipient: 'staerum', 'subject': 'Архив ЖЖ', text['name']: body,
                    'lj_form_auth': fields['lj_form_auth']}
            sending = True
            response = client._request('POST', path, data=data, attempts=1)
            result = BeautifulSoup(response, 'html.parser')
            verify_account(site_data(result), account)
            note = result.select_one('.b-message-success, .b-msg-success, .success')
            if note and re.search(r'сообщение (?:успешно )?отправлено|message (?:was )?(?:successfully )?sent',
                                  note.get_text(' ', strip=True), re.I):
                return {'status': 'sent'}
            return unknown
        return rejected
    except ExportError:
        return unknown if sending else rejected
    finally:
        client.close()
