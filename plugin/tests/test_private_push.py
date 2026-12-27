import argparse
import asyncio
import hashlib
import hmac
import json
import stat
from unittest.mock import AsyncMock

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from herald_relay import is_local_door, local_screen, private_push, secure_entry, tunnel_cli
from herald_relay.relay_client import HeraldRelayClient


def test_private_pair_command_emits_only_camera_qr(tmp_path, monkeypatch, capsys):
    from herald_relay import onboard

    urls = []
    monkeypatch.setattr(tunnel_cli, "HERMES_HOME", tmp_path)
    monkeypatch.setattr(tunnel_cli, "_api_key", lambda: "test-placeholder")
    monkeypatch.setattr(tunnel_cli, "_read_yaml_config", lambda: {
        "relay_url": "https://relay.example", "device_token": "device123"})
    monkeypatch.setattr(tunnel_cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(onboard, "render_qr", lambda url: urls.append(url) or "fixture QR")
    assert tunnel_cli.cmd_pair(argparse.Namespace(private_push="phone", no_qr=False)) == 0
    assert len(urls) == 1 and urls[0].startswith("herald-private://connect?")
    secret = urls[0].split("&pp=", 1)[1]
    assert len(secure_entry.b64d(secret)) == 32
    stdout = capsys.readouterr().out
    assert "fixture QR" in stdout and secret not in stdout and "test-placeholder" not in stdout


def test_rotation_and_phone_isolation(tmp_path):
    first = secure_entry.b64d(private_push.rotate(tmp_path, "phone-one"))
    other = secure_entry.b64d(private_push.rotate(tmp_path, "phone-two"))
    first_id, other_id = [hashlib.sha256(key).hexdigest() for key in (first, other)]
    path = tmp_path / "herald" / "private-push" / first_id
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert private_push._key(tmp_path, first_id) == first
    assert secure_entry.b64d(private_push.rotate(tmp_path, "phone-one")) not in (first, other)
    assert not path.exists()
    assert private_push._key(tmp_path, other_id) == other
    private_push.forget(tmp_path, "phone-two")
    assert private_push._key(tmp_path, other_id) is None
    with pytest.raises(ValueError):
        private_push.rotate(tmp_path, "../outside")


def test_relay_dispatch_seals_and_revokes_only_with_proof(tmp_path, monkeypatch):
    secret = secure_entry.b64d(private_push.rotate(tmp_path, "phone"))
    kid = hashlib.sha256(secret).hexdigest()
    path = "/p/work/_herald/private-push"
    assert is_local_door(path)
    auth = AsyncMock(side_effect=lambda _, prefix, headers:
                     prefix == "/p/work" and headers.get("Authorization") == "Bearer test-placeholder")
    monkeypatch.setattr(local_screen, "_caller_owns", auth)
    monkeypatch.setattr(tunnel_cli, "HERMES_HOME", tmp_path)
    client = HeraldRelayClient(relay_url="https://relay.example", device_token="device123",
                         local_hermes_url="http://127.0.0.1:8642")
    headers = {"Authorization": "Bearer test-placeholder"}
    preview = {"title": "Need an answer", "message": "Which flight?", "choices": '["Morning","Evening"]'}
    body = {"kid": kid, "type": "herald_ask", "id": "question_123", "preview": preview}

    async def sequence():
        assert (await client.screen_request("POST", path, {}, body))[0] == 401
        status, result = await client.screen_request("POST", path, headers, body)
        assert status == 200 and set(result) == {"sealed"}
        wire = secure_entry.b64d(result["sealed"])
        aad = f"herald-private-push-v1\n{kid}\nherald_ask\nquestion_123".encode()
        assert json.loads(AESGCM(secret).decrypt(wire[:12], wire[12:], aad)) == preview
        with pytest.raises(InvalidTag):
            AESGCM(secret).decrypt(wire[:12], wire[12:], aad + b"4")
        with pytest.raises(InvalidTag):
            AESGCM(AESGCM.generate_key(bit_length=256)).decrypt(wire[:12], wire[12:], aad)
        assert (await client.screen_request("POST", path, headers, {**body, "preview": {"message": "é" * 900}}))[0] == 400
        assert (await client.screen_request("POST", path, headers, {"kid": kid, "revoke": "0" * 64}))[0] == 401
        proof = hmac.new(secret, f"herald-private-push-v1\nrevoke\n{kid}".encode(), hashlib.sha256).hexdigest()
        assert (await client.screen_request("POST", path, headers, {"kid": kid, "revoke": proof}))[0] == 200
        assert (await client.screen_request("POST", path, headers, body))[0] == 404

    asyncio.run(sequence())
