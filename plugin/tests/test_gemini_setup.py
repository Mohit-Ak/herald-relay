import asyncio
import json
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from herald_relay import gemini_setup, secure_entry


KEY = 'test-placeholder-gemini-value'
ROOT = '/_herald/secure-entry'


@pytest.mark.asyncio
@pytest.mark.parametrize('profile', [None, 'work'])
async def test_gemini_flow_is_profile_scoped_and_exchanges_only_ciphertext(tmp_path, monkeypatch, profile):
    from herald_relay import local_screen
    home = tmp_path / 'profiles' / profile if profile else tmp_path
    home.mkdir(parents=True, exist_ok=True)
    prefix = f'/p/{profile}' if profile else ''

    async def owns(_url, requested, headers):
        return requested == prefix and headers.get('Authorization') == 'Bearer test-profile-key'

    received = []
    monkeypatch.setattr(local_screen, '_caller_owns', owns)
    monkeypatch.setattr(gemini_setup, 'probe', lambda key: (['gemini-helium'], 'gemini-helium', ''))
    monkeypatch.setattr(gemini_setup, '_configure', lambda h, p, key, model: received.append((h, key, model)) or True)

    async def call(method, path, body=None, *, auth=True, scoped=True):
        headers = {'Authorization': 'Bearer test-profile-key'} if auth else {}
        return await secure_entry.handle(method, (prefix if scoped else '') + path, headers, body,
                                         hermes_url='http://localhost', hermes_home=tmp_path)

    denied, _ = await call('POST', ROOT + '/gemini', auth=False)
    assert denied == 401
    assert not (home / 'herald').exists()
    status, _ = await call('POST', ROOT + '/gemini', {'key': KEY})
    assert status == 422
    status, started = await call('POST', ROOT + '/gemini')
    assert status == 200 and started['state'] == 'working'
    req = started['request']
    assert req['username'] == 'GOOGLE_API_KEY' and secure_entry.verify(req)
    assert (await call('GET', ROOT))[1]['requests'] == []
    envelope = secure_entry.seal(req, {'secret': KEY})
    assert KEY not in json.dumps(envelope)
    assert (await call('POST', ROOT + '/' + req['id'], envelope))[0] == 410
    if profile:
        assert (await call('POST', ROOT + '/gemini/' + req['id'], envelope, scoped=False))[0] == 401
    assert (await call('POST', ROOT + '/gemini/' + req['id'], envelope))[0] == 200
    for _ in range(75):
        _, payload = await call('GET', ROOT + '/gemini')
        if payload['state'] == 'connected':
            break
        await asyncio.sleep(.02)
    assert payload == {'id': req['id'], 'supported': True, 'state': 'connected',
                       'error': '', 'models': ['gemini-helium']}
    assert received == [(home, KEY, 'gemini-helium')]
    assert all(KEY.encode() not in path.read_bytes() for path in home.rglob('*') if path.is_file())
    assert (await call('POST', ROOT + '/gemini/' + req['id'], envelope))[0] == 410


@pytest.mark.parametrize('code,error', [(400, 'invalid_key'), (403, 'invalid_key'), (429, 'quota'), (503, 'unavailable')])
def test_google_errors_are_safe_and_distinct(monkeypatch, code, error):
    def request(*args, **kwargs):
        raise HTTPError('https://example.invalid', code, KEY, {}, None)
    monkeypatch.setattr(gemini_setup, '_google', request)
    assert gemini_setup.probe(KEY) == ([], '', error)


def test_listed_but_unauthorized_models_are_not_published(monkeypatch):
    def request(key, path, *, payload=None):
        assert key == KEY
        if path.startswith('?'):
            return {'models': [
                {'name': 'models/gemini-helium', 'supportedGenerationMethods': ['generateContent']},
                {'name': 'models/gemini-4-carbon', 'supportedGenerationMethods': ['generateContent']},
                {'name': 'models/gemini-4-live', 'supportedGenerationMethods': ['bidiGenerateContent']},
            ]}
        if 'carbon' in path:
            raise HTTPError('https://example.invalid', 429, 'free tier limit = 0', {}, None)
        assert path == '/gemini-helium:generateContent' and payload
        return {}
    monkeypatch.setattr(gemini_setup, '_google', request)
    assert gemini_setup.probe(KEY) == (['gemini-helium'], 'gemini-helium', '')
