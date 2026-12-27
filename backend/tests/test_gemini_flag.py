import pytest
from fastapi import HTTPException
from unittest.mock import AsyncMock

from routers import hermes_proxy


@pytest.mark.asyncio
async def test_gemini_flag_gates_each_transport_before_forwarding(monkeypatch):
    from routers import tunnel

    monkeypatch.delenv('HERALD_ENABLE_GEMINI_KEY', raising=False)
    monkeypatch.setattr(tunnel, 'is_plugin_connected', lambda token: True)
    forward = AsyncMock(return_value={'status': 200, 'body': {'supported': True}})
    monkeypatch.setattr(tunnel, 'forward_http', forward)
    path = '/p/work/_herald/secure-entry/gemini'
    headers = {'Authorization': 'Bearer test-profile-key'}
    for method, route in [('GET', path), ('POST', path), ('POST', f'{path}/{"a" * 32}')]:
        with pytest.raises(HTTPException) as exc:
            await hermes_proxy._proxy('test-device', method, route, headers=headers)
        assert exc.value.status_code == 404
    forward.assert_not_awaited()
    monkeypatch.setenv('HERALD_ENABLE_GEMINI_KEY', '1')
    out = await hermes_proxy._proxy('test-device', 'GET', path, headers=headers)
    assert out.status_code == 200 and out.headers['Cache-Control'] == 'no-store'
    forward.assert_awaited_once_with('test-device', 'GET', path, None, headers)
