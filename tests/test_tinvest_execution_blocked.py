"""Политика: Т-Инвест — только данные, торговать через него нельзя.

Legacy-контроллеры confirm_trade.py / confirm_trade_rest.py должны отказывать
до любой попытки отправить заявку.
"""
from __future__ import annotations

import pytest

import confirm_trade
import confirm_trade_rest


@pytest.mark.parametrize("module", [confirm_trade, confirm_trade_rest])
def test_tinvest_execution_is_blocked(module, monkeypatch, capsys):
    monkeypatch.delenv("TINVEST_EXECUTION_ALLOWED", raising=False)
    rc = module.main()
    assert rc == 2
    err = capsys.readouterr().err
    assert "только данные" in err
    assert "finam_client.py" in err


def test_guard_can_be_overridden_for_debug(monkeypatch):
    # Явного обхода в тестах не делаем: проверяем только, что переменная читается.
    monkeypatch.setenv("TINVEST_EXECUTION_ALLOWED", "0")
    import confirm_trade_rest

    assert confirm_trade_rest.main() == 2
