import http.client
import json
import threading

import pytest

from realx.server import Engine, Server

pytestmark = pytest.mark.raw_http

TOKEN = "server-test-token-abcdef0123456789"


@pytest.fixture(scope="module")
def server():
    srv = Server(Engine(source="browser"), port=0, token=TOKEN)
    srv.start()
    yield srv
    srv.stop()


def call(server, method, path, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    hdrs = {"Host": host or f"127.0.0.1:{server.port}", "Authorization": f"Bearer {TOKEN}"}
    if method == "POST" and path.startswith("/api/facemesh/consent"):
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, resp.getheaders(), data


def test_page_is_served_with_security_headers(server):
    status, headers, body = call(server, "GET", "/")
    h = {k.lower(): v for k, v in headers}
    assert status == 200 and b"<script" in body
    assert "content-security-policy" in h and h["x-content-type-options"] == "nosniff"


def test_rebinding_and_cross_origin_requests_are_rejected(server):
    assert call(server, "GET", "/api/safety", host="evil.example")[0] == 403
    status, _, _ = call(server, "POST", "/api/facemesh/consent", b"{}", headers={"Origin": "http://evil.example"})
    assert status == 403


def test_oversized_json_is_rejected(server):
    assert call(server, "POST", "/api/facemesh/consent", b"{" + b" " * 5000 + b"}")[0] == 400


def test_safety_endpoint_lists_blocked_models(server):
    status, _, body = call(server, "GET", "/api/safety")
    s = json.loads(body)
    assert status == 200 and "inswapper_128" in s["blocked"]
    assert s["models"] and all("license" in m and "commercial_ok" in m for m in s["models"].values())
    assert not set(s["blocked"]) & set(s["models"]), "a blocked model must never be in the manifest"


def test_unknown_route_is_404(server):
    assert call(server, "GET", "/etc/passwd")[0] == 404


def test_cross_site_pages_cannot_read_the_api_or_the_studio(server):
    for path in ("/api/safety", "/api/hardware", "/"):
        status, _, _ = call(server, "GET", path, headers={"Sec-Fetch-Site": "cross-site"})
        assert status == 403, path
    assert call(server, "GET", "/api/safety", headers={"Sec-Fetch-Site": "same-origin"})[0] == 200


def test_page_script_is_external_and_csp_forbids_inline_script(server):
    status, headers, body = call(server, "GET", "/")
    h = {k.lower(): v for k, v in headers}
    assert b'<script src="/facemesh.bundle.js"' in body
    assert b"onclick=" not in body, "inline event handlers are blocked by the CSP"
    csp = h["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'self'" in csp and "'unsafe-inline'" not in csp.split("style-src")[0]
    assert "'unsafe-eval'" not in csp
    status, _, js = call(server, "GET", "/facemesh.bundle.js")
    assert status == 200 and len(js) > 1000


def test_every_response_has_hardening_headers(server):
    for path in ("/api/safety", "/api/hardware", "/nope"):
        _, headers, _ = call(server, "GET", path)
        h = {k.lower(): v for k, v in headers}
        assert h.get("x-content-type-options") == "nosniff", path
        assert h.get("cross-origin-resource-policy") == "same-origin", path


def test_consent_requires_json_content_type_and_rejects_chunked(server):
    status, _, _ = call(server, "POST", "/api/facemesh/consent", b"{}", headers={"Content-Type": "text/plain"})
    assert status == 400
    status, _, _ = call(
        server, "POST", "/api/facemesh/consent", b"2\r\n{}\r\n0\r\n\r\n", headers={"Transfer-Encoding": "chunked"}
    )
    assert status == 400


def test_bad_content_length_is_rejected(server):
    status, _, _ = call(server, "POST", "/api/facemesh/consent", b"", headers={"Content-Length": "abc"})
    assert status == 400


def test_parallel_requests_are_all_answered(server):
    results: list[int] = []

    def get():
        results.append(call(server, "GET", "/api/safety")[0])

    threads = [threading.Thread(target=get) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == [200] * 8
