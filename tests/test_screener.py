"""Тесты скоринга/плана скринера (без сети)."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

import screener

MSK = ZoneInfo("Europe/Moscow")


def _row(**kw):
    row = {
        "SECID": "TEST",
        "LAST": 100.0,
        "HIGH": 103.0,
        "LOW": 99.0,
        "OPEN": 101.0,
        "PREVPRICE": 100.0,
        "LASTTOPREVPRICE": 0.0,
        "VALTODAY": 100_000_000.0,
        "VALTODAY_RUR": 100_000_000.0,
        "NUMTRADES": 2000,
        "LOTSIZE": 1,
        "TRADINGSTATUS": "T",
        "SECTYPE": "1",
    }
    row.update(kw)
    return row


def _stats(**kw):
    stats = {"avg_turnover": 50_000_000.0, "atr_pct": 3.0, "sma": 99.0, "sessions": 14}
    stats.update(kw)
    return stats


def test_day_change_pct_prefers_last_to_prev_price():
    assert screener.day_change_pct(_row(LASTTOPREVPRICE=-1.5)) == -1.5
    assert screener.day_change_pct(_row(LASTTOPREVPRICE=None, LAST=110.0, PREVPRICE=100.0)) == pytest.approx(10.0)
    assert screener.day_change_pct(_row(LASTTOPREVPRICE=None, LAST=None)) == 0.0


def test_pos_in_range_bounds():
    assert screener.pos_in_range(10, 20, 10) == 0.0
    assert screener.pos_in_range(10, 20, 20) == 1.0
    assert screener.pos_in_range(10, 20, 15) == 0.5
    assert screener.pos_in_range(10, 10, 10) is None


def test_session_fraction_main_session():
    assert screener.session_fraction(datetime(2026, 11, 24, 7, 15, tzinfo=MSK)) == 0.05
    assert screener.session_fraction(datetime(2026, 11, 24, 18, 40, tzinfo=MSK)) == 1.0
    mid = screener.session_fraction(datetime(2026, 11, 24, 12, 58, tzinfo=MSK))
    assert 0.48 < mid < 0.52


def test_score_rewards_relative_volume():
    low = screener.score_candidate(_row(VALTODAY_RUR=30_000_000.0), _stats(), 0.5)
    high = screener.score_candidate(_row(VALTODAY_RUR=300_000_000.0), _stats(), 0.5)
    assert high > low


def test_score_direction_uses_close_position_in_range():
    row = _row(LAST=102.9)  # near high
    long_score = screener.score_candidate(row, _stats(), 0.5, direction=1)
    short_score = screener.score_candidate(row, _stats(), 0.5, direction=-1)
    assert long_score > short_score


def test_classify_breakout_pullback_breakdown():
    assert screener.classify(_row(LAST=102.9, LASTTOPREVPRICE=2.0), _stats(sma=99.0)) == "breakout"
    assert screener.classify(_row(LAST=100.5, LASTTOPREVPRICE=1.0), _stats(sma=95.0)) == "pullback"
    assert screener.classify(_row(LAST=99.1, LASTTOPREVPRICE=-2.0), _stats(sma=102.0)) == "breakdown"
    assert screener.classify(_row(LAST=None), _stats()) == "range"


def test_classify_bounce_from_density():
    row = _row(LAST=100.5, LASTTOPREVPRICE=1.0, HIGH=101.0, LOW=99.5)
    stats = _stats(sma=95.0, atr_pct=3.0)
    assert screener.classify(row, stats, density=True) == "bounce"
    assert screener.classify(row, stats, density=False) == "pullback"


def test_trade_plan_bounce_geometry():
    row = _row(LAST=100.5, HIGH=101.0, LOW=99.5, LASTTOPREVPRICE=1.0)
    plan = screener.trade_plan(row, _stats(sma=95.0, atr_pct=3.0), equity=100_000, cash=100_000, setup="bounce", density=100.0)
    assert plan["setup"] == "bounce"
    assert plan["entry"] > 100.0          # вход чуть выше плотности
    assert plan["stop"] < 100.0           # стоп под плотностью, а не на ней
    assert plan["entry"] - plan["stop"] >= plan["entry"] * 0.002 - 1e-6
    assert plan["target"] > plan["entry"]
    assert 1.5 < plan["rr"] < 10
    assert plan["cost_ok"] is True


def test_pullback_density_zone_is_near_price(monkeypatch):
    """Бид в 20% от цены — не «плотность у цены» (раньше зона была ±20%)."""
    import marketdata

    ob = {"bids": [{"price": 99.95, "quantity": 10},
                   {"price": 80.0, "quantity": 100}], "asks": []}
    monkeypatch.setattr(marketdata, "orderbook", lambda *a, **k: ob)
    row = _row(LAST=100.0, LOW=98.0, HIGH=105.0, LASTTOPREVPRICE=2.0)
    stats = _stats(sma=99.0, atr_pct=2.0)
    # 91% объёма в далёком биде: у цены плотности нет
    assert screener._pullback_density(row, stats) is None

    ob["bids"] = [{"price": 99.95, "quantity": 40},
                  {"price": 80.0, "quantity": 100}]
    monkeypatch.setattr(marketdata, "orderbook", lambda *a, **k: ob)
    # 40% объёма у цены (в пределах ±0.2%) — плотность есть
    assert screener._pullback_density(row, stats) == 99.95


def test_is_fund_detects_etf_and_pif():
    assert screener.is_fund({"SECTYPE": "J", "SHORTNAME": "LQDT ETF"})
    assert screener.is_fund({"SECTYPE": "1", "SHORTNAME": "БПИФ Ликвидность"})
    assert not screener.is_fund({"SECTYPE": "1", "SHORTNAME": "Сбербанк"})


def test_screen_bounce_setup_from_density(monkeypatch):
    monkeypatch.setattr(screener, "_pullback_density", lambda row, stats: 100.0)
    universe = [
        _row(SECID="BOUN", LAST=100.5, LASTTOPREVPRICE=1.0, HIGH=101.0, LOW=99.5,
             VALTODAY_RUR=500_000_000.0, SECTYPE="J"),
    ]
    history = {
        "BOUN": [
            {"TRADEDATE": f"2026-11-{d:02d}", "VALUE": 100_000_000, "HIGH": 103, "LOW": 99, "CLOSE": 101}
            for d in range(10, 22)
        ],
    }
    # По умолчанию bounce отключён (отчёт: WR 20%); включаем явно для геометрии.
    off = screener.screen(
        equity=100_000, cash=100_000, top=10,
        now=datetime(2026, 11, 24, 12, 0, tzinfo=MSK),
        universe=universe, history=history,
    )
    assert "BOUN" not in [c["ticker"] for c in off["candidates"]]
    result = screener.screen(
        equity=100_000,
        cash=100_000,
        top=10,
        now=datetime(2026, 11, 24, 12, 0, tzinfo=MSK),
        universe=universe,
        history=history,
        cfg={"allow_pullback": True, "allow_bounce": True},
    )
    tickers = [c["ticker"] for c in result["candidates"]]
    assert "BOUN" in tickers
    cand = [c for c in result["candidates"] if c["ticker"] == "BOUN"][0]
    assert cand["plan"]["setup"] == "bounce"
    assert cand["plan"]["stop"] < 100.0          # стоп под плотностью
    assert cand["plan"]["entry"] > 100.0         # вход чуть выше плотности
    assert cand["plan"]["entry"] > cand["plan"]["stop"]
    assert cand["is_fund"] is True               # SECTYPE=J -> фонд


def test_screen_keeps_pinned_outside_top():
    universe = [
        _row(SECID="HOT", LAST=102.0, LASTTOPREVPRICE=3.0, HIGH=102.5, LOW=99.0, VALTODAY_RUR=900_000_000.0),
        _row(SECID="PIN", LAST=101.5, LASTTOPREVPRICE=1.0, HIGH=102.0, LOW=99.0, VALTODAY_RUR=400_000_000.0),
    ]
    history = {
        t: [
            {"TRADEDATE": f"2026-11-{d:02d}", "VALUE": 100_000_000, "HIGH": 103, "LOW": 99, "CLOSE": 101}
            for d in range(10, 22)
        ]
        for t in ("HOT", "PIN")
    }
    result = screener.screen(
        equity=100_000,
        cash=100_000,
        top=1,
        now=datetime(2026, 11, 24, 12, 0, tzinfo=MSK),
        universe=universe,
        history=history,
        pin={"PIN", "MISSING"},
    )
    tickers = [c["ticker"] for c in result["candidates"]]
    assert tickers[0] == "HOT"
    assert "PIN" in tickers                       # пин не вытесняется top=1
    assert [c for c in result["candidates"] if c["ticker"] == "PIN"][0]["pinned"] is True
    assert result["pin_missing"] == ["MISSING"]    # бумаги нет в универсуме


def test_load_pins_ignores_expired(tmp_path):
    cfg = tmp_path / "trade_config.json"
    cfg.write_text(
        '{"in_play": {"pinned": ['
        '{"ticker": "YDEX", "until": "2026-12-20"},'
        '{"ticker": "SBER", "until": "2026-12-01"}'
        "]}}",
        encoding="utf-8",
    )
    assert screener.load_pins(cfg, today=date(2026, 12, 14)) == {"YDEX"}
    assert screener.load_pins(cfg, today=date(2026, 12, 25)) == set()


def test_fetch_history_queries_each_ticker(monkeypatch):
    calls = []

    def fake_iss(path, **params):
        sec = path.rsplit("/", 1)[-1].removesuffix(".json")
        calls.append(sec)
        return {
            "history": {
                "columns": ["SECID", "TRADEDATE", "VALUE", "HIGH", "LOW", "CLOSE"],
                "data": [[sec, f"2026-11-{d:02d}", 1e8, 103, 99, 101] for d in range(10, 22)],
            }
        }

    monkeypatch.setattr(screener, "_iss", fake_iss)
    hist = screener.fetch_history(days=14, tickers=["SBER", "YDEX"])
    assert calls == ["SBER", "YDEX"]            # по запросу на бумагу, не на весь рынок
    assert set(hist) == {"SBER", "YDEX"}
    assert len(hist["YDEX"]) == 12


def test_screen_requests_history_only_for_liquid(monkeypatch):
    universe = [
        _row(SECID="GOOD", VALTODAY_RUR=500_000_000.0),
        _row(SECID="TINY", VALTODAY_RUR=100_000.0),
    ]
    seen = {}

    def fake_hist(**kwargs):
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(screener, "fetch_board", lambda board="TQBR": universe)
    monkeypatch.setattr(screener, "fetch_history", fake_hist)
    screener.screen(equity=100_000, cash=100_000, top=5)
    assert seen["tickers"] == ["GOOD"]


def test_size_position_respects_risk_and_cash():
    # риск 0.5% от 100 000 = 500 ₽; риск на акцию 10 ₽ -> 50 акций
    assert screener.size_position(100.0, 90.0, equity=100_000, risk_pct=0.5, lotsize=10, cash=1_000_000) == 5
    # кэша хватает только на 2 лота
    assert screener.size_position(100.0, 90.0, equity=100_000, risk_pct=0.5, lotsize=10, cash=2_000) == 1
    assert screener.size_position(100.0, 100.0, equity=100_000, risk_pct=0.5, lotsize=1, cash=10_000) == 0


def test_trade_plan_geometry_and_cost_gate():
    row = _row(LAST=102.9, HIGH=103.0, LOW=99.0, LASTTOPREVPRICE=2.0)
    plan = screener.trade_plan(row, _stats(atr_pct=3.0), equity=100_000, cash=100_000)
    assert plan["setup"] == "breakout"
    assert plan["entry"] > 103.0
    assert plan["stop"] < plan["entry"]
    assert plan["target"] > plan["entry"]
    assert plan["rr"] > 1.5
    assert plan["cost_ok"] is True

    low_vol = screener.trade_plan(_row(LAST=100.0), _stats(atr_pct=0.05), equity=100_000, cash=100_000)
    assert low_vol["cost_ok"] is False
    # Тот же прибыльный план, но слишком мелкий лот (< 2000 ₽) отсекается порогом размера.
    small = screener.trade_plan(row, _stats(atr_pct=3.0), equity=100_000, cash=1_000)
    assert small["value_rub"] < 2000.0 and small["min_value_ok"] is False
    assert small["cost_ok"] is False


def test_screen_filters_liquidity_and_builds_weak_list():
    universe = [
        _row(SECID="GOOD", LAST=101.5, LASTTOPREVPRICE=2.5, HIGH=102.0, LOW=99.0, VALTODAY_RUR=500_000_000.0),
        _row(SECID="TINY", LAST=100.0, VALTODAY_RUR=100_000.0),
        _row(SECID="DOWN", LAST=99.0, LASTTOPREVPRICE=-3.0, LOW=98.5, HIGH=103.0),
    ]
    history = {
        "GOOD": [
            {"TRADEDATE": f"2026-11-{d:02d}", "VALUE": 100_000_000, "HIGH": 103, "LOW": 99, "CLOSE": 101}
            for d in range(10, 22)
        ],
        "DOWN": [
            {"TRADEDATE": f"2026-11-{d:02d}", "VALUE": 100_000_000, "HIGH": 103, "LOW": 99, "CLOSE": 101}
            for d in range(10, 22)
        ],
    }
    result = screener.screen(
        equity=100_000,
        cash=100_000,
        top=10,
        now=datetime(2026, 11, 24, 12, 0, tzinfo=MSK),
        universe=universe,
        history=history,
    )
    tickers = [c["ticker"] for c in result["candidates"]]
    weak = [w["ticker"] for w in result["weak"]]
    assert "GOOD" in tickers
    assert "TINY" not in tickers
    assert "DOWN" in weak
    assert result["market"]["advancers"] >= 1
    assert result["market"]["decliners"] >= 1


def test_classify_short_breakdown_and_pullback():
    # Падение, цена у минимума, ниже SMA -> breakdown
    row = _row(LAST=99.1, LOW=99.0, HIGH=103.0)
    stats = _stats(sma=102.0)
    row["LASTTOPREVPRICE"] = -2.0
    assert screener.classify_short(row, stats) == "breakdown"
    # Падение, цена у SMA (не у минимума) -> pullback
    row2 = _row(LAST=100.0, LOW=98.0, HIGH=103.0)
    row2["LASTTOPREVPRICE"] = -1.0
    assert screener.classify_short(row2, stats) == "pullback"
    # Рост — не шорт
    row3 = _row(LAST=102.9)
    row3["LASTTOPREVPRICE"] = 2.0
    assert screener.classify_short(row3, stats) == "range"


def test_short_plan_geometry_is_mirror_of_long():
    row = _row(LAST=99.1, LOW=99.0, HIGH=103.0)
    row["LASTTOPREVPRICE"] = -3.0
    stats = _stats(atr_pct=3.0, sma=102.0)
    plan = screener.short_plan(row, stats, equity=100_000, cash=100_000)
    assert plan["setup"] == "breakdown"
    assert plan["direction"] == -1
    assert plan["stop"] > plan["entry"] > plan["target"]
    assert plan["rr"] > 1.5
    assert plan["move_pct"] > 0
    assert plan["lots"] > 0
    assert plan["cost_ok"] is True


def test_screen_puts_falling_stock_in_short_list_not_long():
    universe = [
        _row(SECID="GOOD", LAST=101.5, LASTTOPREVPRICE=2.5, HIGH=102.0, LOW=99.0, VALTODAY_RUR=500_000_000.0),
        _row(SECID="DOWN", LAST=99.0, LASTTOPREVPRICE=-3.0, LOW=98.5, HIGH=103.0),
    ]
    hist = [
        {"TRADEDATE": f"2026-11-{d:02d}", "VALUE": 100_000_000, "HIGH": 103, "LOW": 99, "CLOSE": 101}
        for d in range(10, 22)
    ]
    history = {"GOOD": hist, "DOWN": hist}
    result = screener.screen(
        equity=100_000,
        cash=100_000,
        top=10,
        now=datetime(2026, 11, 24, 12, 0, tzinfo=MSK),
        universe=universe,
        history=history,
    )
    long_tickers = [c["ticker"] for c in result["candidates"]]
    short_tickers = [c["ticker"] for c in result["short_candidates"]]
    assert "GOOD" in long_tickers
    assert "DOWN" not in long_tickers
    assert "DOWN" in short_tickers
    assert "DOWN" in [w["ticker"] for w in result["weak"]]
    assert result["short_candidates"][0]["plan"]["direction"] == -1
