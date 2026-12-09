"""Подтверждение заявки: ask() читает Enter, а не вызывает себя рекурсивно."""
from __future__ import annotations

import pytest

import confirm_trade


def test_ask_reads_input(monkeypatch):
    calls: list[int] = []

    def fake_input(*_a, **_k):
        calls.append(1)
        return ""

    monkeypatch.setattr("builtins.input", fake_input)
    confirm_trade.ask()
    assert calls == [1]


def test_ask_exits_on_eof(monkeypatch):
    def boom(*_a, **_k):
        raise EOFError

    monkeypatch.setattr("builtins.input", boom)
    with pytest.raises(SystemExit):
        confirm_trade.ask()
