"""Stand-in for the Herald app in the container scenarios.

Does what the phone does after scanning the code `herald-tunnel setup` prints,
through the relay, in the app's order:

    1. test the connection          GET  <agent>/v1/models
    2. ask what the computer can do GET  <agent>/_herald/capabilities
    3. probe agent creation         GET  <agent>/_herald/profiles
    4. create an agent              POST <agent>/_herald/profiles
    5. talk to the new agent        POST <agent>/p/<name>/v1/chat/completions
    6. talk to the default agent    POST <agent>/v1/chat/completions

Prints one JSON object. Keys never appear in it.

    python3 phone.py 'herald://connect?url=...&key=...' [--create NAME] [--no-chat]
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse


def call(method: str, url: str, key: str, body=None, timeout: float = 150):
    req = urllib.request.Request(url, method=method,
                                 data=None if body is None else json.dumps(body).encode())
    req.add_header("Authorization", f"Bearer {key}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, text = r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return 0, {"error": type(e).__name__}
    try:
        return status, json.loads(text)
    except ValueError:
        return status, {"raw": text[:300]}


def reply_of(data) -> str:
    try:
        return str(data["choices"][0]["message"]["content"])[:300]
    except (KeyError, IndexError, TypeError):
        return ""


def chat(base: str, key: str) -> dict:
    status, data = call("POST", base + "/v1/chat/completions", key, {
        "model": "hermes-agent", "messages": [{"role": "user", "content": "Say hello."}]})
    out = {"status": status, "reply": reply_of(data)}
    if not out["reply"]:
        out["error"] = json.dumps(data)[:300]
    return out


def main(argv: list[str]) -> dict:
    q = parse_qs(urlparse(argv[0]).query)
    base, key = q["url"][0].rstrip("/"), q["key"][0]
    create = argv[argv.index("--create") + 1] if "--create" in argv else ""
    talk = "--no-chat" not in argv
    out: dict = {"profile": q.get("profile", [""])[0], "host": q.get("host", [""])[0]}
    out["models"] = call("GET", base + "/v1/models", key, timeout=30)[0]
    out["models_wrong_key"] = call("GET", base + "/v1/models", "wrong-key", timeout=30)[0]
    status, data = call("GET", base + "/_herald/capabilities", key, timeout=90)
    out["capabilities"] = {"status": status, **(data if status == 200 else {})}
    status, data = call("GET", base + "/_herald/profiles", key, timeout=120)
    out["profiles_probe"] = {"status": status, "supported": data.get("supported"),
                             "profiles": data.get("profiles")}
    if create:
        status, data = call("POST", base + "/_herald/profiles", key, {
            "name": create, "display_name": create.capitalize(),
            "instructions": "You are a calm assistant."})
        new_key = data.get("key") if status == 200 else ""
        out["create"] = {"status": status, "profile": data.get("profile"),
                         "key_len": len(new_key or ""), "error": data.get("error"),
                         "message": data.get("message")}
        if new_key:
            agent = f"{base}/p/{create}"
            out["new_agent_models"] = call("GET", agent + "/v1/models", new_key, timeout=30)[0]
            out["named_key_cannot_create_siblings"] = call(
                "GET", base + "/_herald/profiles", new_key, timeout=30)[0]
            out["agent_settings"] = call(
                "GET", agent + "/_herald/agent-settings", new_key, timeout=90)[0]
            status, info = call("GET", agent + "/_herald/ai/status", new_key, timeout=30)
            out["ai_status"] = {"status": status, "state": info.get("state"),
                                "provider": info.get("provider")}
            status, info = call("POST", agent + "/_herald/ai/connect", new_key,
                                {"provider": "openai"}, timeout=30)
            out["ai_connect"] = {"status": status,
                                 "has_link": bool(info.get("url", "").startswith(base) and
                                                  "/_herald/ai/page#" in info.get("url", "")),
                                 "expires_in": info.get("expires_in")}
            status, data = call("GET", agent + "/_herald/capabilities", new_key, timeout=90)
            out["new_agent_capabilities"] = {"status": status, **(data if status == 200 else {})}
            if talk:
                out["new_agent_chat"] = chat(agent, new_key)
    if talk:
        out["default_chat"] = chat(base, key)
    text = json.dumps(out)
    assert key not in text
    return out


if __name__ == "__main__":
    print(json.dumps(main(sys.argv[1:])))
