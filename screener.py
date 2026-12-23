#!/usr/bin/env python3
"""Скринер «in play» по всему рынку MOEX (TQBR) + торговый план.

Данные:
  * MOEX ISS (публичный, без токена) — все акции TQBR, дневная история;
  * Finam Trade API — реальные bid/ask и стакан по финалистам.

Что считается для каждой бумаги:
  RVOL        — сегодняшний оборот с поправкой на время сессии / средний дневной;
  range_exp   — сегодняшний диапазон (H-L)/close к среднему за 14 дней;
  ATR%        — средний дневной диапазон, % (риск на единицу цены);
  gap         — гэп на открытии, %;
  pos_in_rng  — где цена в дневном диапазоне (0 — low, 1 — high);
  trend       — цена выше/ниже средней за 10 сессий.

Сделочный план (long, а также зеркальный short-список «in play short»):
  long:  вход = пробой дневного максимума +0.1*ATR (breakout) либо текущая
         цена (pullback / bounce — отскок от плотности);
         стоп = вход − 1.2*ATR (не выше дневного минимума);
         цель = вход + 2.5*ATR;
  short: breakdown — пробой дневного минимума −0.1*ATR; pullback — возврат
         к SMA на падении; bounce — отбой от плотности асков (сопротивления);
         стоп = вход + 1.2*ATR (не ниже дневного максимума), цель = вход − 2.5*ATR;
  размер = риск 0.5% equity / |вход − стоп|, кратно лоту и в пределах кэша.

Комиссия Finam (проверено по брокерскому отчёту): 0,065%/сторона
(0,035% брокер + 0,03% урегулирование) + ~0,01% биржевой сбор ≈ **0,075%/сторона**,
0,15% на круг. Кандидаты с целью меньше 1,5-кратной стоимости круга отбрасываются.

Сетап «bounce» (отскок от плотности): pullback-в зоне (цена у SMA*0,99,
позиция в дневном диапазоне) + плотный бид-уровень в стакане T-Invest
(объём в пределах ±20% от цены >= 25% от общего объёма бидов) — вход по
текущей цене (отскок), стоп/цель как у pullback.
"""
from __future__ import annotations

import json
import math
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ISS = "https://iss.moex.com/iss"
MSK = ZoneInfo("Europe/Moscow")
SESSION_START = (7, 15)  # окно торговли с утренней сессии MOEX
SESSION_END = (18, 40)

DEFAULTS: dict = {
    "min_turnover_rub": 20_000_000,   # ликвидность: не меньше 20 млн ₽ за день
    "min_trades": 500,
    "min_price": 1.0,
    "min_atr_pct": 0.8,               # иначе цель не отбивает комиссию
    "risk_pct": 0.5,                  # риск на сделку, % equity
    "commission_pct": 0.075,           # за сторону (проверено по отчёту Finam)
    # 23.12.2026 по отчёту об убытках: pullback WR 12–14%, bounce 20% — отключены.
    "allow_pullback": False,
    "allow_bounce": False,
    # Фильтр окупаемости: ход до цели ≥ 4× (комиссия туда-обратно + спред).
    "cost_multiplier": 4.0,
    "spread_pct_default": 0.2,        # если в строке ISS нет bid/offer
    # Мелкие позиции (нижний квартиль 25%) дали −1939 ₽ при WR 13%.
    # 2000 ₽ по одной стороне ≈ 4000 ₽ оборота туда-обратно и ~7% equity 29 тыс.
    # (порог 8–10 тыс. ₽ по позиции при лимите 10% заблокировал бы все входы).
    "min_position_value_rub": 2000.0,
}


CONFIG_FILE = Path(__file__).resolve().with_name("trade_config.json")


def load_screener_config(config_path: Path | str | None = None) -> dict:
    """Настройки секции screener из trade_config.json (без служебных _note)."""
    path = Path(config_path) if config_path else CONFIG_FILE
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    block = cfg.get("screener") or {}
    if not isinstance(block, dict):
        return {}
    return {k: v for k, v in block.items() if not str(k).startswith("_") and k in DEFAULTS}


def load_pins(config_path: Path | str | None = None, today: date | None = None) -> set[str]:
    """Тикеры, вручную добавленные в in play до даты until (включительно).

    Блок trade_config.json: {"in_play": {"pinned": [{"ticker": "YDEX",
    "until": "2026-12-20"}]}}. Просроченные записи игнорируются.
    """
    path = Path(config_path) if config_path else CONFIG_FILE
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    items = (cfg.get("in_play") or {}).get("pinned") or []
    today = today or date.today()
    pins: set[str] = set()
    for item in items:
        ticker = str(item.get("ticker") or "").upper().strip()
        if not ticker:
            continue
        until = item.get("until")
        if until:
            try:
                if date.fromisoformat(str(until)) < today:
                    continue
            except ValueError:
                pass
        pins.add(ticker)
    return pins


def _get(url: str, timeout: float = 20.0, retries: int = 3) -> dict:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "realTrade/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last = exc
    raise RuntimeError(f"MOEX ISS недоступен: {last}")


def _iss(path: str, timeout: float = 20.0, retries: int = 3, **params: str) -> dict:
    query = {"iss.meta": "off", **params}
    return _get(f"{ISS}{path}?{urllib.parse.urlencode(query)}",
                timeout=timeout, retries=retries)


def _block(doc: dict, name: str) -> list[dict]:
    block = doc.get(name) or {}
    cols = block.get("columns") or []
    return [dict(zip(cols, row)) for row in block.get("data") or []]


def _f(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


# -- market data -------------------------------------------------------------
def fetch_board(board: str = "TQBR") -> list[dict]:
    """Все бумаги режима + текущие рыночные данные (один запрос)."""
    doc = _iss(
        f"/engines/stock/markets/shares/boards/{board}/securities.json",
        **{"iss.only": "securities,marketdata"},
    )
    securities = {row["SECID"]: row for row in _block(doc, "securities")}
    merged: list[dict] = []
    for md in _block(doc, "marketdata"):
        sec = securities.get(md["SECID"])
        if sec:
            merged.append({**sec, **md})
    return merged


def fetch_history(
    days: int = 14, board: str = "TQBR", tickers: list[str] | None = None,
    timeout: float = 20.0, retries: int = 3,
) -> dict[str, list[dict]]:
    """Дневная история по бумагам режима за период.

    Биржевой эндпоинт board/securities.json историю за диапазон не отдаёт —
    только последнюю сессию, по 100 строк на страницу. Поэтому историю берём
    по каждой бумаге отдельно; вызывающий код передаёт уже отфильтрованный
    по ликвидности список, чтобы не делать сотни запросов.
    """
    from concurrent.futures import ThreadPoolExecutor

    till = date.today()
    frm = till - timedelta(days=days * 2 + 4)
    if tickers is None:
        tickers = [row["SECID"] for row in fetch_board(board)]
    tickers = list(dict.fromkeys(tickers))

    def one(secid: str) -> tuple[str, list[dict]]:
        doc = _iss(
            f"/history/engines/stock/markets/shares/boards/{board}/securities/{secid}.json",
            timeout=timeout, retries=retries,
            **{"iss.only": "history", "from": frm.isoformat(), "till": till.isoformat()},
        )
        rows = _block(doc, "history")
        rows.sort(key=lambda r: r["TRADEDATE"])
        return secid, rows

    out: dict[str, list[dict]] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for secid, rows in pool.map(one, tickers):
            if rows:
                out[secid] = rows
    return out


def day_stats(rows: list[dict], lookback: int = 14) -> dict:
    """Средний оборот, ATR% и тренд по дневной истории (без сегодняшнего дня)."""
    rows = rows[-lookback:]
    turnovers = [v for v in (_f(r.get("VALUE")) for r in rows) if v and v > 0]
    ranges: list[float] = []
    closes: list[float] = []
    for idx, row in enumerate(rows):
        high, low = _f(row.get("HIGH")), _f(row.get("LOW"))
        close = _f(row.get("CLOSE")) or _f(row.get("LEGALCLOSEPRICE"))
        if not close:
            continue
        closes.append(close)
        if high and low and close:
            ranges.append((high - low) / close * 100)
    avg_turnover = sum(turnovers) / len(turnovers) if turnovers else 0.0
    atr_pct = sum(ranges) / len(ranges) if ranges else 0.0
    sma = sum(closes) / len(closes) if closes else 0.0
    return {
        "avg_turnover": avg_turnover,
        "atr_pct": atr_pct,
        "sma": sma,
        "sessions": len(rows),
    }


def session_fraction(now: datetime | None = None) -> float:
    """Доля торгового окна (07:15–18:40 MSK), прошедшая к моменту now."""
    now = (now or datetime.now(MSK)).astimezone(MSK)
    start = now.replace(hour=SESSION_START[0], minute=SESSION_START[1], second=0, microsecond=0)
    end = now.replace(hour=SESSION_END[0], minute=SESSION_END[1], second=0, microsecond=0)
    if now <= start:
        return 0.05
    if now >= end:
        return 1.0
    total = (end - start).total_seconds()
    return max(0.05, min(1.0, (now - start).total_seconds() / total))


def pos_in_range(low: float | None, high: float | None, last: float | None) -> float | None:
    if low is None or high is None or last is None or high <= low:
        return None
    return max(0.0, min(1.0, (last - low) / (high - low)))


# -- scoring -----------------------------------------------------------------
def day_change_pct(row: dict) -> float:
    """Изменение к предыдущему закрытию, % (LASTCHANGEPRCNT в ISS — к прошлой сделке)."""
    chg = _f(row.get("LASTTOPREVPRICE"))
    if chg is not None:
        return chg
    last = _f(row.get("LAST"))
    prev = _f(row.get("PREVPRICE"))
    if last and prev:
        return (last / prev - 1) * 100
    return 0.0


def score_candidate(row: dict, stats: dict, elapsed: float, direction: int = 1) -> float:
    """0..100: чем выше, тем сильнее «в игре» бумага."""
    turnover = _f(row.get("VALTODAY_RUR")) or _f(row.get("VALTODAY")) or 0.0
    avg = stats.get("avg_turnover") or 0.0
    rvol = (turnover / elapsed) / avg if avg > 0 and elapsed > 0 else 1.0

    high, low = _f(row.get("HIGH")), _f(row.get("LOW"))
    close = _f(row.get("LAST"))
    today_range = ((high - low) / close * 100) if high and low and close else 0.0
    atr = stats.get("atr_pct") or 0.0
    range_exp = today_range / atr if atr > 0 else 1.0

    chg = day_change_pct(row)
    pir = pos_in_range(low, high, close)
    pos = 0.5 if pir is None else (pir if direction > 0 else 1 - pir)

    score = 0.0
    score += min(max(rvol, 0.0) / 3.0, 1.0) * 35
    score += min(max(range_exp, 0.0) / 2.5, 1.0) * 20
    score += min(abs(chg) / 5.0, 1.0) * 20
    score += pos * 15
    score += min(turnover / 1_000_000_000, 1.0) * 10
    return round(min(score, 100.0), 1)


def classify(row: dict, stats: dict, density: bool = False) -> str:
    """Тип сетапа long: breakout / pullback / bounce (отскок от плотности) / breakdown / range."""
    chg = day_change_pct(row)
    pir = pos_in_range(_f(row.get("LOW")), _f(row.get("HIGH")), _f(row.get("LAST")))
    sma = stats.get("sma") or 0.0
    last = _f(row.get("LAST")) or 0.0
    if pir is None:
        return "range"
    if chg > 0 and last >= sma and pir >= 0.7:
        return "breakout"
    if chg > 0 and last >= sma * 0.99:
        if density:
            return "bounce"
        return "pullback"
    if chg < 0 and last <= sma and pir <= 0.3:
        return "breakdown"
    return "range"


def size_position(entry: float, stop: float, equity: float, risk_pct: float, lotsize: int, cash: float) -> int:
    """Целые лоты: риск ≤ risk_pct equity и стоимость ≤ 95% кэша."""
    risk_per_share = entry - stop
    if risk_per_share <= 0 or entry <= 0:
        return 0
    by_risk = (equity * risk_pct / 100) / risk_per_share
    by_cash = (cash * 0.95) / (entry * max(lotsize, 1))
    lots = int(min(by_risk // max(lotsize, 1), by_cash))
    return max(lots, 0)


def _pullback_density(row: dict, stats: dict) -> float | None:
    """Pullback-в зоне плотности: отскок от плотности возможен.

    Условия: день вырос (chg > 0), цена в зоне поддержки (last >= SMA*0,99),
    позиция в дневном диапазоне (pir < 0,6) — и в стакане T-Invest бид-уровень
    в пределах ±20% от цены содержит >= 25% от общего объёма бидов (плотность).

    Возвращает уровень плотности (цена бида-уровня) или None, если плотности нет.
    """
    chg = day_change_pct(row)
    if chg <= 0:
        return None
    last = _f(row.get("LAST")) or 0.0
    sma = stats.get("sma") or 0.0
    if last <= 0 or sma <= 0 or last < sma * 0.99:
        return None
    pir = pos_in_range(_f(row.get("LOW")), _f(row.get("HIGH")), last)
    if pir is None or pir > 0.6:
        return None
    ticker = str(row.get("SECID") or "")
    if not ticker:
        return None
    try:
        from marketdata import orderbook

        ob = orderbook(ticker, depth=10)
    except Exception:  # noqa: BLE001 - без стакана плотность не подтверждается
        return None
    if not ob:
        return None
    bids = ob.get("bids") or []
    if not bids:
        return None
    zone = max(0.05, last * DENSITY_ZONE_FRAC)
    near = [b for b in bids if abs(float(b.get("price") or 0) - last) <= zone]
    if not near:
        return None
    total = sum(float(b.get("quantity") or 0) for b in bids)
    zone_vol = sum(float(b.get("quantity") or 0) for b in near)
    if total <= 0 or zone_vol < total * 0.25:
        return None
    support = max((float(b.get("price") or 0) for b in near if float(b.get("price") or 0) <= last), default=None)
    return support


BOUNCE_ENTRY_FRAC = 0.0005  # вход «bounce» — на ~0.05% (пара пунктов) выше плотности
BOUNCE_STOP_FRAC = 0.002    # стоп — на 0.2% НИЖЕ плотности, чтобы не срабатывал о неё
BOUNCE_MIN_RISK_ATR = 0.8   # стоп не ближе 0.8 ATR (отчёт: тесный стоп 0.3 ATR давал 20% WR)
DENSITY_ZONE_FRAC = 0.002   # «плотность у цены» — ±0.2% (было ±20% — опечатка)


def is_fund(row: dict) -> bool:
    """Фонд (БПИФ/ETF): MOEX SECTYPE='J' либо явная пометка в названии."""
    if str(row.get("SECTYPE") or "").upper() == "J":
        return True
    name = f"{row.get('SHORTNAME') or ''} {row.get('SECNAME') or ''}".upper()
    return "ETF" in name or "БПИФ" in name or "ПИФ" in name


def _plan_cost_check(row: dict, entry: float, target: float, lots: int,
                     lotsize: int, direction: int, cfg: dict) -> dict:
    """Окупаемость: ожидаемый ход до цели ≥ 4× (комиссия туда-обратно + спред)
    и стоимость позиции не меньше min_position_value_rub (отсечь мелкие лоты)."""
    units = max(lots, 0) * max(lotsize, 1)
    value_rub = entry * units
    expected_rub = abs(target - entry) * units
    bid = _f(row.get("BID"))
    ask = _f(row.get("OFFER"))
    if bid and ask and ask > bid > 0 and entry > 0:
        spread_pct = (ask - bid) / entry * 100
    else:
        spread_pct = float(cfg.get("spread_pct_default", 0.2))
    cost_pct = float(cfg["commission_pct"]) * 2 + max(spread_pct, 0.0)
    cost_rub = value_rub * cost_pct / 100
    mult = float(cfg.get("cost_multiplier", 4.0))
    min_value = float(cfg.get("min_position_value_rub", 0.0) or 0.0)
    payback_ok = expected_rub > 0 and expected_rub >= mult * cost_rub
    min_value_ok = value_rub >= min_value
    return {
        "value_rub": round(value_rub, 2),
        "profit_to_target_rub": round(expected_rub, 2),
        "roundtrip_cost_rub": round(cost_rub, 2),
        "roundtrip_cost_pct": round(cost_pct, 3),
        "spread_pct_est": round(spread_pct, 3),
        "payback_ok": bool(payback_ok),
        "min_value_ok": bool(min_value_ok),
        "cost_ok": bool(lots > 0 and payback_ok and min_value_ok),
    }


def trade_plan(row: dict, stats: dict, equity: float, cash: float, cfg: dict[str, float] | None = None, setup: str | None = None, density: float | None = None) -> dict:
    cfg = {**DEFAULTS, **load_screener_config(), **(cfg or {})}
    last = _f(row.get("LAST")) or 0.0
    high, low = _f(row.get("HIGH")), _f(row.get("LOW"))
    atr_pct = stats.get("atr_pct") or 0.0
    atr = last * atr_pct / 100 if last else 0.0
    lotsize = int(_f(row.get("LOTSIZE"), 1) or 1)
    setup = setup or classify(row, stats)

    if setup == "breakout" and high:
        entry = high + 0.1 * atr
        stop = entry - 1.2 * atr
    elif setup == "bounce" and density is not None:
        # отскок от плотности: вход чуть выше уровня, стоп — под ним,
        # с запасом не меньше 0.3 ATR (иначе риск почти нулевой)
        entry = float(density) * (1.0 + BOUNCE_ENTRY_FRAC)
        risk = max(entry * BOUNCE_STOP_FRAC, BOUNCE_MIN_RISK_ATR * atr)
        stop = entry - risk
    else:
        entry = last
        stop = entry - 1.2 * atr
    if setup != "bounce" and low:
        stop = min(stop, low - 0.05 * atr)
    target = entry + 2.5 * atr
    lots = size_position(entry, stop, equity, cfg["risk_pct"], lotsize, cash)
    move_pct = (target - entry) / entry * 100 if entry else 0.0
    rr = (target - entry) / (entry - stop) if entry > stop else 0.0
    cost = _plan_cost_check(row, entry, target, lots, lotsize, 1, cfg)
    return {
        "setup": setup,
        "entry": round(entry, 4),
        "stop": round(stop, 4),
        "target": round(target, 4),
        "rr": round(rr, 2),
        "move_pct": round(move_pct, 2),
        "lots": lots,
        "shares": lots * lotsize,
        "cost_rub": cost["value_rub"],
        **cost,
        "risk_rub": round((entry - stop) * lots * lotsize, 2),
        "atr_pct": round(atr_pct, 2),
        "trigger_pct": round((entry / last - 1) * 100, 2) if last else 0.0,
    }


# -- short (зеркальный список «in play short») --------------------------------
SHORT_ENTRY_FRAC = 0.0005   # вход «bounce short» — на ~0.05% НИЖЕ плотности асков
SHORT_STOP_FRAC = 0.002     # стоп — на 0.2% ВЫШЕ плотности
SHORT_MIN_RISK_ATR = 0.8    # стоп не ближе 0.8 ATR (зеркально long)


def classify_short(row: dict, stats: dict, density: bool = False) -> str:
    """Тип сетапа short: breakdown / pullback / bounce (отбой от сопротивления) / range."""
    chg = day_change_pct(row)
    pir = pos_in_range(_f(row.get("LOW")), _f(row.get("HIGH")), _f(row.get("LAST")))
    sma = stats.get("sma") or 0.0
    last = _f(row.get("LAST")) or 0.0
    if pir is None:
        return "range"
    if chg < 0 and last <= sma and pir <= 0.3:
        return "breakdown"
    if chg < 0 and last <= sma * 1.01:
        if density:
            return "bounce"
        return "pullback"
    return "range"


def size_short_position(entry: float, stop: float, equity: float, risk_pct: float, lotsize: int, cash: float) -> int:
    """Целые лоты для шорта: риск ≤ risk_pct equity и стоимость ≤ 95% кэша."""
    risk_per_share = stop - entry
    if risk_per_share <= 0 or entry <= 0:
        return 0
    by_risk = (equity * risk_pct / 100) / risk_per_share
    by_cash = (cash * 0.95) / (entry * max(lotsize, 1))
    lots = int(min(by_risk // max(lotsize, 1), by_cash))
    return max(lots, 0)


def _rally_density(row: dict, stats: dict) -> float | None:
    """Отбой от сопротивления: в стакане плотный аск над ценой.

    Зеркало _pullback_density: день падает (chg < 0), цена в верхней части
    диапазона (pir >= 0.4) у SMA, и в стакане T-Invest аск-уровень в пределах
    ±0.2% от цены содержит >= 25% от общего объёма асков.
    """
    chg = day_change_pct(row)
    if chg >= 0:
        return None
    last = _f(row.get("LAST")) or 0.0
    sma = stats.get("sma") or 0.0
    if last <= 0 or sma <= 0 or last > sma * 1.01:
        return None
    pir = pos_in_range(_f(row.get("LOW")), _f(row.get("HIGH")), last)
    if pir is None or pir < 0.4:
        return None
    ticker = str(row.get("SECID") or "")
    if not ticker:
        return None
    try:
        from marketdata import orderbook

        ob = orderbook(ticker, depth=10)
    except Exception:  # noqa: BLE001 - без стакана плотность не подтверждается
        return None
    if not ob:
        return None
    asks = ob.get("asks") or []
    if not asks:
        return None
    zone = max(0.05, last * DENSITY_ZONE_FRAC)
    near = [a for a in asks if abs(float(a.get("price") or 0) - last) <= zone]
    if not near:
        return None
    total = sum(float(a.get("quantity") or 0) for a in asks)
    zone_vol = sum(float(a.get("quantity") or 0) for a in near)
    if total <= 0 or zone_vol < total * 0.25:
        return None
    return min((float(a.get("price") or 0) for a in near if float(a.get("price") or 0) >= last), default=None)


def short_plan(row: dict, stats: dict, equity: float, cash: float, cfg: dict[str, float] | None = None,
               setup: str | None = None, density: float | None = None) -> dict:
    """Зеркальный план шорта: стоп сверху, цель снизу."""
    cfg = {**DEFAULTS, **load_screener_config(), **(cfg or {})}
    last = _f(row.get("LAST")) or 0.0
    high, low = _f(row.get("HIGH")), _f(row.get("LOW"))
    atr_pct = stats.get("atr_pct") or 0.0
    atr = last * atr_pct / 100 if last else 0.0
    lotsize = int(_f(row.get("LOTSIZE"), 1) or 1)
    setup = setup or classify_short(row, stats)

    if setup == "breakdown" and low:
        entry = low - 0.1 * atr
        stop = entry + 1.2 * atr
    elif setup == "bounce" and density is not None:
        entry = float(density) * (1.0 - SHORT_ENTRY_FRAC)
        risk = max(entry * SHORT_STOP_FRAC, SHORT_MIN_RISK_ATR * atr)
        stop = entry + risk
    else:
        entry = last
        stop = entry + 1.2 * atr
    if setup != "bounce" and high:
        stop = max(stop, high + 0.05 * atr)
    target = entry - 2.5 * atr
    lots = size_short_position(entry, stop, equity, cfg["risk_pct"], lotsize, cash)
    move_pct = (entry - target) / entry * 100 if entry else 0.0
    rr = (entry - target) / (stop - entry) if stop > entry else 0.0
    cost = _plan_cost_check(row, entry, target, lots, lotsize, -1, cfg)
    return {
        "setup": setup,
        "direction": -1,
        "entry": round(entry, 4),
        "stop": round(stop, 4),
        "target": round(target, 4),
        "rr": round(rr, 2),
        "move_pct": round(move_pct, 2),
        "lots": lots,
        "shares": lots * lotsize,
        "cost_rub": cost["value_rub"],
        **cost,
        "risk_rub": round((stop - entry) * lots * lotsize, 2),
        "atr_pct": round(atr_pct, 2),
        "trigger_pct": round((entry / last - 1) * 100, 2) if last else 0.0,
    }


# -- screening ---------------------------------------------------------------
def screen(
    *,
    equity: float = 0.0,
    cash: float = 0.0,
    top: int = 6,
    board: str = "TQBR",
    cfg: dict[str, float] | None = None,
    now: datetime | None = None,
    universe: list[dict] | None = None,
    history: dict[str, list[dict]] | None = None,
    pin: set[str] | None = None,
) -> dict:
    cfg = {**DEFAULTS, **load_screener_config(), **(cfg or {})}
    now = now or datetime.now(MSK)
    elapsed = session_fraction(now)
    rows = universe if universe is not None else fetch_board(board)
    if history is None:
        # История — отдельный запрос на бумагу: сначала отсекаем неликвид,
        # иначе на весь TQBR уходит больше 500 запросов к ISS.
        liquid: list[str] = []
        for row in rows:
            if row.get("TRADINGSTATUS") not in (None, "T"):
                continue
            last = _f(row.get("LAST"))
            if last is None or last < cfg["min_price"]:
                continue
            turnover = _f(row.get("VALTODAY_RUR")) or _f(row.get("VALTODAY")) or 0.0
            if turnover < cfg["min_turnover_rub"]:
                continue
            if (_f(row.get("NUMTRADES"), 0) or 0) < cfg["min_trades"]:
                continue
            liquid.append(row["SECID"])
        hist = fetch_history(board=board, tickers=liquid)
    else:
        hist = history

    advancers = decliners = 0
    up2 = down2 = 0
    total_turnover = 0.0
    candidates: list[dict] = []
    short_candidates: list[dict] = []
    weak: list[dict] = []

    for row in rows:
        chg = day_change_pct(row)
        turnover = _f(row.get("VALTODAY_RUR")) or _f(row.get("VALTODAY")) or 0.0
        total_turnover += turnover
        if chg > 0:
            advancers += 1
        elif chg < 0:
            decliners += 1
        if chg >= 2:
            up2 += 1
        elif chg <= -2:
            down2 += 1

        if row.get("TRADINGSTATUS") not in (None, "T"):
            continue
        last = _f(row.get("LAST"))
        if last is None or last < cfg["min_price"]:
            continue
        if turnover < cfg["min_turnover_rub"]:
            continue
        if (_f(row.get("NUMTRADES"), 0) or 0) < cfg["min_trades"]:
            continue
        stats = day_stats(hist.get(row["SECID"], []))
        if stats["atr_pct"] < cfg["min_atr_pct"]:
            continue

        direction = 1 if chg >= 0 else -1
        score = score_candidate(row, stats, elapsed, direction)
        setup = classify(row, stats)
        density_level = None
        if setup == "pullback":
            if not cfg.get("allow_pullback", False):
                setup = None  # pullback отключён: WR 12–14%
            else:
                density_level = _pullback_density(row, stats)
                if density_level is not None:
                    setup = "bounce" if cfg.get("allow_bounce", False) else "pullback"
        elif setup == "bounce" and not cfg.get("allow_bounce", False):
            setup = None
        plan = trade_plan(row, stats, equity, cash, cfg, setup=setup, density=density_level) if setup else None
        if plan is not None and not plan["cost_ok"]:
            plan = None

        # Зеркальный short-список: только падающие бумаги, стоп сверху, цель снизу.
        if chg < 0:
            short_setup = classify_short(row, stats)
            short_density = None
            if short_setup == "pullback":
                if not cfg.get("allow_pullback", False):
                    short_setup = "range"
                else:
                    short_density = _rally_density(row, stats)
                    if short_density is not None and cfg.get("allow_bounce", False):
                        short_setup = "bounce"
            elif short_setup == "bounce" and not cfg.get("allow_bounce", False):
                short_setup = "range"
            if short_setup != "range":
                s_plan = short_plan(row, stats, equity, cash, cfg, setup=short_setup, density=short_density)
                if s_plan["cost_ok"]:
                    short_candidates.append(
                        {
                            "ticker": row["SECID"],
                            "name": row.get("SHORTNAME") or row["SECID"],
                            "last": last,
                            "chg": round(chg, 2),
                            "turnover": turnover,
                            "rvol": round(((turnover / elapsed) / stats["avg_turnover"]) if stats["avg_turnover"] else 1.0, 2),
                            "atr_pct": round(stats["atr_pct"], 2),
                            "gap": round(((_f(row.get("OPEN"), last) or last) / (_f(row.get("PREVPRICE"), last) or last) - 1) * 100, 2),
                            "pir": pos_in_range(_f(row.get("LOW")), _f(row.get("HIGH")), last),
                            "score": score,
                            "bid": _f(row.get("BID")),
                            "ask": _f(row.get("OFFER")),
                            "lotsize": int(_f(row.get("LOTSIZE"), 1) or 1),
                            "is_fund": is_fund(row),
                            "direction": -1,
                            "plan": s_plan,
                        }
                    )

        if plan is None:
            continue  # сетап отключён (pullback/bounce) или не прошёл фильтр окупаемости
        if plan["setup"] == "breakdown":
            weak.append(
                {
                    "ticker": row["SECID"],
                    "name": row.get("SHORTNAME") or row["SECID"],
                    "last": last,
                    "chg": round(chg, 2),
                    "rvol": round(((turnover / elapsed) / stats["avg_turnover"]) if stats["avg_turnover"] else 1.0, 2),
                    "score": score,
                }
            )
            continue
        if chg < 0:
            continue  # падающие бумаги — в short-списке, не в long
        if plan["setup"] == "range" and abs(chg) < 0.5:
            continue
        candidates.append(
            {
                "ticker": row["SECID"],
                "name": row.get("SHORTNAME") or row["SECID"],
                "last": last,
                "chg": round(chg, 2),
                "turnover": turnover,
                "rvol": round(((turnover / elapsed) / stats["avg_turnover"]) if stats["avg_turnover"] else 1.0, 2),
                "atr_pct": round(stats["atr_pct"], 2),
                "gap": round(((_f(row.get("OPEN"), last) or last) / (_f(row.get("PREVPRICE"), last) or last) - 1) * 100, 2),
                "pir": pos_in_range(_f(row.get("LOW")), _f(row.get("HIGH")), last),
                "score": score,
                "bid": _f(row.get("BID")),
                "ask": _f(row.get("OFFER")),
                "lotsize": int(_f(row.get("LOTSIZE"), 1) or 1),
                "is_fund": is_fund(row),
                "plan": plan,
            }
        )

    candidates.sort(key=lambda c: c["score"], reverse=True)
    short_candidates.sort(key=lambda c: c["score"], reverse=True)
    weak.sort(key=lambda c: c["score"], reverse=True)
    # Ручные «in play» на неделю: не вытесняются из top по score.
    pins = {p.upper() for p in (pin or set())}
    found = {c["ticker"] for c in candidates}
    selected = candidates[:top]
    chosen = {c["ticker"] for c in selected}
    for cand in candidates:
        if cand["ticker"] in pins and cand["ticker"] not in chosen:
            selected.append(cand)
            chosen.add(cand["ticker"])
    for cand in selected:
        if cand["ticker"] in pins:
            cand["pinned"] = True
    return {
        "generated_at": now.strftime("%Y-%m-%d %H:%M MSK"),
        "elapsed": round(elapsed, 2),
        "market": {
            "advancers": advancers,
            "decliners": decliners,
            "up2": up2,
            "down2": down2,
            "turnover_rub": total_turnover,
            "breadth": round(advancers / (advancers + decliners) * 100, 1) if advancers + decliners else 0.0,
        },
        "candidates": selected,
        "short_candidates": short_candidates[: max(1, min(4, top))],
        "pinned": sorted(pins),
        "pin_missing": sorted(pins - found),
        "weak": weak[:5],
        "universe": len(rows),
    }


def render_markdown(result: dict) -> str:
    m = result["market"]
    lines = [
        f"## Анализ рынка {result['generated_at']}",
        "",
        f"Ширина рынка: {m['breadth']}% растут ({m['advancers']}↑ / {m['decliners']}↓), "
        f"сильных +2%: {m['up2']}, −2%: {m['down2']}; оборот TQBR {m['turnover_rub'] / 1e9:.1f} млрд ₽",
        "",
    ]
    if not result["candidates"]:
        lines.append("Кандидатов, проходящих фильтры (ликвидность + ATR + комиссия), нет.")
        return "\n".join(lines) + "\n"

    lines.append("| # | Тикер | Сетап | Цена | Δдень | RVOL | ATR% | Вход | Стоп | Цель | R:R | Лоты |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for i, c in enumerate(result["candidates"], 1):
        p = c["plan"]
        lines.append(
            f"| {i} | {c['ticker']}{' 📌' if c.get('pinned') else ''} | {p['setup']} | {c['last']:.4g} | {c['chg']:+.2f}% | "
            f"{c['rvol']:.1f}× | {c['atr_pct']:.1f} | {p['entry']:.4g} | {p['stop']:.4g} | "
            f"{p['target']:.4g} | {p['rr']:.1f} | {p['lots']} |"
        )
    if result.get("pin_missing"):
        lines.append("")
        lines.append("📌 не прошли фильтры и не попали в in play: " + ", ".join(result["pin_missing"]))
    shorts = result.get("short_candidates") or []
    if shorts:
        lines += [
            "",
            "### In play short (шорт)",
            "",
            "| # | Тикер | Сетап | Цена | Δдень | RVOL | ATR% | Вход | Стоп | Цель | R:R | Лоты |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for i, c in enumerate(shorts, 1):
            p = c["plan"]
            lines.append(
                f"| {i} | {c['ticker']} | {p['setup']} | {c['last']:.4g} | {c['chg']:+.2f}% | "
                f"{c['rvol']:.1f}× | {c['atr_pct']:.1f} | {p['entry']:.4g} | {p['stop']:.4g} | "
                f"{p['target']:.4g} | {p['rr']:.1f} | {p['lots']} |"
            )
        lines += [
            "",
            "Шорт: вход — пробой дневного минимума −0.1 ATR (breakdown), возврат к SMA "
            "(pullback) или отбой от плотности асков (bounce); стоп +1.2 ATR сверху, цель −2.5 ATR.",
        ]
    if result.get("weak"):
        lines.append("")
        lines.append(
            "Под давлением (не лонг): "
            + ", ".join(f"{w['ticker']} {w['chg']:+.1f}%" for w in result["weak"])
        )
    lines += [
        "",
        "Вход — пробой дневного максимума +0.1 ATR (breakout) или текущая цена (pullback / bounce — отскок от плотности). "
        "Стоп 1.2 ATR, цель 2.5 ATR. Риск 0.5% equity на сделку; комиссия 0.3%/сторона уже учтена в фильтре.",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Скринер in play (MOEX TQBR)")
    parser.add_argument("--top", type=int, default=6)
    parser.add_argument("--min-turnover", type=float, default=DEFAULTS["min_turnover_rub"])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    cfg = {"min_turnover_rub": args.min_turnover}
    result = screen(top=args.top, cfg=cfg)
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render_markdown(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
