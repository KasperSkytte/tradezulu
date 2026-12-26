"""The supervisor's reading of MetaTrader, without a MetaTrader.

Run from the repository root:  python3 -m pytest terminal/tests
"""

import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

LOADED = "OI\t0\t12:46:45.534\tExperts\texpert TradeZuluCopier (EURUSD,H1) loaded successfully\n"
CANCELED = ("GK\t2\t12:47:52.740\tExperts\tinitializing of TradeZuluCopier (EURUSD,H1) "
            "failed with code 0 (execution canceled)\n")


@pytest.fixture()
def load(monkeypatch):
    monkeypatch.setenv("TZ_ACCOUNT_ID", "5")
    monkeypatch.setenv("TZ_URL", "http://app/api")
    monkeypatch.setenv("TZ_TOKEN", "t")
    monkeypatch.delenv("TZ_CHART_SYMBOL", raising=False)
    monkeypatch.syspath_prepend(str(ROOT / "terminal"))
    return lambda: importlib.reload(importlib.import_module("supervisor"))


@pytest.mark.parametrize(("setting", "symbol"), [(None, "EURUSD"), ("", "EURUSD"), ("EURUSD.r", "EURUSD.r")])
def test_the_expert_starts_on_the_brokers_symbol(load, monkeypatch, tmp_path, setting, symbol):
    if setting is not None:
        monkeypatch.setenv("TZ_CHART_SYMBOL", setting)
    supervisor = load()
    monkeypatch.setattr(supervisor, "MT5", tmp_path)
    supervisor.write_startup(None)
    assert f"Symbol={symbol}" in (tmp_path / "tzstart.ini").read_text().splitlines()


def test_a_canceled_expert_is_noticed(load):
    supervisor = load()
    assert supervisor.expert_failure(LOADED) == ""
    assert supervisor.expert_failure(LOADED + CANCELED) == "EURUSD,H1: code 0 (execution canceled)"


def test_a_later_load_clears_the_failure(load):
    assert load().expert_failure(LOADED + CANCELED + LOADED) == ""
