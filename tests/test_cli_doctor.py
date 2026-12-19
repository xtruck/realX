"""Tests for `realx doctor` CLI diagnostic command."""

from __future__ import annotations

import json

from realx.cli import main


def test_cli_doctor_json_outputs_environment_and_vcam_diagnostics(capsys):
    rc = main(["doctor", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    doc = json.loads(out)
    for key in ("version", "platform", "providers", "models", "vcam"):
        assert key in doc, f"missing key {key} in doctor output"
    assert isinstance(doc["providers"], list)
    assert isinstance(doc["models"], dict)
    assert isinstance(doc["vcam"], dict) and "platform" in doc["vcam"]
