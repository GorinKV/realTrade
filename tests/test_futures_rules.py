"""Правило стопов по фьючерсам: SL в пунктах, TP = 1.5 × SL, безубыток."""
import futures_rules


CFG = {"futures_stops": {"_note": "Si 400, BR 30", "SI": 400, "BR": 30}}


def test_stop_points_by_ticker():
    assert futures_rules.stop_points(CFG, "SiZ6@RTSX") == 400
    assert futures_rules.stop_points(CFG, "BRF7@RTSX") == 30
    assert futures_rules.stop_points(CFG, "BRZ6@RTSX") == 30
    assert futures_rules.stop_points(CFG, "NGZ6@RTSX") is None
    assert futures_rules.stop_points({}, "SIZ6@RTSX") is None


def test_levels_long_and_short():
    # лонг: SL ниже входа на 400 пп, TP выше на 600 пп (1.5R)
    assert futures_rules.levels(82539.0, 400) == (82139.0, 83139.0)
    # шорт: зеркально
    assert futures_rules.levels(82539.0, 400, short=True) == (82939.0, 81939.0)


def test_levels_breakeven_moves_tp_by_half_of_stop_shift():
    # стоп перенесён на 1R (в безубыток), TP — ещё на 0.5R: 1.5R -> 2R
    sl, tp = futures_rules.levels(82539.0, 400, breakeven=True)
    assert sl == 82539.0
    assert tp == 83339.0
    sl, tp = futures_rules.levels(82539.0, 400, short=True, breakeven=True)
    assert sl == 82539.0
    assert tp == 81739.0


def test_tick_size_from_asset():
    assert futures_rules.tick_size({"min_step": "1", "decimals": 0}) == 1.0     # Si
    assert futures_rules.tick_size({"min_step": "1", "decimals": 2}) == 0.01    # BR
    assert futures_rules.tick_size({"min_step": "2", "decimals": 1}) == 0.2     # CNRU
    assert futures_rules.tick_size({}) == 0.01


def test_stop_offset_converts_ticks_to_price():
    assert futures_rules.stop_offset(400, 1.0) == 400.0    # Si: шаг 1 ₽
    assert futures_rules.stop_offset(30, 0.01) == 0.30     # BR: шаг 0.01
    # BR-шорт 84.46: SL 84.76 (+30 тиков), TP 84.01 (−45 тиков)
    sl, tp = futures_rules.levels(84.46, futures_rules.stop_offset(30, 0.01), short=True)
    assert round(sl, 2) == 84.76
    assert round(tp, 2) == 84.01


# -- трейлинг шагами: Si 100 пп, BR 10 пп (правило владельца 15.12.2026) -----

CFG_TRAIL = {"futures_stops": {"SI": 400, "BR": 30},
             "futures_trail": {"SI": 100, "BR": 10}}


def test_trail_step_by_family():
    assert futures_rules.trail_step(CFG_TRAIL, "SiZ6@RTSX") == 100
    assert futures_rules.trail_step(CFG_TRAIL, "BRF7@RTSX") == 10
    assert futures_rules.trail_step(CFG_TRAIL, "NGZ6@RTSX") is None
    assert futures_rules.trail_step({}, "SiZ6@RTSX") is None


def test_trail_shift_counts_steps_after_breakeven():
    # Si: 1R = 400 пп, шаг 100 пп
    assert futures_rules.trail_shift(300, 400, 100) == 0    # до безубытка
    assert futures_rules.trail_shift(400, 400, 100) == 0    # ровно 1R
    assert futures_rules.trail_shift(450, 400, 100) == 0    # неполный шаг
    assert futures_rules.trail_shift(500, 400, 100) == 100
    assert futures_rules.trail_shift(799, 400, 100) == 300
    assert futures_rules.trail_shift(800, 400, 100) == 400
    assert futures_rules.trail_shift(900, 400, 0) == 0      # шаг выключен


def test_trail_shift_br_handles_float_error():
    """BR: 0.70 − 0.30 — в double это 0.39999999999999997, но шагов ровно 4."""
    assert futures_rules.trail_shift(0.70, 0.30, 0.10) == 0.40


def test_gold_family_gn_in_config():
    """GOLDM-фьючерсы (GNH7/GNZ6) входят в семейство GN."""
    cfg = {"futures_stops": {"GN": 150}, "futures_trail": {"GN": 101}}
    assert futures_rules.stop_points(cfg, "GNH7@RTSX") == 150
    assert futures_rules.stop_points(cfg, "GNZ6@RTSX") == 150
    assert futures_rules.trail_step(cfg, "GNH7@RTSX") == 101
