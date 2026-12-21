"""Tests for backend.engine.engine_version() and per-job engine normalisation."""

import logging

import pytest

from backend.engine import ENGINE_ENV_VAR, engine_version, normalize_engine


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(ENGINE_ENV_VAR, raising=False)


def test_default_is_v1():
    assert engine_version() == "v1"


@pytest.mark.parametrize("raw", ["", "   "])
def test_empty_value_is_default(monkeypatch, raw):
    monkeypatch.setenv(ENGINE_ENV_VAR, raw)
    assert engine_version() == "v1"


@pytest.mark.parametrize(("raw", "expected"), [("v1", "v1"), ("v2", "v2"), ("V2", "v2"), ("V1", "v1"), (" v2 ", "v2")])
def test_valid_values_case_insensitive(monkeypatch, raw, expected):
    monkeypatch.setenv(ENGINE_ENV_VAR, raw)
    assert engine_version() == expected


@pytest.mark.parametrize("raw", ["v3", "2", "corridorkey", "v2.0"])
def test_invalid_value_warns_and_falls_back_to_v1(monkeypatch, caplog, raw):
    monkeypatch.setenv(ENGINE_ENV_VAR, raw)
    with caplog.at_level(logging.WARNING, logger="backend.engine"):
        assert engine_version() == "v1"
    assert any(ENGINE_ENV_VAR in r.getMessage() for r in caplog.records)


def test_normalize_engine():
    assert normalize_engine("V2") == "v2"
    assert normalize_engine("nope") is None
    assert normalize_engine(None) is None
    assert normalize_engine(2) is None
