"""Уровни защиты по фьючерсам — правило владельца от 11.12.2026.

Стоп по фьючерсу задаётся в пунктах цены контракта
(`trade_config.json` → `futures_stops`: Si — 400 пп, BR — 30 пп), а не в
процентах и не по ATR. Тейк-профит — 1.5 стопа.

Когда прибыль строго больше размера стопа (первый тик сверх 1R: GOLDM
15.1 = 151 пп при стопе 15.0 = 150 пп), стоп переносится в безубыток, а тейк
сдвигается на половину переноса: 1.5R + 0.5R = 2R от входа.

Дальше стоп ведётся трейлингом шагами — правило владельца 15.12.2026:
`trade_config.json` → `futures_trail`: Si — 100 пп, BR — 10 пп. Каждый шаг
прибыли сверх 1R сдвигает стоп на шаг в сторону прибыли; назад стоп не идёт.
"""
from __future__ import annotations

TP_R = 1.5  # TP = 1.5 × SL
BE_R = 1.0  # прибыль строго больше SL — повод перенести стоп в безубыток
TP_R_AFTER_BE = 2.0  # после переноса TP уходит на 0.5R дальше


def stop_points(cfg: dict | None, symbol: str) -> float | None:
    """Размер стопа по фьючерсу в пунктах цены.

    Ключ конфига — тикер или его начало: «SIZ6» для SiZ6, «BR» для любого BR*.
    """
    return _family_value((cfg or {}).get("futures_stops"), symbol)


def trail_step(cfg: dict | None, symbol: str) -> float | None:
    """Шаг трейлинга в пунктах цены (после переноса стопа в безубыток).

    Правило владельца 15.12.2026: Si — 100 пп, BR — 10 пп.
    """
    return _family_value((cfg or {}).get("futures_trail"), symbol)


def _family_value(block: dict | None, symbol: str) -> float | None:
    """Число из блока конфига по семейству контракта (SI, BR, …)."""
    ticker = (symbol or "").split("@")[0].upper()
    for key, value in (block or {}).items():
        if str(key).startswith("_"):
            continue
        k = str(key).upper()
        if ticker == k or ticker.startswith(k):
            try:
                found = float(value)
            except (TypeError, ValueError):
                continue
            if found > 0:
                return found
    return None


def trail_shift(profit: float, be_at: float, step: float) -> float:
    """Смещение стопа от входа шагами трейлинга (0 — двигать ещё рано).

    profit — прибыль в единицах цены, be_at — момент безубытка (1R),
    step — шаг трейлинга. Каждый целый шаг сверх безубытка сдвигает стоп.
    """
    if step <= 0 or profit < be_at:
        return 0.0
    steps = int((profit - be_at + 1e-9) // step)
    return steps * step if steps > 0 else 0.0


def stop_offset(points: float, tick: float) -> float:
    """Перевод стопа из пунктов контракта в единицы цены.

    `futures_stops` задаёт число пунктов цены: Si — 400 при шаге 1 ₽,
    BR — 30 при шаге 0.01. Без умножения на шаг BR-стоп выходил 30 ₽
    (35% цены) вместо 0.30, а TP — 39.46 вместо 84.01.
    """
    return points * (tick if tick and tick > 0 else 0.01)


def levels(entry: float, points: float, short: bool = False,
           breakeven: bool = False) -> tuple[float, float]:
    """Пара (SL, TP) в единицах цены от входа.

    points — уже расстояние в цене (см. stop_offset), не тики.
    breakeven=True — прибыль уже в размере стопа: SL = вход, TP = 2R.
    """
    if breakeven:
        sl = entry
        tp = (entry - TP_R_AFTER_BE * points if short
              else entry + TP_R_AFTER_BE * points)
    else:
        sl = entry + points if short else entry - points
        tp = entry - TP_R * points if short else entry + TP_R * points
    return sl, tp


def tick_size(asset: dict | None) -> float:
    """Шаг цены: min_step * 10^-decimals (Si: 1, BR: 0.01, CNRU: 0.2)."""
    a = asset or {}
    dec = a.get("decimals")
    try:
        step = float(str(a.get("min_step") or "0").replace(",", "."))
        decimals = 2 if dec in (None, "") else int(float(str(dec)))
    except (TypeError, ValueError):
        return 0.01
    if step <= 0:
        return 0.01
    return step / (10 ** decimals)


def align(price: float, tick: float) -> float:
    """Округление цены до шага бумаги."""
    return round(round(price / tick) * tick, 6)
