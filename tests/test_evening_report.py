"""Тесты вечернего отчёта: FIFO, дни в позиции, свод закрытых сделок."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import evening_report as er

MSK = ZoneInfo("Europe/Moscow")


def _trade(day, side, qty, price, symbol="T@MISX"):
    return {"ts": datetime(2026, 12, day, 12, 0, tzinfo=MSK), "symbol": symbol,
            "side": side, "qty": qty, "price": price}


def test_fifo_open_lots_keep_earliest_purchase():
    trades = [_trade(1, "BUY", 10, 100.0), _trade(3, "BUY", 10, 110.0)]
    lots, closed = er.match_fifo(trades)
    assert closed == []
    assert lots["T@MISX"][0].qty == 10 and lots["T@MISX"][0].price == 100.0
    assert lots["T@MISX"][1].qty == 10 and lots["T@MISX"][1].price == 110.0


def test_fifo_partial_sell_days_and_pnl():
    trades = [_trade(1, "BUY", 10, 100.0), _trade(5, "SELL", 4, 105.0)]
    lots, closed = er.match_fifo(trades)
    assert len(closed) == 1
    c = closed[0]
    assert c["qty"] == 4
    assert c["pnl"] == 20.0
    assert c["days"] == 4
    assert lots["T@MISX"][0].qty == 6  # остаток лота


def test_fifo_sell_spans_two_lots_weighted_days():
    trades = [_trade(1, "BUY", 10, 100.0), _trade(3, "BUY", 10, 110.0),
              _trade(6, "SELL", 15, 120.0)]
    _, closed = er.match_fifo(trades)
    assert len(closed) == 2
    assert closed[0]["qty"] == 10 and closed[0]["days"] == 5
    assert closed[1]["qty"] == 5 and closed[1]["days"] == 3
    agg = er._aggregate_closed(closed, datetime(2026, 12, 6, 20, 0, tzinfo=MSK))
    d = agg["T@MISX"]
    assert d["qty"] == 15
    assert d["has_pnl"] is True
    # 10*5 + 5*3 = 65 дней на 15 шт -> 4.33
    assert round(d["avg_days"], 2) == 4.33


def test_closed_only_for_given_day():
    trades = [_trade(1, "BUY", 10, 100.0), _trade(3, "SELL", 10, 110.0)]
    _, closed = er.match_fifo(trades)
    assert er._aggregate_closed(closed, datetime(2026, 12, 3, 20, 0, tzinfo=MSK))
    assert not er._aggregate_closed(closed, datetime(2026, 12, 4, 20, 0, tzinfo=MSK))


def test_sell_without_buy_is_unknown_days():
    trades = [_trade(5, "SELL", 3, 100.0)]
    _, closed = er.match_fifo(trades)
    assert closed[0]["days"] is None and closed[0]["pnl"] is None
    agg = er._aggregate_closed(closed, datetime(2026, 12, 5, 20, 0, tzinfo=MSK))
    assert agg["T@MISX"]["has_pnl"] is False
    assert agg["T@MISX"]["avg_days"] is None


def test_days_formatter():
    assert er._days(None) == "—"
    assert er._days(0) == "0"
    assert er._days(4.6) == "5"


def test_closed_day_switches_at_7am():
    """Утренний прогон (06:50) показывает закрытые предыдущего дня, вечерний — текущего."""
    morning = datetime(2026, 12, 10, 6, 50, tzinfo=MSK)
    evening = datetime(2026, 12, 10, 19, 0, tzinfo=MSK)
    assert er.closed_day_for(morning).isoformat() == "2026-12-09"
    assert er.closed_day_for(evening).isoformat() == "2026-12-10"
    midnight = datetime(2026, 12, 10, 7, 0, tzinfo=MSK)
    assert er.closed_day_for(midnight).isoformat() == "2026-12-10"


def test_labels_follow_time_of_day(monkeypatch):
    import evening_report as er2

    captured = {}

    def fake_now(tz=None):
        return datetime(2026, 12, 10, 6, 50, tzinfo=MSK)

    monkeypatch.setattr(er2, "datetime", type("D", (datetime,), {"now": staticmethod(fake_now)}))
    r = {"generated_at": "2026-12-10 06:50 MSK", "title": "Утренний отчёт",
         "title_icon": "☀️", "closed_label": "Закрытые за 09.12",
         "equity": 31000.0, "cash": 9300.0, "positions": [], "closed": [],
         "realized": 0.0, "commission": 0.0, "unrealized": 0.0}
    md = er2.render_markdown(r)
    assert "☀️ Утренний отчёт 2026-12-10 06:50 MSK" in md
    assert "### Закрытые за 09.12 (0)" in md
    captured["tg"] = er2.render_telegram(r)
    assert "☀️ <b>Утренний отчёт 2026-12-10</b>" in captured["tg"]
    assert "<b>Закрытые за 09.12 (0)</b>" in captured["tg"]
