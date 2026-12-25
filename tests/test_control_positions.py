"""Тесты контроля позиций: трейлинг лонгов (без сети)."""
from __future__ import annotations

import pytest
import math

import control_positions

# настоящая реализация ATR-кэша: autouse-фикстура _atr подменяет её заглушкой
_REAL_ATR_MAP = control_positions._atr_pct_map


class FakeClient:
    account_id = "TEST"

    def __init__(self, positions, orders=None, index_last=90.0, index_open=90.0):
        self.positions_list = positions
        self.orders = orders or []
        self.canceled = []
        self.placed = []
        self.index_last = index_last
        self.index_open = index_open

    def quote(self, symbol):
        if symbol == "RTSI@MISX":
            return {"last": {"value": str(self.index_last)},
                    "open": {"value": str(self.index_open)}}
        for p in self.positions_list:
            if p.get("symbol") == symbol:
                return {"last": p.get("current_price") or {}}
        return {}

    def asset(self, symbol):
        if symbol.upper().startswith("SI"):
            return {"min_step": "1", "decimals": 0}   # Si: шаг 1 ₽
        return {"min_step": "1", "decimals": 2}       # акции/BR: шаг 0.01

    def positions(self):
        return self.positions_list

    def active_orders(self):
        return [o for o in self.orders if o.get("sltp_order")]

    def cancel_order(self, order_id):
        self.canceled.append(order_id)
        self.orders = [o for o in self.orders if o.get("order_id") != order_id]
        return {"order_id": order_id, "status": "ORDER_STATUS_DISABLED"}

    def place_sltp(self, symbol, side, quantity, *, sl_price=None, tp_price=None,
                   sl_limit_price=None, comment="", **kw):
        self.placed.append({"symbol": symbol, "side": side, "quantity": quantity, "sl": sl_price,
                            "tp": tp_price, "limit": sl_limit_price, "comment": comment})
        order = {
            "order_id": f"new{len(self.placed)}",
            "status": "ORDER_STATUS_WATCHING",
            "sltp_order": {
                "symbol": symbol,
                "side": side,
                "quantity_sl": {"value": str(quantity if sl_price is not None else 0)},
                "sl_price": {"value": str(sl_price or 0)},
                "quantity_tp": {"value": str(quantity if tp_price is not None else 0)},
                "tp_price": {"value": str(tp_price or 0)},
            },
        }
        self.orders.append(order)
        return order


@pytest.fixture(autouse=True)
def _atr(monkeypatch):
    """ATR 4% для тестового тикера: цель TP = вход + 2.5 ATR = +10%."""
    monkeypatch.setattr(control_positions, "_atr_pct_map", lambda *a, **k: {"T": 4.0})
    monkeypatch.setattr(control_positions, "load_config", lambda: {})
    # без реального журнала: иначе план по символу из trades_journal.jsonl
    # перебьёт аварийный стоп 0.5%, который проверяют тесты
    monkeypatch.setattr(control_positions, "JOURNAL",
                        control_positions.Path(__file__).with_name("_no_journal.jsonl"))
    control_positions._TICK_CACHE.clear()


def _pos(symbol, qty, entry, last, pnl):
    return {
        "symbol": symbol,
        "quantity": {"value": str(qty)},
        "average_price": {"value": str(entry)},
        "current_price": {"value": str(last)},
        "unrealized_pnl": {"value": str(pnl)},
    }


def _sl_order(symbol, qty, sl, oid="sl1", tp=None, tp_qty=None, side="SIDE_SELL", limit=0.0):
    return {
        "order_id": oid,
        "status": "ORDER_STATUS_WATCHING",
        "sltp_order": {
            "symbol": symbol,
            "side": side,
            "quantity_sl": {"value": str(qty)},
            "sl_price": {"value": str(sl)},
            "quantity_tp": {"value": str(tp_qty if tp_qty is not None else (qty if tp else 0))},
            "tp_price": {"value": str(tp or 0)},
            "limit_price": {"value": str(limit)},
        },
    }


def test_place_stops_tops_up_partial_coverage():
    """BTBR 40 шт, SL на 30 → добавляется стоп ровно на 10 шт."""
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 30, 90.0)],
    )
    control_positions.place_stops_for_unprotected(client)
    assert len(client.placed) == 1
    assert client.placed[0]["quantity"] == 10
    assert client.placed[0]["sl"] == 94.525  # min(100, 95) * (1 - 0.005)
    assert "top-up 10/40" in client.placed[0]["comment"]


def test_place_stops_skips_full_coverage():
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 40, 90.0)],
    )
    control_positions.place_stops_for_unprotected(client)
    assert client.placed == []


def test_place_stops_warns_about_over_coverage(capsys):
    """SL больше позиции — не трогаем, но предупреждаем (возможны дубли)."""
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 50, 90.0)],
    )
    control_positions.place_stops_for_unprotected(client)
    assert client.placed == []
    assert "лишняя защита" in capsys.readouterr().out


def test_trail_consolidates_multiple_stops_into_one():
    """Несколько SL по символу → один стоп на весь объём, дублей не остаётся."""
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 104.0, 160.0)],
        orders=[_sl_order("T@MISX", 30, 101.0, "a"), _sl_order("T@MISX", 10, 101.5, "b")],
    )
    control_positions.trail_longs(client)
    assert client.canceled == ["a", "b"]
    assert len(client.placed) == 1
    assert client.placed[0]["quantity"] == 40
    assert client.placed[0]["sl"] == 103.48  # 104 * (1 - 0.005)


def test_trail_sets_take_profit_at_2_5_atr():
    client = FakeClient(positions=[_pos("T@MISX", 4, 100.0, 102.0, 8.0)])
    control_positions.trail_longs(client)
    assert client.placed[0]["tp"] == 110.0  # 100 * (1 + 2.5 * 4%) 


def test_place_stops_does_not_duplicate_existing_take_profit():
    """SL доливается без TP, если тейк уже стоит отдельной заявкой на весь объём."""
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 0, 0, tp=110.0, tp_qty=40)],
    )
    control_positions.place_stops_for_unprotected(client)
    assert len(client.placed) == 1
    assert client.placed[0]["sl"] == 94.525
    assert client.placed[0]["tp"] is None


def test_take_profit_placed_when_missing():
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 40, 94.5)],
    )
    control_positions.place_take_profits(client)
    assert len(client.placed) == 1
    assert client.placed[0]["sl"] is None
    assert client.placed[0]["tp"] == 110.0
    assert client.placed[0]["quantity"] == 40


def test_take_profit_tops_up_partial_coverage():
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 40, 94.5, tp=110.0, tp_qty=30)],
    )
    control_positions.place_take_profits(client)
    assert len(client.placed) == 1
    assert client.placed[0]["quantity"] == 10
    assert client.placed[0]["tp"] == 110.0


def test_take_profit_not_duplicated():
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 40, 94.5, tp=110.0)],
    )
    control_positions.place_take_profits(client)
    assert client.placed == []


def test_take_profit_skipped_when_price_above_target():
    """Цена уже выше цели 2.5 ATR — тейк не ставим, прибыль ведёт трейлинг."""
    client = FakeClient(positions=[_pos("T@MISX", 40, 100.0, 115.0, 600.0)])
    control_positions.place_take_profits(client)
    assert client.placed == []


def test_take_profit_moves_from_stale_far_level():
    """Дальний TP +15% (115 при цели 110) — переставляется на 2.5 ATR, SL сохраняется."""
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 40, 94.5, tp=115.0, tp_qty=40)],
    )
    control_positions.place_take_profits(client)
    assert client.canceled == ["sl1"]
    assert client.placed[-1]["quantity"] == 40
    assert client.placed[-1]["tp"] == 110.0
    assert client.placed[-1]["sl"] == 94.5


def test_take_profit_preserves_tighter_manual_level():
    """Ближний TP (105 при цели 110, цена 95) не отодвигается обратно на 2.5 ATR."""
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 40, 94.5, tp=105.0, tp_qty=40)],
    )
    control_positions.place_take_profits(client)
    assert client.canceled == []
    assert client.placed == []


def test_take_profit_skipped_without_atr(monkeypatch):
    """Нет ATR (например, фьючерс) — TP не выставляем, SL не трогаем."""
    monkeypatch.setattr(control_positions, "_atr_pct_map", lambda *a, **k: {})
    client = FakeClient(
        positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)],
        orders=[_sl_order("T@MISX", 40, 94.5)],
    )
    control_positions.place_take_profits(client)
    assert client.placed == []


def test_trail_profit_above_3_uses_aggressive_stop():
    """Прибыль > 3% -> стоп в 0.5% от цены (агрессивный режим)."""
    client = FakeClient(positions=[_pos("T@MISX", 4, 275.06, 285.0, 39.76)])
    control_positions.trail_longs(client)
    assert len(client.placed) == 1
    assert client.placed[0]["sl"] == 283.575  # 285.0 * (1 - 0.005)
    assert client.placed[0]["comment"].startswith("trail aggressive")


def test_trail_profit_between_1_and_3_uses_classic():
    """Прибыль в (1%, 3%] -> классический трейлинг (стоп = вход * (1 + прибыль - 1))."""
    client = FakeClient(positions=[_pos("T@MISX", 4, 100.0, 102.0, 8.0)])
    control_positions.trail_longs(client)
    assert len(client.placed) == 1
    assert client.placed[0]["sl"] == 101.0
    assert client.placed[0]["comment"].startswith("trail 1%/1%")


def test_trail_profit_below_1_no_placement():
    client = FakeClient(positions=[_pos("T@MISX", 4, 275.06, 274.0, -4.0)])
    control_positions.trail_longs(client)
    assert client.placed == []
    assert client.canceled == []


def test_trail_params_defaults_and_config(monkeypatch):
    monkeypatch.setattr(control_positions, "load_config", lambda: {})
    assert control_positions._trail_params() == (3.0, 0.005)
    cfg = {"trailing": {"stocks": {"aggressive_from_profit_pct": 2.5, "aggressive_trail_frac": 0.004}}}
    assert control_positions._trail_params(cfg) == (2.5, 0.004)


def test_trail_tightens_stop_when_moex_index_falls():
    """Если индекс МосБиржи падает — стоп ужесточивается (поменьше дистанция до цены)."""
    client = FakeClient(
        positions=[_pos("T@MISX", 4, 275.06, 285.0, 39.76)],
        index_last=895.0,   # индекс падает (было ~895.6)
        index_open=895.6,
    )
    control_positions.trail_longs(client)
    assert len(client.placed) == 1
    # aggressive_trail 0.005, но индекс падает -> dist = min(0.005, 0.003) = 0.003
    assert client.placed[0]["sl"] == 285.0 * (1.0 - 0.003)


def test_trail_classic_does_not_freeze_at_breakeven_when_moex_index_falls():
    """Классический трейлинг (1-3%) продолжает тянуть стоп при падении индекса.

    Раньше market_tighten возвращал target_sl = entry, то есть не давал
    подтянуть стоп выше безубытка (ALRS, CBOM 18.12).
    """
    # лонг: вход 100, цена 102 (+2%) -> SL 101, а не 100
    client = FakeClient(
        positions=[_pos("T@MISX", 4, 100.0, 102.0, 8.0)],
        index_last=895.0,
        index_open=895.6,
    )
    control_positions.trail_longs(client)
    assert len(client.placed) == 1
    assert client.placed[0]["sl"] == 101.0
    # шорт: вход 100, цена 98 (+2.04%) -> SL 98.9592 (вниз), а не 100
    client = FakeClient(
        positions=[_pos("T@MISX", -4, 100.0, 98.0, 8.0)],
        index_last=895.0,
        index_open=895.6,
    )
    control_positions.trail_longs(client)
    assert len(client.placed) == 1
    assert client.placed[0]["side"] == "SIDE_BUY"
    assert client.placed[0]["sl"] == 98.9592


def test_trail_not_tightened_when_moex_index_rises():
    """Если индекс МосБиржи растёт — стоп по обычной агрессивной дистанции."""
    client = FakeClient(
        positions=[_pos("T@MISX", 4, 275.06, 285.0, 39.76)],
        index_last=900.0,   # индекс растёт
        index_open=895.6,
    )
    control_positions.trail_longs(client)
    assert len(client.placed) == 1
    assert client.placed[0]["sl"] == 285.0 * (1.0 - 0.005)


# -- шорты: те же права, что у лонгов -----------------------------------------

def test_place_stops_for_short_uses_buy_above_entry():
    """Шорт без стопа: BUY-стоп выше входа (100 * 1.005), на весь объём."""
    client = FakeClient(positions=[_pos("T@MISX", -40, 100.0, 95.0, 200.0)])
    control_positions.place_stops_for_unprotected(client)
    assert len(client.placed) == 1
    assert client.placed[0]["side"] == "SIDE_BUY"
    assert client.placed[0]["quantity"] == 40
    assert client.placed[0]["sl"] == 100.5


def test_place_stops_short_cancels_wrong_side_protection():
    """SELL-стоп на шорте не защищает, а увеличил бы позицию — снимаем и ставим BUY."""
    client = FakeClient(
        positions=[_pos("T@MISX", -40, 100.0, 95.0, 200.0)],
        orders=[_sl_order("T@MISX", 40, 90.0, "wrong", side="SIDE_SELL")],
    )
    control_positions.place_stops_for_unprotected(client)
    assert client.canceled == ["wrong"]
    assert client.placed[0]["side"] == "SIDE_BUY"


def test_place_stops_short_skips_full_coverage():
    client = FakeClient(
        positions=[_pos("T@MISX", -40, 100.0, 95.0, 200.0)],
        orders=[_sl_order("T@MISX", 40, 100.5, side="SIDE_BUY")],
    )
    control_positions.place_stops_for_unprotected(client)
    assert client.placed == []


def test_trail_short_tightens_stop_downward():
    """Шорт в прибыли > 3%: стоп подтягивается вниз (0.5% над ценой), сторона BUY."""
    client = FakeClient(positions=[_pos("T@MISX", -4, 100.0, 96.0, 16.0)])
    control_positions.trail_longs(client)
    assert len(client.placed) == 1
    assert client.placed[0]["side"] == "SIDE_BUY"
    assert client.placed[0]["sl"] == round(96.0 * 1.005, 4)


def test_trail_short_does_not_loosen_existing_stop():
    """Действующий стоп уже ниже цели — не двигаем вверх (шорт не ослабляем)."""
    client = FakeClient(
        positions=[_pos("T@MISX", -4, 100.0, 96.0, 16.0)],
        orders=[_sl_order("T@MISX", 4, 96.2, side="SIDE_BUY")],
    )
    control_positions.trail_longs(client)
    assert client.placed == []
    assert client.canceled == []


def test_take_profit_short_below_entry():
    """Шорт: цель = вход − 2.5 ATR = 90, сторона BUY."""
    client = FakeClient(
        positions=[_pos("T@MISX", -40, 100.0, 95.0, 200.0)],
        orders=[_sl_order("T@MISX", 40, 100.5, side="SIDE_BUY")],
    )
    control_positions.place_take_profits(client)
    assert len(client.placed) == 1
    assert client.placed[0]["side"] == "SIDE_BUY"
    assert client.placed[0]["tp"] == 90.0
    assert client.placed[0]["sl"] is None


# -- лимитная цена стопа и защита от дребезга ---------------------------------

def test_stop_placed_with_limit_price_below_sl():
    """Стоп лонга: заявка при срабатывании — лимит на 1% ниже стопа (маркет запрещён)."""
    client = FakeClient(positions=[_pos("BAZA@MISX", 90, 143.41, 151.6, 737.4)])
    control_positions.place_stops_for_unprotected(client)
    assert len(client.placed) == 1
    p = client.placed[0]
    sl = round(143.41 * (1.0 - 0.005), 4)  # незащищённый лонг: стоп от входа
    frac = control_positions.SL_LIMIT_SLIPPAGE_FRAC
    raw = min(sl * (1 - frac), sl - 0.01)
    expected = math.floor(raw / 0.01 + 1e-9) * 0.01  # шаг бумаги 0.01
    assert p["sl"] == sl
    assert p["limit"] == round(expected, 6)
    assert p["limit"] < p["sl"]


def test_short_stop_limit_above_sl():
    """Шорт: лимит при срабатывании BUY-стопа — выше стопа."""
    client = FakeClient(positions=[_pos("T@MISX", -40, 100.0, 105.0, -200.0)])
    control_positions.place_stops_for_unprotected(client)
    p = client.placed[0]
    assert p["side"] == "SIDE_BUY"
    assert p["limit"] > p["sl"]


def test_trail_ignores_tiny_stop_improvement():
    """Улучшение стопа на 0.08% (<0.15%) не стоит отмены/перестановки заявки."""
    client = FakeClient(
        positions=[_pos("T@MISX", 4, 100.0, 104.0, 16.0)],
        orders=[_sl_order("T@MISX", 4, 103.4)],
    )
    control_positions.trail_longs(client)
    assert client.placed == []
    assert client.canceled == []


def test_place_stops_skips_symbols_touched_this_run():
    """Символ уже обработан трейлингом — второй проход не ставит дубль."""
    client = FakeClient(positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)])
    control_positions.place_stops_for_unprotected(client, {"T@MISX"})
    assert client.placed == []


def test_rearm_replaces_stop_without_limit_price():
    """Действующий стоп без limit_price переставляется с лимитом, уровни сохраняются."""
    client = FakeClient(
        positions=[_pos("BAZA@MISX", 90, 143.41, 151.6, 737.4)],
        orders=[_sl_order("BAZA@MISX", 90, 151.26, "old", tp=160.03)],
    )
    touched = control_positions.rearm_limit_stops(client)
    assert touched == {"BAZA@MISX"}
    assert client.canceled == ["old"]
    assert len(client.placed) == 1
    p = client.placed[0]
    assert p["sl"] == 151.26 and p["tp"] == 160.03
    assert p["limit"] > 0


def test_rearm_skips_stop_with_limit_price():
    client = FakeClient(
        positions=[_pos("BAZA@MISX", 90, 143.41, 151.6, 737.4)],
        orders=[_sl_order("BAZA@MISX", 90, 151.26, tp=160.03, limit=143.0)],
    )
    assert control_positions.rearm_limit_stops(client) == set()
    assert client.placed == [] and client.canceled == []


# -- фьючерсы: SL/TP в пунктах, безубыток и сдвиг TP на 0.5R ----------------

def _fut_cfg(points=400):
    return {"futures_stops": {"SI": points}}


def test_futures_long_initial_sl_and_tp(monkeypatch):
    """Лонг Si: SL = вход − 400 пп, TP = вход + 1.5×400 = +600 пп."""
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg())
    client = FakeClient(positions=[_pos("SIZ6@RTSX", 1, 82539.0, 82539.0, 0.0)])
    assert control_positions.manage_futures(client) == {"SIZ6@RTSX"}
    p = client.placed[0]
    assert p["side"] == "SIDE_SELL"
    assert p["sl"] == 82139.0
    assert p["tp"] == 83139.0


def test_futures_long_breakeven_and_tp_extension(monkeypatch):
    """Прибыль 401 пп (строго > 1R 400): SL в безубыток, TP — 2R."""
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg())
    client = FakeClient(positions=[_pos("SIZ6@RTSX", 1, 82539.0, 82940.0, 401.0)])
    control_positions.manage_futures(client)
    p = client.placed[0]
    assert p["sl"] == 82539.0
    assert p["tp"] == 83339.0


def test_futures_breakeven_requires_profit_above_1r(monkeypatch):
    """Ровно 1R (400 пп) — ещё не сдвиг: первый сдвиг строго сверх стопа."""
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg())
    client = FakeClient(
        positions=[_pos("SIZ6@RTSX", 1, 82539.0, 82939.0, 400.0)],
        orders=[_sl_order("SIZ6@RTSX", 1, 82139.0, tp=83139.0)],
    )
    assert control_positions.manage_futures(client) == set()
    assert client.placed == [] and client.canceled == []
    # прибыль 401 пп (строго > 1R) — сдвиг в безубыток, TP 2R
    client2 = FakeClient(
        positions=[_pos("SIZ6@RTSX", 1, 82539.0, 82940.0, 401.0)],
        orders=[_sl_order("SIZ6@RTSX", 1, 82139.0, tp=83139.0)],
    )
    assert control_positions.manage_futures(client2) == {"SIZ6@RTSX"}
    p = client2.placed[0]
    assert p["sl"] == 82539.0 and p["tp"] == 83339.0


def test_futures_gold_breakeven_at_151_points(monkeypatch):
    """GOLDM: стоп 150 пп (15.0). Первый сдвиг в безубыток — при 151 пп (15.1)."""
    cfg = {"futures_stops": {"GN": 150}, "futures_trail": {"GN": 101}}
    monkeypatch.setattr(control_positions, "load_config", lambda: cfg)
    monkeypatch.setattr(control_positions, "_tick_size", lambda c, s: 0.1)
    initial = [_sl_order("GNH7@RTSX", 1, 3771.6, side="SIDE_BUY", tp=3734.1)]
    # прибыль 150 пп (цена 3741.6) — ещё рано, защита не меняется
    client = FakeClient(positions=[_pos("GNH7@RTSX", -1, 3756.6, 3741.6, 150.0)],
                        orders=initial)
    assert control_positions.manage_futures(client) == set()
    assert client.placed == [] and client.canceled == []
    # прибыль 151 пп (цена 3741.5) — стоп в безубыток, TP 2R
    client2 = FakeClient(positions=[_pos("GNH7@RTSX", -1, 3756.6, 3741.5, 151.0)],
                         orders=initial)
    assert control_positions.manage_futures(client2) == {"GNH7@RTSX"}
    p = client2.placed[0]
    assert p["sl"] == 3756.6
    assert p["tp"] == 3726.6
    assert "прибыль 151 пп > 150" in p["comment"]


def test_futures_short_initial_sl_and_tp(monkeypatch):
    """Шорт Si: SL = вход + 400 пп (BUY), TP = вход − 600 пп."""
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg())
    client = FakeClient(positions=[_pos("SIZ6@RTSX", -1, 82539.0, 82539.0, 0.0)])
    control_positions.manage_futures(client)
    p = client.placed[0]
    assert p["side"] == "SIDE_BUY"
    assert p["sl"] == 82939.0
    assert p["tp"] == 81939.0


def test_futures_short_breakeven_and_tp_extension(monkeypatch):
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg())
    client = FakeClient(positions=[_pos("SIZ6@RTSX", -1, 82539.0, 82138.0, 401.0)])
    control_positions.manage_futures(client)
    p = client.placed[0]
    assert p["sl"] == 82539.0
    assert p["tp"] == 81739.0


def test_futures_no_churn_when_levels_match(monkeypatch):
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg())
    client = FakeClient(
        positions=[_pos("SIZ6@RTSX", 1, 82539.0, 82539.0, 0.0)],
        orders=[_sl_order("SIZ6@RTSX", 1, 82139.0, tp=83139.0)],
    )
    assert control_positions.manage_futures(client) == set()
    assert client.placed == [] and client.canceled == []


def test_futures_managed_by_trailing_script_are_skipped(monkeypatch):
    """BRZ6 ведёт trailing.py — control_positions не ставит ему SL/TP от входа."""
    cfg = {"futures_stops": {"BR": 30}, "trailing": {"BRZ6": {"trail": 0.3}}}
    monkeypatch.setattr(control_positions, "load_config", lambda: cfg)
    client = FakeClient(positions=[_pos("BRZ6@RTSX", 1, 86.0, 86.1, 0.0)])
    assert control_positions.manage_futures(client) == set()
    assert client.placed == []


def test_futures_br_points_are_ticks_not_rubles(monkeypatch):
    """BR: 30 пп = 0.30 цены (шаг 0.01), а не 30 ₽.

    Шорт 84.46: SL 84.76 (+0.30), TP 84.01 (−0.45). Старый расчёт без шага
    давал SL 114.46 и TP 39.46 — в 100 раз шире.
    """
    monkeypatch.setattr(control_positions, "load_config",
                        lambda: {"futures_stops": {"BR": 30}})
    client = FakeClient(positions=[_pos("BRF7@RTSX", -1, 84.46, 84.46, 0.0)])
    assert control_positions.manage_futures(client) == {"BRF7@RTSX"}
    p = client.placed[0]
    assert p["side"] == "SIDE_BUY"
    assert p["sl"] == 84.76
    assert p["tp"] == 84.01


def test_rearm_skips_futures(monkeypatch):
    """Стоп фьючерса не переводим в лимит: им управляет свой менеджер/трейлинг."""
    monkeypatch.setattr(control_positions, "load_config",
                        lambda: {"futures_stops": {"SI": 400}})
    client = FakeClient(
        positions=[_pos("SIZ6@RTSX", 1, 82539.0, 82539.0, 0.0)],
        orders=[_sl_order("SIZ6@RTSX", 1, 82139.0, tp=83139.0)],
    )
    assert control_positions.rearm_limit_stops(client) == set()
    assert client.placed == [] and client.canceled == []


# -- трейлинг фьючерсов шагами: Si 100 пп, BR 10 пп -------------------------

def _fut_cfg_trail(points=400, step=100):
    return {"futures_stops": {"SI": points}, "futures_trail": {"SI": step}}


def test_futures_trailing_moves_stop_by_step(monkeypatch):
    """Шорт Si, прибыль 500 пп = 1R + один шаг 100 пп: стоп уходит на вход − 100."""
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg_trail())
    client = FakeClient(positions=[_pos("SIZ6@RTSX", -1, 82539.0, 82039.0, 500.0)])
    assert control_positions.manage_futures(client) == {"SIZ6@RTSX"}
    p = client.placed[0]
    assert p["side"] == "SIDE_BUY"
    assert p["sl"] == 82439.0     # вход − 100 пп
    assert p["tp"] == 81739.0     # вход − 2R
    assert "трейлинг 1×100" in p["comment"]


def test_futures_trailing_long_moves_stop_up(monkeypatch):
    """Лонг Si, прибыль 700 пп = 1R + три шага: стоп на вход + 300."""
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg_trail())
    client = FakeClient(positions=[_pos("SIZ6@RTSX", 1, 82539.0, 83239.0, 700.0)])
    control_positions.manage_futures(client)
    p = client.placed[0]
    assert p["side"] == "SIDE_SELL"
    assert p["sl"] == 82839.0
    assert p["tp"] == 83339.0


def test_futures_trailing_does_not_loosen_on_pullback(monkeypatch):
    """Цена откатилась к безубытку — пройденный уровень стопа не отодвигается."""
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg_trail())
    client = FakeClient(
        positions=[_pos("SIZ6@RTSX", -1, 82539.0, 82139.0, 400.0)],
        orders=[_sl_order("SIZ6@RTSX", 1, 82439.0, side="SIDE_BUY", tp=81739.0)],
    )
    assert control_positions.manage_futures(client) == set()
    assert client.placed == [] and client.canceled == []


def test_futures_br_trailing_step_is_10_points(monkeypatch):
    """BR: шаг 10 пп = 0.10. Шорт 84.46, прибыль 0.70 (1R 0.30 + 4 шага)."""
    cfg = {"futures_stops": {"BR": 30}, "futures_trail": {"BR": 10}}
    monkeypatch.setattr(control_positions, "load_config", lambda: cfg)
    client = FakeClient(positions=[_pos("BRF7@RTSX", -1, 84.46, 83.76, 70.0)])
    control_positions.manage_futures(client)
    p = client.placed[0]
    assert p["sl"] == 84.06      # вход − 0.40
    assert p["tp"] == 83.86      # вход − 0.60 (2R)


def test_futures_without_trail_block_keeps_breakeven_only(monkeypatch):
    """Нет блока futures_trail — работает только правило безубытка."""
    monkeypatch.setattr(control_positions, "load_config", lambda: _fut_cfg())
    client = FakeClient(positions=[_pos("SIZ6@RTSX", -1, 82539.0, 81839.0, 700.0)])
    control_positions.manage_futures(client)
    p = client.placed[0]
    assert p["sl"] == 82539.0    # безубыток, шагов трейлинга нет
    assert p["tp"] == 81739.0    # вход − 2R


def test_futures_breakeven_is_sticky_after_pullback(monkeypatch):
    """Стоп уже на входе, цена вернулась к нему: TP держится на 2R, не 1.5R.

    Реальный случай 15.12: шорт BRF7 84.46, стоп ушёл в безубыток, цена
    откатилась к входу — код пересчитал безубыток по текущей прибыли (0) и
    вернул TP с 83.86 назад на 84.01. Сделка закрылась на 1.5R вместо 2R.
    """
    cfg = {"futures_stops": {"BR": 30}}
    monkeypatch.setattr(control_positions, "load_config", lambda: cfg)
    client = FakeClient(
        # цена ниже входа, но прибыли меньше 1R: безубыток уже пройден раньше
        positions=[_pos("BRF7@RTSX", -1, 84.46, 84.44, 20.0)],
        orders=[_sl_order("BRF7@RTSX", 1, 84.46, side="SIDE_BUY", tp=84.01)],
    )
    assert control_positions.manage_futures(client) == {"BRF7@RTSX"}
    p = client.placed[0]
    assert p["sl"] == 84.46          # безубыток держится
    assert p["tp"] == 83.86          # 2R, а не 1.5R
    assert "SL уже в безубытке" in p["comment"]


def test_futures_comment_prints_ticks_not_price(monkeypatch):
    """В комментарии прибыль в пунктах контракта: 0.31 цены BR = 31 пп (> 30)."""
    cfg = {"futures_stops": {"BR": 30}}
    monkeypatch.setattr(control_positions, "load_config", lambda: cfg)
    client = FakeClient(positions=[_pos("BRF7@RTSX", -1, 84.46, 84.15, 31.0)])
    control_positions.manage_futures(client)
    p = client.placed[0]
    assert p["sl"] == 84.46
    assert p["tp"] == 83.86
    assert "прибыль 31 пп > 30" in p["comment"]


# -- режимы запуска: фьючерсы раз в минуту, акции раз в 10 минут -------------

def test_parse_mode_flags():
    assert control_positions.parse_mode([]) == "all"
    assert control_positions.parse_mode(["--futures-only"]) == "futures"
    assert control_positions.parse_mode(["--stocks-only"]) == "stocks"


def _mode_stub(monkeypatch, calls):
    monkeypatch.setattr(control_positions, "FinamClient",
                        lambda: FakeClient(positions=[]))
    monkeypatch.setattr(control_positions, "manage_futures",
                        lambda c: calls.append("futures") or set())
    for name in ("rearm_limit_stops", "trail_longs", "place_stops_for_unprotected"):
        monkeypatch.setattr(
            control_positions, name,
            lambda c, skip=None, _n=name: calls.append(_n) or set(),
        )
    monkeypatch.setattr(control_positions, "place_take_profits",
                        lambda c, skip=None: calls.append("take_profits"))
    monkeypatch.setattr(control_positions, "write_heartbeat",
                        lambda *a, **k: calls.append("heartbeat"))


def test_main_futures_mode_skips_stock_work(monkeypatch):
    calls: list[str] = []
    _mode_stub(monkeypatch, calls)
    control_positions.main("futures")
    assert calls == ["futures", "heartbeat"]


def test_main_stocks_mode_skips_futures(monkeypatch):
    calls: list[str] = []
    _mode_stub(monkeypatch, calls)
    control_positions.main("stocks")
    assert calls == [
        "rearm_limit_stops",
        "trail_longs",
        "place_stops_for_unprotected",
        "take_profits",
        "heartbeat",
    ]


# -- стоп из плана сделки (journal), а не аварийный 0.5% --------------------

def test_plan_levels_from_journal_reads_last_autotrade_plan(tmp_path):
    from pathlib import Path
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        "\n".join([
            '{"action":"autotrade","symbol":"T@MISX","plan":{"stop":90.0,"target":110.0}}',
            '{"action":"autotrade","symbol":"T@MISX","plan":{"stop":88.5,"target":109.0}}',
            '{"action":"autotrade_skipped","symbol":"T@MISX","plan":{"stop":50.0,"target":60.0}}',
        ]),
        encoding="utf-8",
    )
    plan = control_positions.plan_levels_from_journal("T@MISX", journal)
    assert plan["stop"] == 88.5 and plan["target"] == 109.0


def test_plan_levels_from_journal_missing_file(tmp_path):
    assert control_positions.plan_levels_from_journal("T@MISX", tmp_path / "nope.jsonl") is None


def test_unprotected_uses_plan_stop_and_target(monkeypatch):
    """Позиция без стопа получает стоп плана ATR (88.5), а не 0.5% (94.525)."""
    monkeypatch.setattr(
        control_positions, "plan_levels_from_journal",
        lambda sym: {"stop": 88.5, "target": 109.0},
    )
    client = FakeClient(positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)])
    control_positions.place_stops_for_unprotected(client)
    assert len(client.placed) == 1
    assert client.placed[0]["sl"] == 88.5
    assert client.placed[0]["tp"] == 109.0
    assert "план ATR" in client.placed[0]["comment"]


def test_unprotected_falls_back_to_emergency_when_plan_stop_above_price(monkeypatch):
    """Цена уже ниже стопа плана — аварийный 0.5% от min(вход, цена)."""
    monkeypatch.setattr(
        control_positions, "plan_levels_from_journal",
        lambda sym: {"stop": 99.0, "target": 130.0},
    )
    client = FakeClient(positions=[_pos("T@MISX", 40, 100.0, 95.0, -200.0)])
    control_positions.place_stops_for_unprotected(client)
    assert client.placed[0]["sl"] == 94.525
    assert "аварийный" in client.placed[0]["comment"]


def test_heartbeat_split_by_mode(monkeypatch, tmp_path):
    """Каждый режим пишет свой heartbeat, ручной all — оба файла."""
    files = {
        "futures": tmp_path / "control_positions_futures.heartbeat",
        "stocks": tmp_path / "control_positions_stocks.heartbeat",
    }
    monkeypatch.setattr(control_positions, "HEARTBEAT_FILES", files)

    positions = [{"symbol": "SBER@MISX", "quantity": "10"}]
    control_positions.write_heartbeat("950034", positions, [{}, {}], "futures")
    assert files["futures"].exists() and not files["stocks"].exists()
    import json
    payload = json.loads(files["futures"].read_text(encoding="utf-8"))
    assert payload["mode"] == "futures"
    assert payload["positions"] == 1 and payload["active_orders"] == 2

    control_positions.write_heartbeat("950034", positions, [], "stocks")
    assert files["stocks"].exists()
    assert json.loads(files["stocks"].read_text(encoding="utf-8"))["mode"] == "stocks"
    # фьючерсный файл не тронут акционным режимом
    fut_mtime = files["futures"].stat().st_mtime_ns
    control_positions.write_heartbeat("950034", positions, [], "stocks")
    assert files["futures"].stat().st_mtime_ns == fut_mtime

    # ручной запуск (all) обновляет оба файла
    files["futures"].unlink()
    files["stocks"].unlink()
    control_positions.write_heartbeat("950034", positions, [], "all")
    assert files["futures"].exists() and files["stocks"].exists()
    assert json.loads(files["futures"].read_text(encoding="utf-8"))["mode"] == "all"
    assert json.loads(files["stocks"].read_text(encoding="utf-8"))["mode"] == "all"


# -- ATR: только нужные бумаги, кэш на диске ----------------------------------

def _hist_rows():
    return [
        {"HIGH": "110", "LOW": "100", "CLOSE": "105", "VALUE": "1000000"},
        {"HIGH": "112", "LOW": "102", "CLOSE": "107", "VALUE": "1200000"},
    ]


def test_atr_map_requests_only_given_tickers(monkeypatch, tmp_path):
    monkeypatch.setattr(control_positions, "_atr_pct_map", _REAL_ATR_MAP)
    """ATR спрашивается только по бумагам из позиций, а не по всей доске TQBR."""
    calls: list = []

    def fake_history(days=14, board="TQBR", tickers=None, timeout=20.0, retries=3):
        calls.append(list(tickers) if tickers else tickers)
        return {t: _hist_rows() for t in (tickers or [])}

    monkeypatch.setattr(control_positions.screener, "fetch_history", fake_history)
    monkeypatch.setattr(control_positions, "ATR_CACHE_FILE", tmp_path / "atr_cache.json")
    monkeypatch.setattr(control_positions, "_ATR_CACHE", None)

    got = control_positions._atr_pct_map(["SBER@MISX", "sber", "GAZP"])
    assert calls == [["SBER", "GAZP"]]          # дубли и площадка убраны
    assert set(got) == {"SBER", "GAZP"}
    assert got["SBER"] > 0

    # второй вызов по тем же бумагам в сеть не идёт
    control_positions._atr_pct_map(["SBER"])
    assert len(calls) == 1


def test_atr_cache_survives_moex_outage(monkeypatch, tmp_path):
    monkeypatch.setattr(control_positions, "_atr_pct_map", _REAL_ATR_MAP)
    """MOEX недоступен, но свежий кэш на диске — ATR всё равно есть."""
    import json
    import time

    cache_file = tmp_path / "atr_cache.json"
    cache_file.write_text(json.dumps({"saved_at": time.time(), "atr": {"SBER": 2.5}}),
                          encoding="utf-8")
    monkeypatch.setattr(control_positions, "ATR_CACHE_FILE", cache_file)
    monkeypatch.setattr(control_positions, "_ATR_CACHE", None)
    monkeypatch.setattr(control_positions.screener, "fetch_history",
                        lambda **k: (_ for _ in ()).throw(RuntimeError("MOEX down")))

    assert control_positions.atr_pct_for("SBER@MISX") == 2.5
    assert control_positions.atr_pct_for("GAZP@MISX") is None


def test_atr_cache_expires(monkeypatch, tmp_path):
    monkeypatch.setattr(control_positions, "_atr_pct_map", _REAL_ATR_MAP)
    """Старый кэш (больше TTL) игнорируется — ATR пересчитывается заново."""
    import json
    import time

    cache_file = tmp_path / "atr_cache.json"
    cache_file.write_text(json.dumps({"saved_at": time.time() - 24 * 3600,
                                      "atr": {"SBER": 2.5}}), encoding="utf-8")
    monkeypatch.setattr(control_positions, "ATR_CACHE_FILE", cache_file)
    monkeypatch.setattr(control_positions, "_ATR_CACHE", None)
    called: list = []

    def fake_history(days=14, board="TQBR", tickers=None, timeout=20.0, retries=3):
        called.append(list(tickers or []))
        return {t: _hist_rows() for t in (tickers or [])}

    monkeypatch.setattr(control_positions.screener, "fetch_history", fake_history)
    got = control_positions._atr_pct_map(["SBER"])
    assert called == [["SBER"]]
    assert got["SBER"] > 0


def test_warm_atr_uses_position_tickers(monkeypatch):
    """Прогрев кэша берёт тикеры открытых позиций и не трогает закрытые."""
    seen: list = []
    monkeypatch.setattr(control_positions, "_atr_pct_map",
                        lambda tickers=None: seen.append(tickers) or {})
    client = FakeClient(positions=[
        _pos("SBER@MISX", 10, 100.0, 100.0, 0.0),
        _pos("GAZP@MISX", 0, 100.0, 100.0, 0.0),
        _pos("LKOH@MISX", -2, 100.0, 100.0, 0.0),
    ])
    control_positions.warm_atr_for_positions(client)
    assert seen == [["SBER@MISX", "LKOH@MISX"]]


def test_futures_limit_price_uses_smaller_slippage(monkeypatch):
    """Фьючерсный лимит стопа — 0.5%, а не 5%: иначе биржа отклоняет по коридору."""
    monkeypatch.setattr(control_positions, "_tick_size", lambda c, s: 0.1)
    client = FakeClient(positions=[_pos("GNH7@RTSX", -3, 3766.6, 3788.6, -551.73)])
    assert control_positions._sl_limit_price(client, "GNH7@RTSX", 3806.6, "SIDE_BUY") == 3825.7
    # для акций прежние 5%
    assert control_positions._sl_limit_price(client, "T@MISX", 100.0, "SIDE_BUY") == 105.0


def test_futures_gold_family_is_managed_by_points(monkeypatch):
    """GOLDM (GN): 150 пп = 15.0 в цене при шаге 0.1; шорт GNH7 получает SL/TP."""
    cfg = {"futures_stops": {"GN": 150}, "futures_trail": {"GN": 101}}
    monkeypatch.setattr(control_positions, "load_config", lambda: cfg)
    monkeypatch.setattr(control_positions, "_tick_size", lambda c, s: 0.1)
    client = FakeClient(positions=[_pos("GNH7@RTSX", -3, 3766.6, 3788.6, -551.73)])
    assert control_positions.manage_futures(client) == {"GNH7@RTSX"}
    p = client.placed[0]
    assert p["side"] == "SIDE_BUY"
    assert p["sl"] == 3781.6
    assert p["tp"] == 3744.1
    assert p["limit"] == 3800.6
    assert "SL 150 пп" in p["comment"]
