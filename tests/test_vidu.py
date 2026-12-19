"""Tests for the Vidu video-generation API backend (src/realx/vidu.py) and /api/vidu/* server routes."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import pytest

from realx import vidu
from realx.server import Server

TOKEN = "vidu-backend-test-token-0123456789"
SAMPLE_BYTES = b"\x89PNG\r\n\x1a\n" + b"realx-vidu-test-image"
SAMPLE_SHA = hashlib.sha256(SAMPLE_BYTES).hexdigest()
SAMPLE_URI = "data:image/png;base64," + base64.b64encode(SAMPLE_BYTES).decode("ascii")


@pytest.fixture(scope="module")
def srv():
    s = Server(port=0, token=TOKEN)
    s.start()
    yield s
    s.stop()


def _req(srv, method: str, path: str, body: dict | None = None, *, token: bool = True):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    headers = {"Host": f"127.0.0.1:{srv.port}"}
    if token:
        headers["Cookie"] = f"realx_token={TOKEN}"
    raw = b""
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw))
    c.request(method, path, body=raw if body is not None else None, headers=headers)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, json.loads(data.decode("utf-8"))


def test_submit_and_poll_use_token_auth_scheme_and_official_v2_paths():
    calls: list[dict] = []

    def fake_http(method, url, headers, payload):
        calls.append({"method": method, "url": url, "auth": headers.get("Authorization"), "payload": payload})
        if method == "POST":
            return {"task_id": "vidu_task_98765", "state": "created"}
        return {
            "state": "success",
            "creations": [{"id": "c1", "url": "https://cdn.vidu.com/clip.mp4", "cover_url": "https://cdn.vidu.com/cover.jpg"}],
        }

    res = vidu.submit_generation(
        api_key="vda_test_key_123456",
        mode="reference2video",
        model="viduq3-turbo",
        image_data_uri=SAMPLE_URI,
        prompt="Slow natural head turn",
        duration=5,
        resolution="720p",
        http_fn=fake_http,
    )
    assert res["task_id"] == "vidu_task_98765"
    assert res["image_sha256"] == SAMPLE_SHA
    assert calls[0]["url"] == "https://api.vidu.com/ent/v2/reference2video"
    assert calls[0]["auth"] == "Token vda_test_key_123456"
    assert calls[0]["payload"]["images"] == [SAMPLE_URI]

    polled = vidu.poll_task(api_key="vda_test_key_123456", task_id="vidu_task_98765", http_fn=fake_http)
    assert polled["state"] == "success"
    assert polled["creations"][0]["url"] == "https://cdn.vidu.com/clip.mp4"
    assert calls[1]["url"] == "https://api.vidu.com/ent/v2/tasks/vidu_task_98765/creations"
    assert calls[1]["auth"] == "Token vda_test_key_123456"


def test_vidu_respects_offline_flag_and_rejects_bad_inputs(monkeypatch):
    with pytest.raises(ValueError, match="mode"):
        vidu.submit_generation(api_key="vda_test_key_123456", mode="invalid", image_data_uri=SAMPLE_URI)
    with pytest.raises(ValueError, match="data URI"):
        vidu.submit_generation(api_key="vda_test_key_123456", image_data_uri="https://not-allowed.example/a.png")

    monkeypatch.setenv("REALX_OFFLINE", "1")
    with pytest.raises(ValueError, match="REALX_OFFLINE"):
        vidu.submit_generation(api_key="vda_test_key_123456", image_data_uri=SAMPLE_URI)
    with pytest.raises(ValueError, match="REALX_OFFLINE"):
        vidu.poll_task(api_key="vda_test_key_123456", task_id="vidu_task_98765")


def test_vidu_server_routes_require_token_and_signed_consent_before_calling_vidu(srv, monkeypatch):
    st, _ = _req(srv, "GET", "/api/vidu/status", token=False)
    assert st == 401

    st, doc = _req(srv, "GET", "/api/vidu/status")
    assert st == 200 and doc["provider"] == "vidu" and doc["realtime"] is False

    # Missing consent record -> refused (400/403) before touching Vidu API
    st, _ = _req(srv, "POST", "/api/vidu/generate", {"api_key": "vda_test_key_123456", "image_data_uri": SAMPLE_URI})
    assert st in (400, 403)

    # Issue valid signed consent for a DIFFERENT sha -> 403 ConsentError
    st, wrong = _req(srv, "POST", "/api/facemesh/consent", {"sha256": "0" * 64, "attested": True, "hours": 1})
    assert st == 200
    st, _ = _req(
        srv,
        "POST",
        "/api/vidu/generate",
        {"api_key": "vda_test_key_123456", "image_data_uri": SAMPLE_URI, "consent_record": wrong["record"]},
    )
    assert st == 403

    # Issue valid signed consent for SAMPLE_SHA
    st, issued = _req(srv, "POST", "/api/facemesh/consent", {"sha256": SAMPLE_SHA, "attested": True, "hours": 1})
    assert st == 200
    record = issued["record"]

    # Mock Vidu HTTP layer so route succeeds end-to-end without hitting network
    monkeypatch.setattr(
        vidu,
        "_default_http",
        lambda method, url, headers, payload: {"task_id": "vidu_srv_42", "state": "created"}
        if method == "POST"
        else {"state": "processing", "creations": []},
    )
    st, gen = _req(
        srv,
        "POST",
        "/api/vidu/generate",
        {
            "api_key": "vda_test_key_123456",
            "mode": "img2video",
            "model": "viduq3-turbo",
            "image_data_uri": SAMPLE_URI,
            "consent_record": record,
        },
    )
    assert st == 200 and gen["task_id"] == "vidu_srv_42"

    st, poll = _req(srv, "POST", "/api/vidu/poll", {"api_key": "vda_test_key_123456", "task_id": "vidu_srv_42"})
    assert st == 200 and poll["state"] == "processing"


def test_poll_task_strips_non_https_cover_url():
    def fake_http(_method, _url, _headers, _payload):
        return {
            "state": "success",
            "creations": [
                {"id": "1", "url": "https://cdn.vidu.com/1.mp4", "cover_url": "javascript:alert(1)"},
                {"id": "2", "url": "https://cdn.vidu.com/2.mp4", "cover_url": "http://evil.example/c.jpg"},
                {"id": "3", "url": "https://cdn.vidu.com/3.mp4", "cover_url": "https://cdn.vidu.com/c.jpg"},
            ],
        }

    polled = vidu.poll_task(api_key="vda_test_key_123456", task_id="vidu_task_98765", http_fn=fake_http)
    assert polled["creations"][0]["cover_url"] == ""
    assert polled["creations"][1]["cover_url"] == ""
    assert polled["creations"][2]["cover_url"] == "https://cdn.vidu.com/c.jpg"
