"""Tests for the AI hook wrapper: timeout, error, success, delta-based rules."""

from __future__ import annotations

import time

from backend.ai_hook import explain, rule_based_fallback, run_explain


def test_shipped_stub_raises():
    # Until the real model lands, the stub must force the fallback path.
    try:
        explain(None, {})
        raised = False
    except NotImplementedError:
        raised = True
    assert raised


def test_valid_result_is_tagged_api():
    def good(_path, _reading):
        return {"cause": "steam from kettle", "label": "steam", "confidence": 0.9}

    result = run_explain("x.jpg", {}, {}, explain_fn=good, timeout_s=1.0)
    assert result["source"] == "api" and result["label"] == "steam"


def test_timeout_falls_back():
    def slow(_path, _reading):
        time.sleep(0.5)
        return {"cause": "late", "label": "late", "confidence": 1.0}

    result = run_explain("x.jpg", {"hum_pct": 80}, {"hum_pct": 50}, explain_fn=slow, timeout_s=0.1)
    assert result["source"] == "fallback" and result["label"] == "steam"


def test_error_falls_back():
    def boom(_path, _reading):
        raise RuntimeError("model crashed")

    result = run_explain(None, {"temp_c": 33}, {"temp_c": 30}, explain_fn=boom, timeout_s=1.0)
    assert result["source"] == "fallback" and result["label"] == "smoke"


def test_malformed_result_falls_back():
    def bad(_path, _reading):
        return {"cause": "no label or confidence"}

    result = run_explain("x.jpg", {}, {}, explain_fn=bad, timeout_s=1.0)
    assert result["source"] == "fallback"


# -- fallback rules (vs the previous-60s baseline), each branch --------------


def test_humidity_rise_means_steam():
    r = rule_based_fallback({"hum_pct": 61, "temp_c": 23}, {"hum_pct": 45, "temp_c": 23})
    assert r["label"] == "steam" and r["confidence"] == 0.3


def test_temperature_rise_means_smoke():
    r = rule_based_fallback({"hum_pct": 45, "temp_c": 26}, {"hum_pct": 45, "temp_c": 22})
    assert r["label"] == "smoke"


def test_no_significant_change_means_unknown():
    r = rule_based_fallback({"hum_pct": 46, "temp_c": 22}, {"hum_pct": 45, "temp_c": 22})
    assert r["label"] == "unknown"


def test_humidity_takes_priority_over_heat():
    r = rule_based_fallback({"hum_pct": 60, "temp_c": 26}, {"hum_pct": 45, "temp_c": 22})
    assert r["label"] == "steam"


def test_missing_baseline_is_unknown():
    r = rule_based_fallback({"hum_pct": 90, "temp_c": 40}, {})
    assert r["label"] == "unknown"
