"""The browser exception is path/method-specific and never an agent key."""
import asyncio

import pytest
from httpx import ASGITransport, AsyncClient


@pytest.mark.asyncio
async def test_browser_page_keyless_only_and_no_cookie_to_other_routes(monkeypatch):
    from main import app
    from routers import tunnel as tunnel_mod
    token = 'herald-zai2-device-test'
    seen = []
    async def fake(token, method, path, body=None, headers=None, **kw):
        seen.append((method, path, headers or {}, body))
        if path.endswith('/page'):
            return {'status': 200, 'body': {'__herald_page': '<!doctype html><p>Sign in</p>'}}
        if path.endswith('/redeem'):
            return {'status': 200, 'body': {'csrf': 'test', '__herald_cookie': 'herald_ai=test; HttpOnly; SameSite=Strict; Secure'}}
        return {'status': 200, 'body': {'ok': True}}
    monkeypatch.setattr(tunnel_mod, 'forward_http', fake)
    tunnel_mod._plugin_queues[token] = asyncio.Queue()
    try:
        base = f'/hermes/d/{token}/p/ada'
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as c:
            r = await c.get(base + '/_herald/ai/page')
            assert r.status_code == 200 and 'text/html' in r.headers['content-type']
            assert r.headers['content-security-policy'].startswith('default-src')
            r = await c.post(base + '/_herald/ai/page/redeem', json={'ticket': 'not-a-secret'},
                             headers={'Cookie': 'herald_ai=browser', 'X-Herald-AI-CSRF': 'proof'})
            assert r.status_code == 200 and 'HttpOnly' in r.headers['set-cookie']
            assert isinstance(seen[-1][3], str) and 'not-a-secret' in seen[-1][3]
            assert seen[-1][2]['Cookie'] == 'herald_ai=browser'
            assert seen[-1][2]['X-Herald-AI-CSRF'] == 'proof'
            code = await c.post(base + '/_herald/ai/page/code', json={'code': 'FAKE-NOT-A-SECRET'},
                                headers={'Cookie': 'herald_ai=browser', 'X-Herald-AI-CSRF': 'proof'})
            assert code.status_code == 200
            assert isinstance(seen[-1][3], str) and 'FAKE-NOT-A-SECRET' in seen[-1][3]
            r = await c.get(base + '/v1/models', headers={'Cookie': 'herald_ai=browser'})
            assert r.status_code == 401
            r = await c.post(base + '/_herald/ai/connect', json={'provider': 'openai'})
            assert r.status_code == 401
            r = await c.get(base + '/_herald/ai/status')
            assert r.status_code == 401
            r = await c.get(base + '/_herald/ai/page/../status')
            assert r.status_code == 401
    finally:
        tunnel_mod._plugin_queues.pop(token, None)


@pytest.mark.asyncio
async def test_edge_browser_preserves_cookie_and_html(monkeypatch):
    from main import app
    from services import edge_client
    monkeypatch.setattr(edge_client, 'is_online', lambda token: asyncio.sleep(0, result=True))
    seen = []
    async def request(token, method, path, body=None, headers=None, *, include_headers=False):
        seen.append((method, path, headers, include_headers))
        return (200, b'<!doctype html>', 'text/html; charset=utf-8',
                {'Set-Cookie': 'herald_ai=opaque; HttpOnly; Secure; SameSite=Strict'})
    monkeypatch.setattr(edge_client, 'request', request)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as c:
        r = await c.post('/hermes/d/herald-zai2-edge/p/ada/_herald/ai/page/redeem',
                         json={'ticket': 'not-real'}, headers={'X-Herald-AI-CSRF': 'test'})
    assert r.status_code == 200 and r.headers['set-cookie'].startswith('herald_ai=')
    assert seen[-1][3] is True and seen[-1][2]['X-Herald-AI-CSRF'] == 'test'
