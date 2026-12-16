"""The access token: every route refuses a request that does not carry it."""

from __future__ import annotations

import http.client

import pytest

from realx.server import Engine, Server, resolve_token

pytestmark = pytest.mark.raw_http  # these tests send exactly the headers they mean to

TOKEN = "auth-test-token-abcdef0123456789"
ROUTES = [
    "/",
    "/facemesh",
    "/facemesh.bundle.js",
    "/cloud",
    "/cloud.bundle.js",
    "/favicon.ico",
    "/api/hardware",
    "/api/safety",
    "/api/facemesh/terms",
    "/mp/wasm/x.js",
    "/mp/models/x.task",
    "/nope",
]
POST_ROUTES = [
    "/api/facemesh/consent",
    "/api/facemesh/consent/check",
    "/api/facemesh/consent/check-batch",
    "/api/facemesh/consent/revoke",
    "/api/nothing",
]


@pytest.fixture(scope="module")
def srv():
    s = Server(Engine(source="browser"), port=0, token=TOKEN)
    s.start()
    yield s
    s.stop()


def req(srv, method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    h = {"Host": f"127.0.0.1:{srv.port}"}
    h.update(headers or {})
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    data = r.read(4096)
    out = (r.status, dict((k.lower(), v) for k, v in r.getheaders()), data)
    c.close()
    return out


@pytest.mark.parametrize("path", ROUTES)
def test_every_get_route_refuses_without_a_token(srv, path):
    status, headers, _ = req(srv, "GET", path)
    assert status == 401 and headers.get("www-authenticate") == "Bearer"


@pytest.mark.parametrize("bad", ["", "wrong", TOKEN[:-1], TOKEN + "x", TOKEN.upper(), "Bearer"])
def test_wrong_tokens_are_refused_in_every_carrier(srv, bad):
    assert req(srv, "GET", "/api/safety", {"Authorization": f"Bearer {bad}"})[0] == 401
    assert req(srv, "GET", "/api/safety", {"Cookie": f"realx_token={bad}"})[0] == 401
    assert req(srv, "GET", f"/api/safety?token={bad}")[0] == 401


def test_header_cookie_and_query_each_work_on_get(srv):
    assert req(srv, "GET", "/api/safety", {"Authorization": f"Bearer {TOKEN}"})[0] == 200
    assert req(srv, "GET", "/api/safety", {"Cookie": f"other=1; realx_token={TOKEN}"})[0] == 200
    assert req(srv, "GET", f"/api/safety?token={TOKEN}")[0] == 200


def test_first_visit_swaps_the_query_token_for_a_cookie(srv):
    status, headers, _ = req(srv, "GET", f"/?token={TOKEN}&stage=1")
    assert status == 303 and headers["location"] == "/?stage=1" and "token" not in headers["location"]
    cookie = headers["set-cookie"]
    assert cookie.startswith(f"realx_token={TOKEN};") and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert req(srv, "GET", "/", {"Cookie": f"realx_token={TOKEN}"})[0] == 200


def test_the_cloud_page_link_also_becomes_a_cookie(srv):
    status, headers, _ = req(srv, "GET", f"/cloud?token={TOKEN}")
    assert status == 303 and headers["location"] == "/cloud" and TOKEN in headers["set-cookie"]


def test_post_never_accepts_the_token_from_the_url(srv):
    body = b"{}"
    h = {"Content-Type": "application/json"}
    assert req(srv, "POST", f"/api/facemesh/consent/check?token={TOKEN}", h, body)[0] == 401
    # With a real carrier the request gets past the token check (the consent layer then judges the body).
    assert req(srv, "POST", "/api/facemesh/consent/check", {**h, "Authorization": f"Bearer {TOKEN}"}, body)[0] != 401
    assert req(srv, "POST", "/api/facemesh/consent/check", {**h, "Cookie": f"realx_token={TOKEN}"}, body)[0] != 401


@pytest.mark.parametrize("path", POST_ROUTES)
def test_every_post_route_refuses_without_a_token(srv, path):
    assert req(srv, "POST", path, {"Content-Type": "application/json"}, b"{}")[0] == 401


def test_host_and_origin_checks_still_run_before_the_token(srv):
    ok = {"Authorization": f"Bearer {TOKEN}"}
    assert req(srv, "GET", "/api/safety", {**ok, "Host": "evil.example"})[0] == 403
    assert req(srv, "GET", "/api/safety", {**ok, "Sec-Fetch-Site": "cross-site"})[0] == 403
    body = b"{}"
    foreign = {**ok, "Origin": "http://evil.example", "Content-Type": "application/json"}
    assert req(srv, "POST", "/api/facemesh/consent", foreign, body)[0] == 403


def test_no_websocket_endpoint_is_served(srv):
    """The rig socket was removed with the avatar; an upgrade request must not be accepted on any path."""
    for path in ("/ws/rig", "/ws/rig?publish=1", "/ws/stream"):
        status, _, _ = req(
            srv,
            "GET",
            path,
            {"Authorization": f"Bearer {TOKEN}", "Upgrade": "websocket", "Connection": "Upgrade"},
        )
        assert status == 404


def test_resolve_token_rules(monkeypatch):
    monkeypatch.delenv("REALX_TOKEN", raising=False)
    a, b = resolve_token(), resolve_token()
    assert a != b and len(a) >= 32
    monkeypatch.setenv("REALX_TOKEN", "stable-token-0123456789")
    assert resolve_token() == "stable-token-0123456789"
    assert resolve_token("explicit-token-0123456789") == "explicit-token-0123456789"
    for weak in ["short", "has space has space has space", "semi;colon;semi;colon;semi", "x" * 200]:
        with pytest.raises(ValueError):
            resolve_token(weak)


def test_each_server_gets_its_own_token_by_default(monkeypatch):
    monkeypatch.delenv("REALX_TOKEN", raising=False)
    one = Server(Engine(source="browser"), port=0)
    two = Server(Engine(source="browser"), port=0)
    try:
        assert one.token != two.token
    finally:
        one._httpd.server_close()
        two._httpd.server_close()


def test_a_token_less_post_with_a_body_gets_a_clean_reply(srv):
    """The early 401 must reach a client that is still sending (the reset seen once on Windows)."""
    for size in (10, 5000, 60000, 300000):
        c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        c.request(
            "POST",
            "/api/facemesh/consent",
            body=b"x" * size,
            headers={"Host": f"127.0.0.1:{srv.port}", "Content-Type": "application/json"},
        )
        assert c.getresponse().status == 401
        c.close()


def test_an_unauthorised_consent_request_is_refused_and_bad_bodies_are_never_accepted(srv):
    body = b'{"sha256":"' + b"0" * 64 + b'","attested":true,"hours":2}'
    h = {"Content-Type": "application/json"}
    assert req(srv, "POST", "/api/facemesh/consent", h, body)[0] == 401
    assert req(srv, "POST", "/api/facemesh/consent", {**h, "Authorization": "Bearer wrong"}, body)[0] == 401
    assert req(srv, "POST", "/api/facemesh/consent", {**h, "Cookie": "realx_token=wrong"}, body)[0] == 401
    ok = {**h, "Authorization": f"Bearer {TOKEN}"}
    for bad in (b"[]", b"not json", b'{"sha256":"x","attested":true}', b'{"sha256":"' + b"0" * 64 + b'","attested":false}'):
        assert req(srv, "POST", "/api/facemesh/consent", ok, bad)[0] in (400, 403), bad
