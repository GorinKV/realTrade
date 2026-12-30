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


def test_sell_without_buy_opens_short():
    trades = [_trade(5, "SELL", 3, 100.0)]
    lots, closed = er.match_fifo(trades)
    assert closed == []
    assert len(lots["T@MISX"]) == 1
    lot = lots["T@MISX"][0]
    assert lot.side == "SELL" and lot.qty == 3 and lot.price == 100.0


def test_short_roundtrip_same_day():
    trades = [_trade(5, "SELL", 13, 235.60), _trade(5, "BUY", 13, 234.45)]
    lots, closed = er.match_fifo(trades)
    assert lots["T@MISX"] == []
    assert len(closed) == 1
    c = closed[0]
    assert c["direction"] == "SHORT"
    assert c["qty"] == 13
    assert round(c["pnl"], 2) == 14.95
    assert c["days"] == 0
    agg = er._aggregate_closed(closed, datetime(2026, 12, 5, 20, 0, tzinfo=MSK))
    assert round(agg["T@MISX"]["avg_entry"], 2) == 235.60
    assert round(agg["T@MISX"]["avg_exit"], 2) == 234.45


def test_short_cover_leaves_real_long_not_phantom():
    """Шорт 120 → покупка 150 закрывает его и оставляет лонг 30, а не 150."""
    trades = [_trade(1, "SELL", 120, 110.15), _trade(16, "BUY", 150, 120.90),
              _trade(22, "SELL", 10, 136.80)]
    lots, closed = er.match_fifo(trades)
    assert closed[0]["direction"] == "SHORT" and closed[0]["qty"] == 120
    assert round(closed[0]["pnl"], 2) == round((110.15 - 120.90) * 120, 2)
    assert closed[1]["direction"] == "LONG" and closed[1]["qty"] == 10
    assert round(closed[1]["pnl"], 2) == round((136.80 - 120.90) * 10, 2)
    left = [(l.side, l.qty) for l in lots["T@MISX"] if l.qty > 1e-9]
    assert left == [("BUY", 20.0)]


def test_repo_pairs_are_dropped():
    """Пара SELL/BUY одного объёма в одну секунду без id — плечо РЕПО."""
    rows = [
        {"trade_id": "1", "order_id": "o1", "symbol": "V@MISX", "side": "SIDE_SELL",
         "size": {"value": "51"}, "price": {"value": "110.15"},
         "timestamp": "2026-09-21T18:24:51Z"},
        {"trade_id": "", "order_id": "", "symbol": "V@MISX", "side": "SIDE_SELL",
         "size": {"value": "120"}, "price": {"value": "110.2818"},
         "timestamp": "2026-09-22T12:15:00Z"},
        {"trade_id": "", "order_id": "", "symbol": "V@MISX", "side": "SIDE_BUY",
         "size": {"value": "120"}, "price": {"value": "110.3"},
         "timestamp": "2026-09-22T12:15:00Z"},
        {"trade_id": "", "order_id": "", "symbol": "S@MISX", "side": "SIDE_BUY",
         "size": {"value": "1"}, "price": {"value": "277.6"},
         "timestamp": "2026-09-25T07:26:42Z"},
    ]
    kept = er.drop_repo(rows)
    assert [r["symbol"] for r in kept] == ["V@MISX", "S@MISX"]
    assert kept[0]["trade_id"] == "1"      # одиночная реальная сделка
    assert kept[1]["side"] == "SIDE_BUY"   # ручная покупка без id сохранена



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


def test_resolve_mode_by_time_and_explicit():
    """Режим отчёта: явный из --mode или авто по времени запуска (МСК)."""
    assert er.resolve_mode("auto", datetime(2026, 12, 10, 6, 50, tzinfo=MSK)) == "morning"
    assert er.resolve_mode("auto", datetime(2026, 12, 10, 18, 55, tzinfo=MSK)) == "interim"
    assert er.resolve_mode("auto", datetime(2026, 12, 10, 23, 55, tzinfo=MSK)) == "full"
    # явный режим сильнее времени: ручной прогон днём может быть полным
    assert er.resolve_mode("full", datetime(2026, 12, 10, 12, 0, tzinfo=MSK)) == "full"


def test_titles_per_mode():
    assert er.REPORT_MODES["morning"][0] == "Утренний отчёт"
    assert er.REPORT_MODES["interim"][0] == "Промежуточный отчёт"
    assert er.REPORT_MODES["full"][0] == "Полный отчёт за день"
    # полный отчёт в 23:55 всё равно про текущий день
    assert er.closed_day_for(datetime(2026, 12, 10, 23, 55, tzinfo=MSK), "full").isoformat() \
        == "2026-12-10"


def test_main_writes_mode_file(monkeypatch, tmp_path):
    """Каждый режим пишет свой файл — метрика видит, какой именно отчёт пропущен."""
    report = {
        "generated_at": "2026-12-10 23:55 MSK", "mode": "full",
        "title": "Полный отчёт за день", "title_icon": "🌙",
        "closed_label": "Закрытые за день", "equity": 1.0, "cash": 1.0,
        "positions": [], "closed": [], "realized": 0.0, "commission": 0.0,
        "unrealized": 0.0,
    }
    monkeypatch.setattr(er, "OUT", tmp_path)
    monkeypatch.setattr(er, "build_report", lambda *a, **k: report)
    assert er.main(["--no-telegram", "--mode", "full"]) == 0
    assert (tmp_path / "evening_latest.md").exists()
    assert "Полный отчёт за день" in (tmp_path / "evening_full.md").read_text(encoding="utf-8")


def test_fetch_commission_empty_transactions_means_unknown():
    """Пустой /transactions вскоре после сессии — комиссия ещё не проведена, не 0."""
    class Client:
        account_id = "1"
        def request(self, *a, **k):
            return {"transactions": []}
    assert er.fetch_commission(Client(), datetime(2026, 12, 29, tzinfo=MSK).date()) is None
