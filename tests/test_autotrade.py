"""Тесты правила автоторговли (без сети)."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import autotrade
from autotrade import (
    autotrade_cfg,
    check_rule,
    count_today_trades,
    deposit_load_pct,
    pick_best,
    size_lots,
)

MSK = ZoneInfo("Europe/Moscow")
NOW = datetime(2026, 11, 24, 12, 0, tzinfo=MSK)


def _order(executed="1", ts="2026-11-24T09:00:00Z"):
    return {"executed_quantity": {"value": executed}, "transact_at": ts}


def test_count_today_trades_uses_msk_date_and_executed_qty():
    orders = [
        _order("1", "2026-11-24T09:00:00Z"),          # сегодня
        _order("2", "2026-11-23T20:00:00Z"),          # вчера по MSK
        _order("0", "2026-11-24T10:00:00Z"),          # не исполнена
        _order("0.5", "2026-11-23T21:30:00Z"),        # 00:30 MSK сегодня
    ]
    assert count_today_trades(orders, NOW) == 2


def test_today_traded_symbols():
    orders = [
        {"executed_quantity": {"value": "1"}, "transact_at": "2026-11-24T09:00:00Z",
         "order": {"symbol": "FLOT@MISX"}},
        {"executed_quantity": {"value": "2"}, "transact_at": "2026-11-23T09:00:00Z",
         "order": {"symbol": "SBER@MISX"}},
        {"executed_quantity": {"value": "0"}, "transact_at": "2026-11-24T10:00:00Z",
         "order": {"symbol": "ASTR@MISX"}},
    ]
    assert autotrade.today_traded_symbols(orders, NOW) == {"FLOT@MISX"}


def test_deposit_load_uses_positions_and_margin():
    account = {
        "equity": {"value": "200000"},
        "positions": [{"quantity": {"value": "1000"}, "current_price": {"value": "100"}}],
        "portfolio_mc": {"initial_margin": {"value": "30000"}},
    }
    pct, detail = deposit_load_pct(account)
    assert pct == 50.0
    assert detail["invested"] == 100000


def test_deposit_load_counts_short_like_long():
    # Шорт нагружает депозит так же, как лонг: минус в количестве не уменьшает нагрузку.
    account = {
        "equity": {"value": "100000"},
        "positions": [
            {"symbol": "T@MISX", "quantity": {"value": "-1000"},
             "current_price": {"value": "100"}},
        ],
        "portfolio_mc": {"initial_margin": {"value": "0"}},
    }
    pct, detail = deposit_load_pct(account)
    assert pct == 100.0
    assert detail["invested"] == 100000


def test_deposit_load_ignores_futures():
    # Фьючерсы не входят в нагрузку: номинал исключён, ГО вычтено из маржи.
    account = {
        "equity": {"value": "100000"},
        "positions": [
            {"symbol": "BAZA@MISX", "quantity": {"value": "100"},
             "current_price": {"value": "100"}},
            {"symbol": "SiZ6@RTSX", "quantity": {"value": "1"},
             "current_price": {"value": "82539"}},
        ],
        "portfolio_mc": {"initial_margin": {"value": "20000"}},
    }
    pct, detail = deposit_load_pct(account, futures_margin=9900)
    assert pct == 10.1
    assert detail["invested"] == 10000
    assert detail["futures_notional"] == 82539
    assert detail["margin_net"] == 10100


def test_size_lots_ten_percent_of_equity():
    # 10% от 35 329 = 3 532.9; лот 10 шт по 80.9 = 809 -> 4 лота
    assert size_lots(35_329, 80.9, 10, 10.0, 32_000) == 4
    # кэш ограничивает: 1 000 ₽ -> 1 лот
    assert size_lots(35_329, 80.9, 10, 10.0, 1_000) == 1
    # лимит стоимости заявки
    assert size_lots(35_329, 80.9, 10, 10.0, 32_000, max_order_value=1_000) == 1
    # лот дороже 10% депозита
    assert size_lots(35_329, 5_000, 1, 10.0, 32_000) == 0


def _cand(ticker="AAA", score=70, spread=0.1, move=4.0, rr=2.0, flow=None, value=10000.0, setup=None):
    plan = {"move_pct": move, "rr": rr, "cost_ok": True, "value_rub": value}
    if setup is not None:
        plan["setup"] = setup
    return {
        "ticker": ticker,
        "score": score,
        "spread_pct": spread,
        "plan": plan,
        "flow": flow,
    }


def test_size_pct_halves_for_funds():
    cfg = autotrade_cfg()
    assert autotrade.size_pct_for({"is_fund": False}, cfg) == 10.0
    assert autotrade.size_pct_for({"is_fund": True}, cfg) == 5.0
    assert autotrade.size_pct_for({"is_fund": True}, {**cfg, "fund_size_multiplier": 0.4}) == 4.0


def test_pick_best_excludes_against_flow_and_wide_spread():
    candidates = [
        _cand("AGAINST", score=95, flow={"bias": -60, "against": True, "confirmed": False}),
        _cand("WIDE", score=95, spread=0.9),
        _cand("LOWSCORE", score=10),
        _cand("TINYMOVE", score=80, move=0.4),
        _cand("OK", score=60, flow={"bias": 30, "against": False, "confirmed": True}),
    ]
    best = pick_best(candidates, autotrade_cfg())
    assert best is not None and best["ticker"] == "OK"


def test_pick_best_filters_pullback_bounce_tiny_value_and_payback():
    cfg = autotrade_cfg()
    # Отключённые сетапы (WR 12–20%) не допускаются даже с высоким score.
    assert pick_best([_cand("PB", score=99, setup="pullback")], cfg) is None
    assert pick_best([_cand("BN", score=99, setup="bounce")], cfg) is None
    # Мелкая позиция < 2000 ₽ отсекается, 2500 ₽ уже проходит.
    assert pick_best([_cand("SMALL", score=99, value=1500.0)], cfg) is None
    ok_small = pick_best([_cand("MIN", score=99, value=2500.0)], cfg)
    assert ok_small is not None and ok_small["ticker"] == "MIN"
    # Ход 1.5% при спреде 0.25%: 1.5% < 4 × (0.15% + 0.25%) = 1.6%
    assert pick_best([_cand("THIN", score=99, move=1.5, spread=0.25)], cfg) is None
    # Тот же ход 1.5%, но спред 0.05%: 1.5% >= 4 × 0.20% = 0.8% — пропускаем.
    ok = pick_best([_cand("OK", score=99, move=1.5, spread=0.05)], cfg)
    assert ok is not None and ok["ticker"] == "OK"


def test_pick_best_prefers_confirmed_flow_and_profit():
    a = _cand("A", score=65, move=3.0, flow={"bias": 20, "against": False, "confirmed": True})
    b = _cand("B", score=65, move=3.0, flow={"bias": 0, "against": False, "confirmed": False})
    cfg = autotrade_cfg()
    pick_best([a, b], cfg)
    assert a["_rank"] > b["_rank"]


class FakeClient:
    account_id = "950034"

    def __init__(self, trades=1, load_equity=200000.0, invested=20000.0):
        self._orders = [_order("1", "2026-11-24T09:00:00Z") for _ in range(trades)]
        self._equity = load_equity
        self._invested = invested

    def account(self):
        qty = self._invested / 100 if self._invested else 0
        return {
            "equity": {"value": str(self._equity)},
            "positions": [{"quantity": {"value": str(qty)}, "current_price": {"value": "100"}}] if qty else [],
            "portfolio_mc": {"initial_margin": {"value": "0"}},
        }

    def orders(self):
        return self._orders


def test_check_rule_allows_under_limits():
    cfg = autotrade_cfg()
    cfg["enabled"] = True
    state = check_rule(FakeClient(trades=1), cfg, NOW)
    assert state["allowed"] is True
    assert state["trades_today"] == 1
    assert state["load_pct"] == 10.0


def test_check_rule_allows_few_trades():
    cfg = autotrade_cfg()
    cfg["enabled"] = True
    state = check_rule(FakeClient(trades=3), cfg, NOW)
    assert state["allowed"] is True
    assert state["trades_today"] == 3


def test_check_rule_blocks_max_trades_per_day():
    cfg = autotrade_cfg()
    cfg["enabled"] = True
    limit = int(cfg["max_trades_per_day"])
    assert limit > 0
    state = check_rule(FakeClient(trades=limit), cfg, NOW)
    assert state["allowed"] is False
    assert "сделок" in state["reason"]


def test_check_rule_blocks_high_load():
    cfg = autotrade_cfg()
    cfg["enabled"] = True
    state = check_rule(FakeClient(trades=1, load_equity=100000, invested=98000), cfg, NOW)
    assert state["allowed"] is False
    assert "нагрузка" in state["reason"]


def test_check_rule_respects_enabled_flag():
    cfg = autotrade_cfg()
    cfg["enabled"] = False
    state = check_rule(FakeClient(trades=0), cfg, NOW)
    assert state["allowed"] is False
    assert "выключена" in state["reason"]


def test_check_rule_blocks_configured_no_entry_date():
    cfg = autotrade_cfg()
    cfg["enabled"] = True
    cfg["no_entry_dates"] = ["2026-11-24"]
    state = check_rule(FakeClient(trades=0), cfg, NOW)
    assert state["allowed"] is False
    assert "новые входы запрещены" in state["reason"]


def test_check_rule_no_entry_date_is_date_scoped():
    cfg = autotrade_cfg()
    cfg["enabled"] = True
    cfg["no_entry_dates"] = ["2026-11-24"]
    next_day = datetime(2026, 11, 25, 12, 0, tzinfo=MSK)
    state = check_rule(FakeClient(trades=0), cfg, next_day)
    assert state["allowed"] is True


class _AssetClient:
    """Клиент-заглушка: только шаг цены фьючерса."""

    def asset(self, symbol):
        return {"min_step": "1", "decimals": 0}  # Si: шаг 1 пункт


def test_protection_levels_futures_use_points_not_atr():
    """Si: SL 400 пп, TP 1.5 × 400 = 600 пп; план по ATR игнорируется."""
    plan = {"stop": 80000.0, "target": 86000.0}
    sl, tp, new_plan, extra = autotrade.protection_levels(
        _AssetClient(), "SiZ6@RTSX", 82539.0, plan, {"futures_stops": {"SI": 400}},
    )
    assert (sl, tp) == (82139.0, 83139.0)
    assert new_plan["stop"] == 82139.0 and new_plan["target"] == 83139.0
    assert extra["futures_stop_points"] == 400


def test_protection_levels_futures_without_rule_places_nothing():
    sl, tp, _, extra = autotrade.protection_levels(
        _AssetClient(), "NGZ6@RTSX", 4.0, {"stop": 3.9, "target": 4.2},
        {"futures_stops": {"SI": 400}},
    )
    assert sl is None and tp is None
    assert "нет правила стопов" in extra["sltp"]["error"]


def test_protection_levels_stock_keeps_plan():
    plan = {"stop": 95.0, "target": 110.0}
    sl, tp, new_plan, extra = autotrade.protection_levels(
        _AssetClient(), "SBER@MISX", 100.0, plan, {},
    )
    assert (sl, tp) == (95.0, 110.0) and new_plan is plan and extra == {}


def test_risk_lots_caps_size_by_plan_stop():
    # 31 000 equity, риск 0.5% = 155 ₽; вход 100, стоп 95 → 5 ₽/шт, лот 10 → 50 ₽/лот → 3 лота
    assert autotrade.risk_lots(31_000, 100.0, 95.0, 10, 0.5) == 3
    # высокий ATR (LSRG-кейс): стоп 163 ₽, риск на лот 1630 ₽ — 0 лотов
    assert autotrade.risk_lots(31_000, 977.4, 818.0, 1, 0.5) == 0
    # без стопа плана ограничение не действует
    assert autotrade.risk_lots(31_000, 100.0, None, 10, 0.5) is None


class _FillClient:
    def __init__(self, statuses):
        self._statuses = list(statuses)
        self._i = 0

    def order(self, order_id):
        s = self._statuses[min(self._i, len(self._statuses) - 1)]
        self._i += 1
        return s


def test_wait_for_fill_returns_when_filled():
    c = _FillClient([
        {"status": "ORDER_STATUS_NEW", "executed_quantity": {"value": "0"}},
        {"status": "ORDER_STATUS_FILLED", "executed_quantity": {"value": "13"}},
    ])
    res = autotrade.wait_for_fill(c, "1", 13, timeout_s=1, poll_s=0)
    assert res["filled"] is True and res["executed"] == 13


def test_wait_for_fill_times_out_without_sleep():
    c = _FillClient([{"status": "ORDER_STATUS_NEW", "executed_quantity": {"value": "0"}}])
    res = autotrade.wait_for_fill(c, "1", 13, timeout_s=0, poll_s=0)
    assert res["filled"] is False and res.get("timeout") is True


class _StepClient:
    """Клиент-заглушка: шаг цены акции 0.05 (MVID: min_step 5, decimals 2)."""

    def asset(self, symbol):
        return {"min_step": "5", "decimals": 2}


def test_protection_levels_stock_aligns_to_price_step():
    """План 39.87 при шаге 0.05 брокер отклоняет — уровень приводится к 39.85."""
    plan = {"stop": 39.87, "target": 47.51}
    sl, tp, _, _ = autotrade.protection_levels(_StepClient(), "MVID@MISX", 42.5, plan, {})
    assert sl == 39.85 and tp == 47.5


# -- правило «второй раз»: купить тот же тикер, если нет других кандидатов -----

def _ord(symbol, side, ts="2026-11-24T09:00:00Z", executed="1"):
    return {
        "order": {"symbol": symbol, "side": side},
        "executed_quantity": {"value": executed},
        "transact_at": ts,
    }


def test_today_buys_by_symbol_counts_only_buys_today():
    orders = [
        _ord("AAA@MISX", "SIDE_BUY"),
        _ord("AAA@MISX", "SIDE_SELL"),
        _ord("AAA@MISX", "SIDE_BUY", ts="2026-11-23T09:00:00Z"),  # вчера
        _ord("BBB@MISX", "SIDE_SELL"),
        _ord("CCC@MISX", "SIDE_BUY", executed="0"),               # не исполнена
    ]
    assert autotrade.today_buys_by_symbol(orders, NOW) == {"AAA@MISX": 1}


def _stub_maybe(monkeypatch, orders, calls):
    monkeypatch.setattr(
        autotrade, "check_rule",
        lambda client, cfg, now=None: {"allowed": True, "reason": "ok",
                                       "trades_today": 1, "load_pct": 5.0},
    )

    def fake_execute(client, cand, cfg, now=None):
        calls.append(cand["ticker"])
        return {"status": "placed", "symbol": cand["ticker"], "quantity": 1,
                "lots": 1, "size_pct": 10.0, "order_status": "ORDER_STATUS_NEW"}

    monkeypatch.setattr(autotrade, "execute", fake_execute)

    class C:
        def orders(self):
            return orders

    return C()


def test_maybe_trade_allows_second_buy_when_no_fresh_candidates(monkeypatch):
    calls: list[str] = []
    orders = [_ord("AAA@MISX", "SIDE_BUY")]
    client = _stub_maybe(monkeypatch, orders, calls)
    res = autotrade.maybe_trade(client, [_cand("AAA")], autotrade_cfg(), NOW)
    assert res["traded"] is True and res["repeat"] is True
    assert calls == ["AAA"]


def test_maybe_trade_prefers_fresh_candidate_over_repeat(monkeypatch):
    calls: list[str] = []
    orders = [_ord("OLD@MISX", "SIDE_BUY")]
    client = _stub_maybe(monkeypatch, orders, calls)
    res = autotrade.maybe_trade(
        client, [_cand("OLD", score=90), _cand("NEW", score=60)], autotrade_cfg(), NOW
    )
    assert res["traded"] is True and res["repeat"] is False
    assert calls == ["NEW"]


def test_maybe_trade_blocks_third_buy_of_same_symbol(monkeypatch):
    calls: list[str] = []
    orders = [_ord("AAA@MISX", "SIDE_BUY"), _ord("AAA@MISX", "SIDE_BUY",
                                                  ts="2026-11-24T09:30:00Z")]
    client = _stub_maybe(monkeypatch, orders, calls)
    res = autotrade.maybe_trade(client, [_cand("AAA")], autotrade_cfg(), NOW)
    assert res["traded"] is False and calls == []
