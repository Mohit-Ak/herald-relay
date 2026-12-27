import asyncio
import json

import pytest

from herald_relay import is_local_door, local_screen, phone_tools


@pytest.mark.asyncio
async def test_door_and_cli_roundtrip(tmp_path, monkeypatch, capsys):
    ticket = "a" * 24 + "-a1b2c3d4"
    path = f"{phone_tools.DOOR}/{ticket}"

    async def owns(_, prefix, headers):
        return not prefix and headers.get("Authorization") == "test-owner"

    monkeypatch.setattr(local_screen, "_caller_owns", owns)

    async def door(method, url, body=None, *, owner=True):
        return await phone_tools.handle(method, url, {"Authorization": "test-owner" if owner else "guest"},
                                        body, hermes_url="http://localhost", hermes_home=tmp_path,
                                        command="/bridge/bin/herald-tunnel")

    assert is_local_door(path)
    assert is_local_door(f"/p/work{path}")
    assert not is_local_door(f"{path}/../../elsewhere")
    assert (await door("GET", phone_tools.DOOR))[1]["protocol"] == 1
    assert (await door("GET", path))[0] == 404
    import argparse
    parser = argparse.ArgumentParser()
    phone_tools.add_parser(parser.add_subparsers(dest="command", required=True), tmp_path)
    args = parser.parse_args(["phone-tool", ticket, "set_timer", '{"title":"Tea","seconds":120}'])
    cli = asyncio.create_task(asyncio.to_thread(args.func, args))
    for _ in range(40):
        if (phone_tools._root(tmp_path) / ticket / "request").is_file():
            break
        await asyncio.sleep(0.02)
    assert (await door("GET", path, owner=False))[0] == 401
    assert (await door("POST", path, {"ok": True}))[0] == 409
    assert await door("GET", path) == (200, {"action": "set_timer", "arguments": {"title": "Tea", "seconds": 120}})
    assert (await door("GET", path))[0] == 409
    assert (await door("POST", path, {"ok": True}))[0] == 200
    assert (await door("POST", path, {"ok": False}))[0] != 200
    assert await asyncio.wait_for(cli, 2) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    assert not (phone_tools._root(tmp_path) / ticket).exists()
