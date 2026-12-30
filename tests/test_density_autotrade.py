"""Тесты сетапа плотностей стакана (без сети)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import control_positions
import density_autotrade as d
from pretrade import load_config

MSK = ZoneInfo("Europe/Moscow")


@pytest.fixture(autouse=True)
def _isolated_journal(tmp_path, monkeypatch):
    monkeypatch.setattr(d, "JOURNAL", tmp_path / "trades.jsonl")
    monkeypatch.setattr(d, "STATE_FILE", tmp_path / "density_state.json")
    monkeypatch.setattr(d, "notify", lambda *a, **k: False, raising=False)
    monkeypatch.setattr(d, "META_PROVIDER", lambda *a, **k: {}, raising=False)


def _lvl(price, qty, is_density=False, ratio=None):
    row = {"price": price, "quantity": qty, "is_density": is_density}
    if ratio is not None:
        row["ratio"] = ratio
    return row


# --- кластер и цепочка 50% --------------------------------------------------
def test_cluster_chain_stops_on_less_than_half_and_on_gap():
    tick = 0.01
    bids = [
        _lvl(99.99, 100),
        _lvl(99.98, 6000, True, 3.0),
        _lvl(99.97, 3000, False, 1.5),   # ровно 50% — входит
        _lvl(99.96, 2999, False, 1.0),   # <50% — обрыв
        _lvl(99.95, 6000, True, 3.0),    # дальше не берём
    ]
    cl = d.detect_cluster(bids, tick, side="bids", avg_qty=2000.0)
    assert cl is not None
    assert cl["anchor_price"] == 99.98
    assert [x["price"] for x in cl["levels"]] == [99.97, 99.98]
    assert cl["near_k"] == 9998 and cl["far_k"] == 9997
    assert cl["level_count"] == 2
    assert cl["total_qty"] == 9000

    # Пропуск шага цены (нет 99.97) обрывает цепочку в другую сторону.
    bids_gap = [
        _lvl(99.98, 6000, True, 3.0),
        _lvl(99.97, 5000, True, 2.5),
        _lvl(99.95, 6000, True, 3.0),  # 99.96 отсутствует
    ]
    cl2 = d.detect_cluster(bids_gap, tick, side="bids", avg_qty=2000.0)
    assert cl2 is not None
    assert [x["price"] for x in cl2["levels"]] == [99.97, 99.98]
    assert cl2["far_k"] == 9997


def test_asks_cluster_near_and_far_orientation():
    tick = 0.01
    asks = [
        _lvl(100.05, 5000, True, 2.5),
        _lvl(100.06, 2500, False, 1.25),
        _lvl(100.07, 2600, False, 1.3),  # >50% — входит
        _lvl(100.08, 2499, False, 1.2),  # <50% — обрыв
    ]
    cl = d.detect_cluster(asks, tick, side="asks", avg_qty=2000.0)
    assert cl is not None
    # Для асков ближний к рынку край — минимальная цена, дальний — максимальная.
    assert cl["near_k"] == 10005 and cl["far_k"] == 10007
    assert [x["price"] for x in cl["levels"]] == [100.05, 100.06, 100.07]


# --- малая плотность перед кластером ---------------------------------------
def test_small_density_in_front_uses_only_nearest_level():
    tick = 0.01
    cluster = {"near_k": 9998, "far_k": 9997}
    # Ближайший уровень перед кластером — малая плотность.
    bids = [
        _lvl(99.98, 6000, True, 3.0),
        _lvl(99.99, 2000, True, 2.0),
    ]
    front = d.find_small_density_in_front(bids, tick, "bids", cluster, avg_qty=1000.0, min_ratio=3.0)
    assert len(front) == 1 and front[0]["price"] == 99.99

    # Ближайший уровень обычный, а дальше есть плотность — сдвига на 2 шага нет.
    bids2 = [
        _lvl(99.98, 6000, True, 3.0),
        _lvl(99.99, 100, False, 0.1),
        _lvl(100.00, 5000, True, 5.0),
    ]
    assert d.find_small_density_in_front(bids2, tick, "bids", cluster, avg_qty=1000.0, min_ratio=3.0) == []


# --- план: вход, стоп 4–5 шагов, тейк 22 -----------------------------------
def _cluster(side, near_k, far_k, anchor_k=None, anchor_price=None, anchor_qty=6000):
    anchor_k = anchor_k if anchor_k is not None else near_k
    return {
        "side": side, "near_k": near_k, "far_k": far_k, "anchor_k": anchor_k,
        "near_price": near_k / 100, "far_price": far_k / 100,
        "anchor_price": anchor_price if anchor_price is not None else anchor_k / 100,
        "anchor_qty": anchor_qty, "anchor_ratio": 3.0, "levels": [], "level_count": 2,
        "total_qty": 9000, "total_ratio": 4.5, "value_rub": 900000.0,
    }


def test_plan_long_standard_and_small_density_offset():
    cfg = d.DEFAULTS
    cl = _cluster("bids", 9998, 9997)
    p = d.build_plan("bids", cl, 0.01, [], cfg)
    assert p["entry"] == 99.99           # 1 шаг перед ближним краем (9998+1)
    assert p["stop"] == 99.96            # 1 шаг за дальним краем (9997-1) = 3 шага
    assert p["target"] == 100.21         # +22 шага от входа
    assert p["stop_ticks"] == 3.0
    assert p["take_ticks"] == 22

    # Узкий кластер в 1 уровень: владелец разрешил стоп 2–3 шага.
    cl1 = _cluster("bids", 10000, 10000)
    p1 = d.build_plan("bids", cl1, 0.01, [], cfg)
    assert p1["stop_ticks"] == 2.0
    assert p1["entry"] == 100.01 and p1["stop"] == 99.99

    # Малая плотность прямо перед кластером — вход на 2 шага.
    p2 = d.build_plan("bids", cl, 0.01, [{"price": 99.99}], cfg)
    assert p2["entry"] == 100.00         # 9998+2
    assert p2["stop"] == 99.96           # 9997-1 = 4 шага
    assert p2["target"] == 100.22


def test_plan_short_mirror():
    cfg = d.DEFAULTS
    cl = _cluster("asks", 10005, 10007)
    p = d.build_plan("asks", cl, 0.01, [], cfg)
    assert p["direction"] == -1 and p["order_side"] == "SELL"
    assert p["entry"] == 100.04          # 1 шаг перед ближним краем (10005-1)
    assert p["stop"] == 100.08           # за дальним краем 10007+1, минимум 4 шага
    assert p["target"] == 99.82          # -22 шага
    assert p["stop_ticks"] == 4.0
    p2 = d.build_plan("asks", cl, 0.01, [{"price": 100.04}], cfg)
    assert p2["entry"] == 100.03
    assert p2["stop"] == 100.08          # 5 шагов
    assert p2["target"] == 99.81


def test_plan_long_cluster_three_levels_gives_four_ticks():
    cfg = d.DEFAULTS
    cl = _cluster("bids", 10000, 9998)
    p = d.build_plan("bids", cl, 0.01, [], cfg)
    assert p["entry"] == 100.01
    assert p["stop"] == 99.97            # 9998-1
    assert p["stop_ticks"] == 4.0


# --- ATR, контекст, скоринг -------------------------------------------------
def test_atr_and_trend_and_score():
    rows = [{"high": 110, "low": 100, "close": 105, "begin": "t1"},
            {"high": 112, "low": 104, "close": 108, "begin": "t2"},
            {"high": 114, "low": 106, "close": 110, "begin": "t3"}]
    atr = d.atr_from_candles(rows, period=2)
    assert atr is not None and atr > 0
    st = d.trend_stats(rows, bars=2, sma_n=2)
    assert st and st["last"] == 110 and st["chg_pct"] > 0

    cand = {
        "value_rub": 5_000_000, "total_ratio": 15.0,
        "plan": {"direction": 1},
    }
    cfg = d.DEFAULTS
    good = d.score_candidate(
        cand, atr_ticks=25.0,
        h1={"vs_sma_pct": 3.0, "chg_pct": 3.0},
        d1={"vs_sma_pct": 6.0, "chg_pct": 6.0}, cfg=cfg,
    )
    bad = d.score_candidate(
        cand, atr_ticks=1.0,
        h1={"vs_sma_pct": -3.0, "chg_pct": -3.0},
        d1={"vs_sma_pct": -6.0, "chg_pct": -6.0}, cfg=cfg,
    )
    assert good["score"] > bad["score"] + 30
    assert 0 <= good["score"] <= 100
    assert d.atr_score(1.0, cfg) == 0.0


# --- входы и торговый день --------------------------------------------------
def test_entries_allowed_blocks_weekend_no_entry_date_and_disabled(monkeypatch):
    root = load_config()
    root["autotrade"]["no_entry_dates"] = ["2026-12-25", "2026-12-26", "2026-12-27"]
    cfg = d.load_density_config(root)
    sunday = datetime(2026, 12, 27, 12, 0, tzinfo=MSK)
    ok, reason = d.entries_allowed(root, cfg, sunday)
    assert not ok and ("запрещены" in reason or "выходной" in reason)

    monday = datetime(2026, 12, 28, 10, 0, tzinfo=MSK)
    monkeypatch.setattr(d, "is_trading_day", lambda now=None: True)
    ok, reason = d.entries_allowed(root, cfg, monday)
    assert ok, reason
    ok, _ = d.entries_allowed(root, {**cfg, "enabled": False}, monday)
    assert not ok
    root["autotrade"]["enabled"] = False
    ok, reason = d.entries_allowed(root, cfg, monday)
    assert not ok and "выключена" in reason


def test_is_trading_day_ignores_yesterday_candles(monkeypatch):
    # 28.12.2026 понедельник; ISS вернул только вчерашнюю свечу — торгов нет.
    now = datetime(2026, 12, 28, 10, 30, tzinfo=MSK)
    monkeypatch.setattr(d, "fetch_candles", lambda *a, **k: [
        {"begin": "2026-12-25T10:00:00"}, {"begin": "2026-12-25T10:10:00"},
    ])
    d._TRADING_DAY_CACHE.clear()
    assert d.is_trading_day(now) is False

    monkeypatch.setattr(d, "fetch_candles", lambda *a, **k: [
        {"begin": "2026-12-28T10:00:00"},
    ])
    d._TRADING_DAY_CACHE.clear()
    assert d.is_trading_day(now) is True
    d._TRADING_DAY_CACHE.clear()


# --- трейлинг +8 -> BE / TP +28 --------------------------------------------
class FakeSltpClient:
    account_id = "950034"

    def __init__(self, *, positions=None, orders=None, last=100.0, quote_last=None):
        self._positions = list(positions or [])
        self._orders = list(orders or [])
        self._last = last
        self._quote_last = quote_last if quote_last is not None else last
        self.placed = []
        self.cancelled = []
        self._seq = 100

    def positions(self):
        return list(self._positions)

    def active_orders(self):
        return list(self._orders)

    def quote(self, symbol):
        return {"last": self._quote_last}

    def orderbook(self, symbol):
        return [
            {"price": self._quote_last - 0.01, "buy_size": 100, "sell_size": 0},
            {"price": self._quote_last, "buy_size": 0, "sell_size": 100},
        ]

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        self._orders = [o for o in self._orders if o.get("order_id") != order_id]
        return {}

    def place_sltp(self, symbol, side, quantity, **kwargs):
        self._seq += 1
        oid = f"SLTP{self._seq}"
        rec = {
            "order_id": oid,
            "status": "ORDER_STATUS_WATCHING",
            "sltp_order": {
                "symbol": symbol, "side": f"SIDE_{side}", "quantity_sl": quantity,
                "sl_price": kwargs.get("sl_price"), "tp_price": kwargs.get("tp_price"),
            },
        }
        self._orders.append(rec)
        self.placed.append({"order_id": oid, "symbol": symbol, "side": side, "qty": quantity, **kwargs})
        return {"order_id": oid, "status": "ORDER_STATUS_WATCHING"}

    def place_order(self, symbol, side, quantity, **kwargs):
        self._seq += 1
        oid = f"EM{self._seq}"
        self.placed.append({"order_id": oid, "symbol": symbol, "side": side,
                            "qty": quantity, **kwargs})
        return {"order_id": oid, "status": "ORDER_STATUS_FILLED"}


def _state_pos_long():
    return {
        "pending": {}, "positions": {"SBER@MISX": {
            "symbol": "SBER@MISX", "ticker": "SBER", "direction": 1,
            "entry": 100.00, "stop": 99.96, "target": 100.22, "tick": 0.01,
            "quantity": 10, "be_done": False,
            "plan": {"setup": "density", "entry": 100.0, "stop": 99.96, "target": 100.22},
        }},
        "last_cancel": {}, "entries_today": {},
    }


def test_trailing_at_plus_8_ticks_moves_sl_be_and_tp_plus_28():
    state = _state_pos_long()
    pos = {"symbol": "SBER@MISX", "quantity": 10, "average_price": 100.0, "current_price": 100.09}
    old = {"order_id": "OLD", "status": "ORDER_STATUS_WATCHING",
           "sltp_order": {"symbol": "SBER@MISX", "side": "SIDE_SELL", "quantity_sl": 10,
                          "sl_price": 99.96, "tp_price": 100.22}}
    c = FakeSltpClient(positions=[pos], orders=[old], quote_last=100.09)
    events = d.manage_positions(c, state, d.DEFAULTS, datetime(2026, 12, 28, 11, 0, tzinfo=MSK),
                                positions=[pos], orders=[old], notify=False)
    assert any(e["event"] == "trailing_be" for e in events)
    rec = state["positions"]["SBER@MISX"]
    assert rec["be_done"] is True
    assert rec["stop"] == 100.00 and rec["target"] == 100.28
    assert c.cancelled == ["OLD"]
    assert c.placed and c.placed[0]["sl_price"] == 100.00 and c.placed[0]["tp_price"] == 100.28
    # Журнал совместим с control_positions.plan_levels_from_journal.
    plan = control_positions.plan_levels_from_journal("SBER@MISX", d.JOURNAL)
    assert plan and plan["setup"] == "density"
    assert plan["stop"] == 100.00 and plan["target"] == 100.28

    # Повторный прогон: дальше не трейлим.
    events2 = d.manage_positions(c, state, d.DEFAULTS, datetime(2026, 12, 28, 11, 1, tzinfo=MSK),
                                 positions=[pos], orders=c.active_orders(), notify=False)
    assert not any(e["event"] == "trailing_be" for e in events2)
    assert state["positions"]["SBER@MISX"]["target"] == 100.28


def test_trailing_not_triggered_below_8_ticks():
    state = _state_pos_long()
    pos = {"symbol": "SBER@MISX", "quantity": 10, "average_price": 100.0, "current_price": 100.07}
    old = {"order_id": "OLD", "status": "ORDER_STATUS_WATCHING",
           "sltp_order": {"symbol": "SBER@MISX", "side": "SIDE_SELL", "quantity_sl": 10,
                          "sl_price": 99.96, "tp_price": 100.22}}
    c = FakeSltpClient(positions=[pos], orders=[old], quote_last=100.07)
    events = d.manage_positions(c, state, d.DEFAULTS, datetime(2026, 12, 28, 11, 0, tzinfo=MSK),
                                positions=[pos], orders=[old], notify=False)
    assert not any(e["event"].startswith("trailing") for e in events)
    assert state["positions"]["SBER@MISX"]["be_done"] is False
    assert c.placed == []


# --- незащищённая позиция: стоп уже пробит -> закрываем по рынку ----------
def _short_state_breached():
    return {
        "pending": {}, "positions": {"DOMRF@MISX": {
            "symbol": "DOMRF@MISX", "ticker": "DOMRF", "direction": -1,
            "entry": 2126.4, "stop": 2126.6, "target": 2124.2, "tick": 0.1,
            "quantity": 2, "be_done": False,
            "plan": {"setup": "density", "entry": 2126.4, "stop": 2126.6, "target": 2124.2},
        }},
        "last_cancel": {}, "entries_today": {},
    }


def test_manage_positions_emergency_closes_when_stop_breached(monkeypatch):
    state = _short_state_breached()
    pos = {"symbol": "DOMRF@MISX", "quantity": -2, "average_price": 2126.4,
           "current_price": 2127.5}
    c = FakeSltpClient(positions=[pos], orders=[], quote_last=2127.5)
    monkeypatch.setattr(
        d, "_place_density_protection",
        lambda *a, **k: {"error": ["SL 2126.6 < last 2127.5 < TP 2124.2"], "sl": 2126.6, "tp": 2124.2},
    )
    now = datetime(2026, 12, 29, 10, 47, tzinfo=MSK)
    events = d.manage_positions(c, state, d.DEFAULTS, now, positions=[pos], orders=[], notify=False)
    assert any(e["event"] == "emergency_close" for e in events)
    assert c.placed and c.placed[0]["side"] == "BUY"
    assert c.placed[0]["order_type"] == "ORDER_TYPE_MARKET"
    assert c.placed[0]["qty"] == 2
    rec = state["positions"]["DOMRF@MISX"]
    assert rec["emergency_close_order_id"] == c.placed[0]["order_id"]
    # В пределах 2 минут повторную рыночную заявку не дублируем.
    events2 = d.manage_positions(
        c, state, d.DEFAULTS, now + timedelta(seconds=60),
        positions=[pos], orders=[], notify=False,
    )
    assert any(e["event"] == "emergency_close_pending" for e in events2)
    assert len(c.placed) == 1


def test_open_position_emergency_closes_when_stop_breached(monkeypatch):
    state = {"pending": {}, "positions": {}, "last_cancel": {}, "entries_today": {}}
    pos = {"symbol": "DOMRF@MISX", "quantity": -2, "average_price": 2126.4,
           "current_price": 2127.5}
    c = FakeSltpClient(positions=[pos], orders=[], quote_last=2127.5)
    monkeypatch.setattr(
        d, "_place_density_protection",
        lambda *a, **k: {"error": ["геометрия: TP 2124.2 < last 2127.5 < SL 2126.6"]},
    )
    pending = {
        "order_id": "O1", "symbol": "DOMRF@MISX", "ticker": "DOMRF",
        "direction": -1, "quantity": 2, "entry": 2126.4, "stop": 2126.6,
        "tick": 0.1, "cluster": None,
    }
    rec = d.open_position(
        c, state, pending, 2, datetime(2026, 12, 29, 10, 47, tzinfo=MSK),
        d.DEFAULTS, notify=False,
    )
    assert rec["emergency_close_order_id"] == c.placed[0]["order_id"]
    assert c.placed[0]["side"] == "BUY" and c.placed[0]["order_type"] == "ORDER_TYPE_MARKET"
    rows = [json.loads(x) for x in d.JOURNAL.read_text(encoding="utf-8").strip().splitlines()]
    assert any(r["status"] == "emergency_close" for r in rows)


# --- отмена заявки при ушедшей плотности ------------------------------------
class FakeCancelClient:
    account_id = "950034"

    def __init__(self, order):
        self._order = order
        self.cancelled = []

    def order(self, oid):
        return dict(self._order)

    def cancel_order(self, oid):
        self.cancelled.append(oid)
        return {}


def test_reconcile_pending_cancels_when_anchor_density_gone():
    state = {
        "pending": {"O1": {
            "order_id": "O1", "symbol": "SBER@MISX", "ticker": "SBER",
            "order_side": "BUY", "direction": 1, "ticker_side": "bids",
            "quantity": 10, "entry": 100.01, "stop": 99.96, "target": 100.23,
            "tick": 0.01, "anchor_price": 99.98, "anchor_qty": 6000.0,
        }},
        "positions": {}, "last_cancel": {}, "entries_today": {},
    }
    client = FakeCancelClient({"order_id": "O1", "status": "ORDER_STATUS_NEW",
                               "executed_quantity": "0"})
    ob = {"bids": [_lvl(99.98, 1000, False, 0.5)], "asks": [_lvl(100.00, 100)]}
    events = d.reconcile_pending(
        client, state, d.DEFAULTS, datetime(2026, 12, 28, 11, 0, tzinfo=MSK),
        orders=[{"order_id": "O1", "status": "ORDER_STATUS_NEW", "executed_quantity": "0"}],
        orderbook_fn=lambda t: ob, notify=False,
    )
    assert not state["pending"]
    assert client.cancelled == ["O1"]
    assert events and events[0]["event"] == "cancelled"
    row = json.loads(d.JOURNAL.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert row["action"] == "autotrade" and row["status"] == "cancelled_density_gone"


def test_reconcile_pending_drops_canceled_order_with_single_l():
    """Finam отдаёт ORDER_STATUS_CANCELED (одна L) — не держать его в pending."""
    state = {
        "pending": {"O1": {
            "order_id": "O1", "symbol": "SBER@MISX", "ticker": "SBER",
            "order_side": "BUY", "direction": 1, "ticker_side": "bids",
            "quantity": 10, "entry": 100.01, "stop": 99.96, "target": 100.23,
            "tick": 0.01, "anchor_price": 99.98, "anchor_qty": 6000.0,
        }},
        "positions": {}, "last_cancel": {}, "entries_today": {},
    }
    client = FakeCancelClient({"order_id": "O1", "status": "ORDER_STATUS_CANCELED",
                               "executed_quantity": "0"})
    events = d.reconcile_pending(
        client, state, d.DEFAULTS, datetime(2026, 12, 28, 14, 45, tzinfo=MSK),
        orders=[{"order_id": "O1", "status": "ORDER_STATUS_CANCELED",
                 "executed_quantity": "0"}],
        orderbook_fn=lambda t: {"bids": [], "asks": []}, notify=False,
    )
    assert not state["pending"]
    assert events and events[0]["event"] == "terminal"
    assert events[0]["status"] == "ORDER_STATUS_CANCELED"
    row = json.loads(d.JOURNAL.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert row["action"] == "autotrade" and row["status"] == "cancelled"


def test_reconcile_pending_keeps_order_when_orderbook_side_is_empty():
    state = {
        "pending": {"O1": {
            "order_id": "O1", "symbol": "SBER@MISX", "ticker": "SBER",
            "order_side": "BUY", "direction": 1, "ticker_side": "bids",
            "quantity": 10, "entry": 100.01, "stop": 99.96, "target": 100.23,
            "tick": 0.01, "anchor_price": 99.98, "anchor_qty": 6000.0,
        }},
        "positions": {}, "last_cancel": {}, "entries_today": {},
    }
    client = FakeCancelClient({"order_id": "O1", "status": "ORDER_STATUS_NEW",
                               "executed_quantity": "0"})
    # После закрытия сессии T-Invest отдаёт пустой стакан (1970-01-01).
    ob = {"bids": [], "asks": []}
    events = d.reconcile_pending(
        client, state, d.DEFAULTS, datetime(2026, 12, 28, 11, 0, tzinfo=MSK),
        orders=[{"order_id": "O1", "status": "ORDER_STATUS_NEW", "executed_quantity": "0"}],
        orderbook_fn=lambda t: ob, notify=False,
    )
    assert "O1" in state["pending"]
    assert client.cancelled == []
    assert events == []


def test_reconcile_pending_filled_opens_position_and_journal_is_autotrade():
    state = {
        "pending": {"O1": {
            "order_id": "O1", "symbol": "SBER@MISX", "ticker": "SBER",
            "order_side": "BUY", "direction": 1, "ticker_side": "bids",
            "quantity": 10, "entry": 100.01, "stop": 99.96, "target": 100.23,
            "tick": 0.01, "anchor_price": 99.98, "anchor_qty": 6000.0,
            "plan": {"setup": "density", "entry": 100.01, "stop": 99.96, "target": 100.23},
        }},
        "positions": {}, "last_cancel": {}, "entries_today": {},
    }
    pos = {"symbol": "SBER@MISX", "quantity": 10, "average_price": 100.01}
    client = FakeSltpClient(positions=[pos], quote_last=100.01)
    events = d.reconcile_pending(
        client, state, d.DEFAULTS, datetime(2026, 12, 28, 11, 0, tzinfo=MSK),
        orders=[{"order_id": "O1", "status": "ORDER_STATUS_FILLED", "executed_quantity": "10"}],
        orderbook_fn=lambda t: None, notify=False,
    )
    assert any(e["event"] == "filled" for e in events)
    assert not state["pending"]
    rec = state["positions"]["SBER@MISX"]
    assert rec["entry"] == 100.01 and rec["target"] == 100.23 and rec["stop"] == 99.96
    # Защита выставлена сразу после фила.
    assert client.placed and client.placed[0]["sl_price"] == 99.96
    assert client.placed[0]["tp_price"] == 100.23
    row = json.loads(d.JOURNAL.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert row["action"] == "autotrade" and row["plan"]["setup"] == "density"


# --- лимиты 12 заявок / 120% депозита ---------------------------------------
class FakeOrderClient:
    account_id = "950034"

    def __init__(self, equity=30000.0):
        self._equity = equity
        self.placed = []
        self._seq = 0

    def positions(self):
        return []

    def active_orders(self):
        return []

    def account(self):
        return {"equity": {"value": str(self._equity)}, "positions": []}

    def place_order(self, symbol, side, quantity, **kwargs):
        self._seq += 1
        oid = f"ORD{self._seq}"
        self.placed.append({"order_id": oid, "symbol": symbol, "side": side,
                            "quantity": quantity, **kwargs})
        return {"order_id": oid, "status": "ORDER_STATUS_NEW", "executed_quantity": "0"}


def _candidates(n, entry=100.0, tick=0.01):
    out = []
    for i in range(n):
        t = f"T{i:02d}"
        out.append({
            "ticker": t, "name": t, "side": "bids", "direction": 1,
            "last": entry, "tick": tick, "lotsize": 10,
            "plan": {"setup": "density", "direction": 1, "order_side": "BUY",
                     "entry": entry, "stop": entry - 4 * tick, "target": entry + 22 * tick,
                     "cluster": {"anchor_price": entry - 0.02, "anchor_qty": 6000}},
            "score": 80.0, "score_parts": {}, "atr_ticks": 25.0,
        })
    return out


def _ok_preflight(client, symbol, side, quantity, limit_price, **kwargs):
    return SimpleNamespace(ok=True, failures=[], card={"symbol": symbol, "side": side})


def test_place_orders_limits_12_orders_and_120_percent_exposure():
    root = load_config()
    cfg = {**d.DEFAULTS, "max_orders_active": 20, "max_new_per_scan": 20,
           "max_total_exposure_pct": 120.0}
    client = FakeOrderClient(equity=30000.0)
    state = {"pending": {}, "positions": {}, "last_cancel": {}, "entries_today": {}}
    now = datetime(2026, 12, 28, 11, 0, tzinfo=MSK)
    events = d.place_orders(
        client, state, _candidates(14), cfg, now,
        account=client.account(), positions=[], active_orders=[],
        root_cfg=root, notify=False, preflight_fn=_ok_preflight,
    )
    assert len(client.placed) == 12
    assert len(state["pending"]) == 12
    assert all(p["quantity"] == 30 for p in client.placed)  # 3 лота × 10 шт = 3000 ₽ = 10%
    assert d.planned_exposure_pct(client.account(), state, []) == 120.0
    assert sum(1 for e in events if e["event"] == "placed") == 12
    # 13-я и 14-я заявки не выставлены из-за лимита 120%.
    tickers = {r["ticker"] for r in state["pending"].values()}
    assert "T12" not in tickers and "T13" not in tickers


def test_place_orders_slots_respect_total_limit_12():
    root = load_config()
    cfg = {**d.DEFAULTS}  # max_orders_active=12, max_new_per_scan=12
    client = FakeOrderClient(equity=30000.0)
    state = {"pending": {}, "positions": {}, "last_cancel": {}, "entries_today": {}}
    now = datetime(2026, 12, 28, 11, 0, tzinfo=MSK)
    d.place_orders(
        client, state, _candidates(14), cfg, now,
        account=client.account(), positions=[], active_orders=[],
        root_cfg=root, notify=False, preflight_fn=_ok_preflight,
    )
    assert len(state["pending"]) == 12  # все 12 слотов выставляются за один скан
    d.place_orders(
        client, state, _candidates(14), cfg, now,
        account=client.account(), positions=[], active_orders=[],
        root_cfg=root, notify=False, preflight_fn=_ok_preflight,
    )
    assert len(state["pending"]) == 12


def test_place_orders_short_uses_sell_and_preflight_cfg_flags():
    root = load_config()
    cfg = {**d.DEFAULTS}
    client = FakeOrderClient(equity=30000.0)
    state = {"pending": {}, "positions": {}, "last_cancel": {}, "entries_today": {}}
    seen = {}

    def preflight_spy(cl, symbol, side, quantity, limit_price, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(ok=True, failures=[], card={})

    cand = _candidates(1)[0]
    cand["side"] = "asks"
    cand["direction"] = -1
    cand["plan"].update({"direction": -1, "order_side": "SELL", "stop": 100.04,
                         "target": 99.78})
    d.place_orders(
        client, state, [cand], cfg, datetime(2026, 12, 28, 11, 0, tzinfo=MSK),
        account=client.account(), positions=[], active_orders=[],
        root_cfg=root, notify=False, preflight_fn=preflight_spy,
    )
    assert client.placed[0]["side"] == "SELL"
    assert seen["allow_short"] is True
    assert seen["cfg"]["allow_margin"] is True
    assert seen["cfg"]["check_depth"] is False
    assert seen["cfg"]["max_price_deviation_pct"] == 100.0


def test_control_positions_skips_generic_trailing_for_density_positions(tmp_path):
    p = tmp_path / "density_state.json"
    p.write_text(json.dumps({"positions": {"SBER@MISX": {"ticker": "SBER"}}}), encoding="utf-8")
    syms = control_positions.density_position_symbols(p)
    assert syms == {"SBER@MISX"}
    assert control_positions.density_position_symbols(tmp_path / "none.json") == set()


def test_pretrade_allows_margin_and_skips_depth_when_configured(monkeypatch):
    import pretrade as pt
    from finam_client import FinamClient

    class C:
        account_id = "950034"
        def asset_params(self, sym):
            return {"trade_lot_size": 10, "tradeable": True, "longable": {"value": "AVAILABLE"}}
        def quote(self, sym):
            return {"last": 100.0, "bid": 99.99, "ask": 100.01,
                    "timestamp": "2026-12-28T08:00:00Z"}
        def orderbook(self, sym):
            return [{"price": 99.99, "buy_size": 10, "sell_size": 0},
                    {"price": 100.01, "buy_size": 0, "sell_size": 10}]
        def cash_rub(self):
            return 1000.0
        def equity(self):
            return 30000.0
        def positions(self):
            return []
        def active_orders(self):
            return []

    monkeypatch.setattr(pt, "_quote_age_sec", lambda q: 1.0)
    now = datetime(2026, 12, 28, 11, 0, tzinfo=MSK)
    base_cfg = load_config()
    cfg = {**base_cfg, "max_price_deviation_pct": 100.0, "check_depth": True,
           "allow_margin": False}
    # Без allow_margin/check_depth заявка на 3000 ₽ при кэше 1000 ₽ блокируется.
    v_strict = pt.preflight(C(), "SBER", "BUY", 30, 100.0, cfg=cfg, now=now)
    assert not v_strict.ok
    assert any("кэш" in c.name for c in v_strict.failures)
    # У сетапа плотностей: маржа разрешена, глубина топ-5 не проверяется.
    v_density = pt.preflight(C(), "SBER", "BUY", 30, 100.0,
                             cfg={**cfg, "allow_margin": True, "check_depth": False}, now=now)
    assert v_density.ok, [c.detail for c in v_density.failures]


# --- критерии 30.12: топ-150, зона 5–35 шагов, одиночные уровни разрешены и приоритетнее ---
def test_filter_levels_by_distance_long_and_short():
    tick = 0.01
    last = 100.0
    bids = [_lvl(round(last - k * tick, 2), 100) for k in range(0, 46)]
    asks = [_lvl(round(last + k * tick, 2), 100) for k in range(0, 46)]
    zb = d.filter_levels_by_distance(bids, tick, "bids", last, 5, 35)
    za = d.filter_levels_by_distance(asks, tick, "asks", last, 5, 35)
    assert len(zb) == 31 and len(za) == 31
    assert min(last - lv["price"] for lv in zb) >= 5 * tick - 1e-9
    assert max(last - lv["price"] for lv in zb) <= 35 * tick + 1e-9
    assert min(lv["price"] - last for lv in za) >= 5 * tick - 1e-9
    assert max(lv["price"] - last for lv in za) <= 35 * tick + 1e-9
    # 0/0 — фильтр выключен.
    assert len(d.filter_levels_by_distance(bids, tick, "bids", last, 0, 0)) == len(bids)


def _book_row(last=100.0):
    return {"SECID": "TEST", "SHORTNAME": "Test", "MINSTEP": 0.01,
            "LOTSIZE": 1, "LAST": last}


def test_book_candidates_only_zone_5_35_ticks_and_single_levels():
    cfg = dict(d.DEFAULTS)
    tick = 0.01
    # Много мелких уровней для средней величины.
    small_bids = [_lvl(round(100.0 - k * tick, 2), 10) for k in range(5, 21)]
    # Кластер в 25–26 шагах: 2 уровня, якорь 6000.
    zone_bids = [_lvl(99.75, 6000), _lvl(99.74, 5000)]
    ob = {"bids": small_bids + zone_bids, "asks": []}
    cands = d.book_candidates("TEST", _book_row(), ob, cfg)
    assert len(cands) == 1
    c = cands[0]
    assert c["side"] == "bids" and c["cluster"]["level_count"] == 2
    assert c["anchor_distance_ticks"] == 25
    assert c["total_ratio"] >= cfg["min_density_ratio"]
    assert c["value_rub"] >= cfg["min_cluster_value_rub"]

    # Кластер в 3–4 шагах от last — ближе зоны 5–35, не берём.
    near_bids = [_lvl(99.97, 6000), _lvl(99.96, 5000)] + [
        _lvl(round(100.0 - k * tick, 2), 10) for k in range(5, 21)
    ]
    assert d.book_candidates("TEST", _book_row(), {"bids": near_bids, "asks": []}, cfg) == []

    # Одиночный уровень в зоне (level_count=1) принимается.
    single_bids = small_bids + [_lvl(99.90, 6000)]
    cands_single = d.book_candidates("TEST", _book_row(), {"bids": single_bids, "asks": []}, cfg)
    assert len(cands_single) == 1
    assert cands_single[0]["cluster"]["level_count"] == 1
    assert cands_single[0]["anchor_distance_ticks"] == 10

    # Одиночный уровень за зоной (40 шагов) не берём.
    far_bids = small_bids + [_lvl(99.60, 6000)]
    assert d.book_candidates("TEST", _book_row(), {"bids": far_bids, "asks": []}, cfg) == []


def test_single_level_candidate_scores_higher_than_cluster():
    cfg = dict(d.DEFAULTS)

    def cand(levels):
        return {
            "ticker": "TEST", "side": "bids", "value_rub": 3_000_000.0,
            "total_ratio": 10.0, "plan": {"direction": 1},
            "cluster": {"level_count": levels},
        }

    single = d.score_candidate(cand(1), atr_ticks=10.0, h1=None, d1=None, cfg=cfg)
    cluster = d.score_candidate(cand(2), atr_ticks=10.0, h1=None, d1=None, cfg=cfg)
    assert single["score"] > cluster["score"]
    assert single["score_parts"]["single_level_bonus_pct"] == cfg["single_level_bonus_pct"]
    assert cluster["score_parts"]["single_level_bonus_pct"] == 0.0


def test_build_universe_takes_top_n_by_turnover(monkeypatch):
    monkeypatch.setattr(d, "_avg_turnover_map", lambda *a, **k: {})
    cfg = dict(d.DEFAULTS)
    cfg["universe_top_n"] = 2
    rows = []
    for ticker, turnover in (("AAA", 100_000_000), ("BBB", 50_000_000),
                             ("CCC", 30_000_000), ("DDD", 10_000_000)):
        rows.append({
            "SECID": ticker, "SECTYPE": "1", "MINSTEP": 0.01, "LOTSIZE": 1,
            "LAST": 100.0, "TRADINGSTATUS": "T", "VALTODAY_RUR": turnover,
        })
    out = d.build_universe(rows, cfg, datetime(2026, 12, 29, 12, 0, tzinfo=MSK), equity=100_000)
    assert [r["SECID"] for r in out] == ["AAA", "BBB"]


# --- идеи владельца 29.12: пауза после стопа, лимит убытка, конец сессии ---
def test_entries_allowed_blocks_last_15_minutes_and_daily_loss(monkeypatch):
    root = load_config()
    cfg = d.load_density_config(root)
    monkeypatch.setattr(d, "is_trading_day", lambda now=None: True)
    late = datetime(2026, 12, 28, 18, 30, tzinfo=MSK)
    ok, reason = d.entries_allowed(root, cfg, late)
    assert not ok and "последние" in reason
    early = datetime(2026, 12, 28, 18, 20, tzinfo=MSK)
    ok, reason = d.entries_allowed(root, cfg, early, equity=30000.0, daily_pnl=-100.0)
    assert ok, reason
    ok, reason = d.entries_allowed(root, cfg, early, equity=30000.0, daily_pnl=-601.0)
    assert not ok and "дневной лимит убытка" in reason


def test_stop_times_from_sl_executed_and_cooldown_in_place_orders():
    now = datetime(2026, 12, 29, 11, 0, tzinfo=MSK)
    orders = [{
        "status": "ORDER_STATUS_SL_EXECUTED",
        "withdraw_at": "2026-12-29T07:50:00Z",  # 10:50 MSK
        "sltp_order": {"symbol": "T00@MISX"},
    }, {
        "status": "ORDER_STATUS_SL_EXECUTED",
        "withdraw_at": "2026-12-29T08:40:00Z",  # 11:40 MSK — позже now, не берём
        "sltp_order": {"symbol": "T01@MISX"},
    }]
    state = {"pending": {}, "positions": {}, "last_cancel": {}, "entries_today": {}}
    d.record_stop_times(state, orders, now)
    assert "T00" in state["last_stop"]
    assert "T01" not in state["last_stop"]
    assert d.stop_cooldown_left(state, "T00", now, 30.0) > 0
    assert d.stop_cooldown_left(state, "T01", now, 30.0) == 0
    client = FakeOrderClient(equity=30000.0)
    root = load_config()
    cfg = {**d.DEFAULTS, "pause_after_stop_min": 30.0}
    events = d.place_orders(
        client, state, _candidates(2), cfg, now,
        account=client.account(), positions=[], active_orders=[],
        root_cfg=root, notify=False, preflight_fn=_ok_preflight,
    )
    placed = [e["ticker"] for e in events if e["event"] == "placed"]
    assert placed == ["T01"]
    rows = [json.loads(x) for x in d.JOURNAL.read_text(encoding="utf-8").strip().splitlines()]
    assert any(r["status"] == "skipped_stop_cooldown" and r["ticker"] == "T00" for r in rows)


def test_place_orders_sector_limit_and_dividend_gap(monkeypatch):
    root = load_config()
    cfg = {**d.DEFAULTS, "sector_limit_enabled": True, "max_positions_per_sector": 2,
           "dividend_filter_enabled": True, "dividend_guard_days": 3}
    now = datetime(2026, 12, 29, 11, 0, tzinfo=MSK)
    meta = {t: {"sector": "energy", "next_dividend": None, "last_buy_date": None}
            for t in ("T00", "T01", "T02")}
    meta["T01"] = {"sector": "energy", "next_dividend": "2026-12-30", "last_buy_date": "2026-12-29"}
    monkeypatch.setattr(d, "META_PROVIDER", lambda tickers, when=None: meta)
    client = FakeOrderClient(equity=30000.0)
    state = {"pending": {}, "positions": {}, "last_cancel": {}, "entries_today": {}}
    events = d.place_orders(
        client, state, _candidates(3), cfg, now,
        account=client.account(), positions=[], active_orders=[],
        root_cfg=root, notify=False, preflight_fn=_ok_preflight,
    )
    placed = [e["ticker"] for e in events if e["event"] == "placed"]
    assert placed == ["T00", "T02"]
    rows = [json.loads(x) for x in d.JOURNAL.read_text(encoding="utf-8").strip().splitlines()]
    assert any(r["status"] == "skipped_dividend_gap" and r["ticker"] == "T01" for r in rows)


def test_trailing_ratchets_stop_after_new_high_and_does_not_retreat():
    state = _state_pos_long()
    pos = {"symbol": "SBER@MISX", "quantity": 10, "average_price": 100.0, "current_price": 100.09}
    old = {"order_id": "OLD", "status": "ORDER_STATUS_WATCHING",
           "sltp_order": {"symbol": "SBER@MISX", "side": "SIDE_SELL", "quantity_sl": 10,
                          "sl_price": 99.96, "tp_price": 100.22}}
    c = FakeSltpClient(positions=[pos], orders=[old], quote_last=100.09)
    t0 = datetime(2026, 12, 28, 11, 0, tzinfo=MSK)
    d.manage_positions(c, state, d.DEFAULTS, t0, positions=[pos], orders=[old], notify=False)
    assert state["positions"]["SBER@MISX"]["stop"] == 100.00

    c._quote_last = 100.11
    events = d.manage_positions(c, state, d.DEFAULTS, t0 + timedelta(minutes=1),
                                positions=[pos], orders=c.active_orders(), notify=False)
    assert any(e["event"] == "trailing_move" for e in events)
    rec = state["positions"]["SBER@MISX"]
    assert rec["best_price"] == 100.11
    assert rec["stop"] == 100.03  # лучшая 100.11 − 8 шагов
    assert rec["target"] == 100.28
    # Цена откатилась: трейлинг не двигает стоп назад.
    c._quote_last = 100.08
    events2 = d.manage_positions(c, state, d.DEFAULTS, t0 + timedelta(minutes=2),
                                 positions=[pos], orders=c.active_orders(), notify=False)
    assert not any(e["event"].startswith("trailing") for e in events2)
    assert state["positions"]["SBER@MISX"]["stop"] == 100.03
