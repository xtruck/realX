"""Tests for Cloud GPU rental catalog, quoting, BYOK RunPod provisioning, and server routes."""

from __future__ import annotations

import http.client
import json
import pytest

from realx import cloud_rental
from realx.server import Server

TOKEN = "cloud-rental-test-token-0123456789"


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


def test_catalog_and_quote_routes_require_token_and_compute_accurate_quotes(srv):
    st, _ = _req(srv, "GET", "/api/cloud/catalog", token=False)
    assert st == 401

    st, cat = _req(srv, "GET", "/api/cloud/catalog")
    assert st == 200
    assert cat["default_engine"] == "personalive"
    tier_ids = {t["id"] for t in cat["tiers"]}
    assert {"rtx4090-24gb", "h100-80gb", "loopback-cpu"}.issubset(tier_ids)

    st, q = _req(srv, "POST", "/api/cloud/quote", {"tier_id": "rtx4090-24gb", "minutes": 15, "engine": "personalive"})
    assert st == 200
    assert q["estimated_usd"] == 0.11
    assert q["compatible"] is True
    assert q["warning"] == ""

    st, q_warn = _req(srv, "POST", "/api/cloud/quote", {"tier_id": "rtx4090-24gb", "minutes": 60, "engine": "editalive"})
    assert st == 200
    assert q_warn["compatible"] is False
    assert "VRAM" in q_warn["warning"]

    st, _ = _req(srv, "POST", "/api/cloud/quote", {"tier_id": "bad-tier", "minutes": 60})
    assert st == 400


def test_provision_and_terminate_runpod_pod_with_mocked_transport(monkeypatch):
    seen: list[dict] = []

    def fake_post(url: str, headers: dict, payload: dict) -> dict:
        seen.append({"url": url, "auth": headers.get("Authorization", ""), "payload": payload})
        if "podFindAndDeployOnDemand" in payload["query"]:
            return {
                "data": {
                    "podFindAndDeployOnDemand": {
                        "id": "pod_abc12345",
                        "desiredStatus": "RUNNING",
                        "machine": {"gpuDisplayName": "NVIDIA GeForce RTX 4090"},
                    }
                }
            }
        return {"data": {"podTerminate": None}}

    res = cloud_rental.provision_runpod_pod(
        api_key="rpa_test_key_1234567890",
        tier_id="rtx4090-24gb",
        engine_id="personalive",
        post_json=fake_post,
    )
    assert res["pod_id"] == "pod_abc12345"
    assert res["pod_url"] == "https://pod_abc12345-8765.proxy.runpod.net"
    assert len(res["cloud_token"]) >= 16
    assert "--engine personalive" in res["bootstrap_cmd"]
    assert seen[0]["auth"] == "Bearer rpa_test_key_1234567890"

    term = cloud_rental.terminate_runpod_pod(
        api_key="rpa_test_key_1234567890",
        pod_id="pod_abc12345",
        post_json=fake_post,
    )
    assert term == {"provider": "runpod", "pod_id": "pod_abc12345", "terminated": True}

    monkeypatch.setenv("REALX_OFFLINE", "1")
    with pytest.raises(ValueError, match="REALX_OFFLINE"):
        cloud_rental.provision_runpod_pod(
            api_key="rpa_test_key_1234567890",
            tier_id="rtx4090-24gb",
            post_json=fake_post,
        )


def test_provision_route_rejects_missing_key_or_offline(srv, monkeypatch):
    st, err = _req(srv, "POST", "/api/cloud/provision", {"api_key": "short", "tier_id": "rtx4090-24gb"})
    assert st == 400
    assert "API key" in err["error"]

    monkeypatch.setenv("REALX_OFFLINE", "1")
    st, err = _req(srv, "POST", "/api/cloud/provision", {"api_key": "rpa_valid_enough_12345", "tier_id": "rtx4090-24gb"})
    assert st == 400
    assert "REALX_OFFLINE" in err["error"]


def test_provision_refuses_a_gpu_too_small_or_a_non_commercial_engine_before_any_call(monkeypatch):
    calls: list[str] = []

    def fake_post(url: str, headers: dict, payload: dict) -> dict:
        calls.append(url)
        return {"data": {"podFindAndDeployOnDemand": {"id": "pod_abc12345", "desiredStatus": "RUNNING"}}}

    key = "rpa_test_key_1234567890"
    monkeypatch.delenv("REALX_ALLOW_ACADEMIC_ENGINES", raising=False)
    # 24 GB card, engine needing 48 GB: refused, nothing rented
    with pytest.raises(ValueError, match="VRAM"):
        cloud_rental.provision_runpod_pod(api_key=key, tier_id="rtx4090-24gb", engine_id="editalive", post_json=fake_post)
    # big enough card, but the licence is Academic Research Only: refused unless explicitly allowed
    with pytest.raises(ValueError, match="Academic Research Only"):
        cloud_rental.provision_runpod_pod(api_key=key, tier_id="h100-80gb", engine_id="editalive", post_json=fake_post)
    assert calls == []

    monkeypatch.setenv("REALX_ALLOW_ACADEMIC_ENGINES", "1")
    res = cloud_rental.provision_runpod_pod(api_key=key, tier_id="h100-80gb", engine_id="editalive", post_json=fake_post)
    assert res["pod_id"] == "pod_abc12345" and len(calls) == 1
