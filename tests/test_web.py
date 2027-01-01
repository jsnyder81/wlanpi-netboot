import base64
import json
import sys
import urllib.error
import urllib.request

import mcp_api
import pytest
import server
import web

PI = "1a2b3c4d"
LOGIN = {"Authorization": "Basic " + base64.b64encode(b"x:secret").decode()}
PAGE = {**LOGIN, "X-Netboot": "1"}
TOKEN = {"Authorization": "Bearer token"}


@pytest.fixture
def url(serve, monkeypatch):
    monkeypatch.setattr(web, "PASSWORD", b"secret", raising=False)
    monkeypatch.setattr(web, "MCP_TOKEN", b"token", raising=False)
    monkeypatch.setitem(sys.modules, "__main__", web)
    monkeypatch.setattr(web.time, "sleep", lambda s: None)
    return serve(web.Handler)


def send(url, headers, body=None):
    data = None if body is None else json.dumps(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def tool(url, name, **arguments):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    return json.loads(send(f"{url}/mcp", TOKEN, body)[1])["result"]["structuredContent"]


def test_login_is_needed(url):
    assert send(url + "/", {})[0] == 401
    assert send(url + "/", TOKEN)[0] == 401
    assert send(url + "/", LOGIN)[0] == 200
    assert send(url + "/mcp", LOGIN, {})[0] == 401


def test_changes_need_the_page_header(url, image):
    body = {"serial": PI, "image": "test"}
    assert send(url + "/api/arm", LOGIN, body)[0] == 403
    assert send(url + "/api/arm", PAGE, body)[0] == 200
    assert server.read_json(server.JOBS / f"{PI}.json")["armed"]


def test_options_cannot_be_passed_as_names(url, image):
    assert send(url + "/api/arm", PAGE, {"serial": PI, "image": "--help"})[0] == 400
    assert send(url + "/api/add", PAGE, {"tag": "--lite"})[0] == 400


def test_mcp_is_read_only_by_default(url, image):
    server.saw(PI, "192.0.2.50")
    assert tool(url, "netboot_status")["pis"][0]["serial"] == PI
    assert "MCP_ALLOW_WRITE" in tool(url, "arm_pi", serial=PI)["error"]
    assert not (server.JOBS / f"{PI}.json").exists()


def test_mcp_arms_only_known_pis(url, image, monkeypatch):
    monkeypatch.setattr(mcp_api, "ALLOW_WRITE", True)
    assert not tool(url, "arm_pi", serial="aaaaaaaa")["ok"]
    server.saw(PI, "192.0.2.50")
    assert tool(url, "arm_pi", serial=PI)["pi"]["armed"]
    assert "remote start" in tool(url, "start_install", serial=PI)["error"]


def test_mcp_never_returns_secrets(url):
    server.set_password("a good password")
    (server.CUSTOM / "customize.sh").write_text("echo hunter2\n")
    text = json.dumps(tool(url, "netboot_status"))
    assert "$6$" not in text and "hunter2" not in text


def test_a_name_you_set_wins_over_the_hostname(url, image):
    server.saw(PI, "192.0.2.50", host="wlanpi-abc")
    assert web.state()["pis"][0]["name"] == "wlanpi-abc"
    send(url + "/api/name", PAGE, {"serial": PI, "name": "bench-1"})
    assert web.state()["pis"][0]["name"] == "bench-1"


def test_upgrade_from_the_page_needs_permission_on_the_pi(url):
    server.saw(PI, "192.0.2.50")
    assert web.state()["pis"][0]["upgrade"]["ready"] is False
    status, body = send(url + "/api/upgrade", PAGE, {"serial": PI})
    assert status == 400 and b"allow-upgrade" in body
    assert send(url + "/api/remote-upgrade", PAGE, {"on": True})[0] == 200
    assert web.state()["custom"]["upgrade"]
    assert "MCP_ALLOW_WRITE" in tool(url, "upgrade_pi", serial=PI)["error"]
