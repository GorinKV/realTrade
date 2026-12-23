"""Тесты журнала сделок: атрибуция комиссии по order_id и фьючерсам."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import trade_journal

MSK = ZoneInfo("Europe/Moscow")


def _deal(symbol, qty, buy, sell, buy_oid, sell_oid, ts, pnl):
    return {
        "symbol": symbol,
        "qty": qty,
        "buy": buy,
        "sell": sell,
        "buy_order_id": buy_oid,
        "sell_order_id": sell_oid,
        "buy_ts": ts,
        "sell_ts": ts,
        "days": 0,
        "pnl": pnl,
    }


def test_build_deals_attributes_commission_by_order_including_futures():
    ts = datetime(2026, 12, 1, 10, 0, tzinfo=MSK)
    day = ts.date().isoformat()
    trades = [
        {"order_id": "b1", "ts": ts, "symbol": "SBER@MISX", "qty": 100.0, "price": 100.0},
        {"order_id": "s1", "ts": ts, "symbol": "SBER@MISX", "qty": 100.0, "price": 101.0},
        {"order_id": "fb", "ts": ts, "symbol": "SiZ6@RTSX", "qty": 1.0, "price": 80000.0},
        {"order_id": "fs", "ts": ts, "symbol": "SiZ6@RTSX", "qty": 1.0, "price": 80100.0},
    ]
    closed = [
        _deal("SBER@MISX", 100.0, 100.0, 101.0, "b1", "s1", ts, 100.0),
        _deal("SiZ6@RTSX", 1.0, 80000.0, 80100.0, "fb", "fs", ts, 100.0),
    ]
    deals = trade_journal.build_deals(closed, {day: 360.44}, {}, trades=trades)
    stock, fut = deals
    total_values = 100 * 100 + 100 * 101 + 80000 + 80100
    assert fut["commission"] > 0                         # фьючерсная комиссия учтена
    assert stock["commission"] == pytest.approx(360.44 * (100 * 100 + 100 * 101) / total_values)
    assert fut["commission"] == pytest.approx(360.44 * (80000 + 80100) / total_values)
    assert stock["commission"] + fut["commission"] == pytest.approx(360.44)
    assert stock["net"] == pytest.approx(100.0 - stock["commission"])
    assert fut["net"] == pytest.approx(100.0 - fut["commission"])


def test_build_deals_partial_close_keeps_open_part_commission():
    ts = datetime(2026, 12, 2, 11, 0, tzinfo=MSK)
    day = ts.date().isoformat()
    trades = [
        {"order_id": "b1", "ts": ts, "symbol": "SBER@MISX", "qty": 100.0, "price": 100.0},
        {"order_id": "s1", "ts": ts, "symbol": "SBER@MISX", "qty": 40.0, "price": 105.0},
    ]
    closed = [_deal("SBER@MISX", 40.0, 100.0, 105.0, "b1", "s1", ts, 200.0)]
    deals = trade_journal.build_deals(closed, {day: 100.0}, {}, trades=trades)
    buy_value, sell_value = 100 * 100.0, 40 * 105.0
    day_value = buy_value + sell_value
    buy_comm = 100.0 * buy_value / day_value
    sell_comm = 100.0 * sell_value / day_value
    expected = buy_comm * (40.0 / 100.0) + sell_comm
    assert deals[0]["commission"] == pytest.approx(expected)
    assert deals[0]["commission"] < 100.0
