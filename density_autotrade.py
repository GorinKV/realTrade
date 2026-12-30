#!/usr/bin/env python3
"""Автоторговля сетапом плотностей стакана (заменяет breakout/breakdown).

Правило владельца (старт 28.12.2026):
  * только акции TQBR, симметрично лонг/шорт;
  * плотность — самая крупная плотность стакана + соседние уровни, каждый
    >= 50% объёма самой крупной; цепочка обрывается на первом соседнем уровне
    < 50% или пустом (пропущенном шаге цены);
  * вход — лимитная заявка на 1 минимальный шаг перед кластером; если перед
    кластером есть малая плотность — на 2 минимальных шага;
  * стоп — сразу за дальним краем кластера, без буфера (на 1 шаг за край);
  * тейк — +22 минимальных шага от входа (для шорта −22);
  * специальный трейлинг только этого сетапа: при проходе +8 шагов и больше
    SL в безубыток, TP сдвигается с +22 на +28 шагов; дальше не трейлим;
  * отбор лучших плотностей по всему рынку с учётом абсолютного объёма,
    относительного объёма, ATR по 10-минутным свечам MOEX ISS и контекста
    минимум H1–D1;
  * одновременно до 12 заявок по 10% депозита (120% депозита для сетапа);
  * заявка проверяется раз в минуту по стакану T-Invest: плотность ушла —
    заявка снимается.

Данные: T-Invest (стакан/плотности), MOEX ISS (доска, свечи, торговый день),
Finam (проверка условий, исполнение, SL/TP). Все действия пишутся в
trades_journal.jsonl и density_state.json.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import futures_rules
import market_filters
import marketdata
import pretrade
import screener
from finam_client import FinamClient, norm_symbol, num
from pretrade import load_config, preflight, preflight_sltp

MSK = ZoneInfo("Europe/Moscow")
JOURNAL = Path(__file__).with_name("trades_journal.jsonl")
STATE_FILE = Path(__file__).with_name("density_state.json")
CACHE_FILE = Path(__file__).with_name("density_market_cache.json")
UNIVERSE_CACHE_FILE = Path(__file__).with_name("density_universe_cache.json")
SCAN_FILE = Path(__file__).with_name("density_scan_latest.json")
SL_LIMIT_SLIPPAGE_FRAC = 0.05

DEFAULTS: dict = {
    "enabled": True,
    "market": "TQBR",
    "size_pct_of_equity": 10.0,
    "max_orders_active": 12,
    "max_total_exposure_pct": 120.0,
    "max_new_per_scan": 12,
    "min_score": 35.0,
    # Вселенная: ликвидные акции TQBR (средний дневной оборот / сегодняшний).
    "min_avg_turnover_rub": 5_000_000.0,
    "min_today_turnover_rub": 1_000_000.0,
    "universe_top_n": 150,
    "min_price": 1.0,
    "use_universe_history_cache": True,
    # Кластер плотности.
    "density_chain_ratio": 0.5,
    "min_density_ratio": 5.0,
    "full_density_ratio": 15.0,
    "min_cluster_value_rub": 1_000_000.0,
    "full_cluster_value_rub": 5_000_000.0,
    "min_cluster_levels": 1,
    # Одиночные плотности приоритетнее цепочек из нескольких уровней.
    "prefer_single_levels": True,
    "single_level_bonus_pct": 10.0,
    "small_density_ratio": 5.0,
    # Глубина стакана и зона поиска плотности в шагах цены от last.
    "orderbook_depth": 40,
    "density_min_distance_ticks": 5,
    "density_max_distance_ticks": 35,
    "entry_offset_ticks": 1,
    "small_density_offset_ticks": 2,
    "stop_offset_ticks": 1,
    # Ориентир правила — 4–5 шагов, но для узкого кластера 1–2 уровня
    # допускаются 2–3 шага: стоп идёт сразу за дальним краем кластера.
    # 0 — без принудительного минимума.
    "min_stop_ticks": 0,
    "take_ticks": 22,
    "trail_trigger_ticks": 8,
    "trail_tp_ticks": 28,
    # Проверка плотности у активной заявки.
    "density_gone_ratio": 0.5,
    "reentry_cooldown_min": 10,
    # Пауза после стопа (идея 2 владельца 29.12.2026): 30 минут по тикеру.
    "pause_after_stop_min": 30.0,
    # Дневной лимит убытка: после -2% equity новые входы до следующего дня.
    "max_daily_loss_pct": 2.0,
    # Корреляция: не более 2 позиций/заявок в одном секторе.
    "max_positions_per_sector": 2,
    "sector_limit_enabled": True,
    # Дивидендный гэп: не входить, если отсечка в ближайшие 3 дня.
    "dividend_guard_days": 3,
    "dividend_filter_enabled": True,
    # Улучшенный трейлинг после +8 шагов (BE): стоп подтягивается за лучшей
    # ценой с отступом trail_gap_ticks, тейк не даёт сделке упереться в +28.
    "trail_gap_ticks": 8,
    "trail_step_ticks": 2,
    "trail_min_improve_ticks": 2,
    # Веса эмпирического скоринга (сумма = 1).
    "w_abs_volume": 0.30,
    "w_rel_volume": 0.30,
    "w_atr": 0.20,
    "w_context": 0.20,
    # ATR и контекст.
    "atr_interval": 10,
    "atr_period": 14,
    "atr_lookback_days": 7,
    "atr_full_ticks": 25.0,
    "atr_min_ticks": 3.0,
    "atr_high_ticks": 80.0,
    "h1_lookback_days": 20,
    "h1_bars": 6,
    "d1_lookback_days": 60,
    "d1_bars": 5,
    "context_h1_weight": 0.4,
    "context_d1_weight": 0.6,
    "prefilter_candidates": 30,
    "orderbook_workers": 12,
    "context_workers": 6,
    "cache_ttl_atr_sec": 600,
    "cache_ttl_h1_sec": 1800,
    "cache_ttl_d1_sec": 21600,
    # Прочее.
    "max_spread_pct": 0.4,
    "max_price_deviation_pct": 100.0,
    "min_position_value_rub": 2000.0,
    "max_order_value_rub": 50000.0,
    # Сетап ставит SL/TP в шагах цены (4–5 и 22 шага), поэтому для него
    # минимальная дистанция в процентах не применяется (только геометрия).
    "sltp_min_stop_pct": 0.0,
    "sltp_min_take_pct": 0.0,
    "notify_telegram": True,
    "write_cache": True,
}


def load_density_config(root: dict | None = None) -> dict:
    root = root or load_config()
    user = root.get("density_setup") or {}
    out = dict(DEFAULTS)
    for key, value in user.items():
        if str(key).startswith("_"):
            continue
        out[key] = value
    # Часть лимитов может быть задана в привычных блоках trade_config.
    if "min_position_value_rub" not in user:
        out["min_position_value_rub"] = float(
            (root.get("screener") or {}).get("min_position_value_rub")
            or (root.get("autotrade") or {}).get("min_position_value_rub")
            or out["min_position_value_rub"]
        )
    if "max_order_value_rub" not in user:
        out["max_order_value_rub"] = float(root.get("max_order_value_rub") or out["max_order_value_rub"])
    return out


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _journal(entry: dict, path: Path | None = None) -> None:
    path = path or JOURNAL
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _notify(text: str, cfg: dict | None = None, enabled: bool | None = None) -> bool:
    if enabled is False or (cfg and not cfg.get("notify_telegram", True)):
        return False
    try:
        import evening_report

        return bool(evening_report.telegram_send(text))
    except Exception:  # noqa: BLE001 - уведомление не должно ломать торговлю
        return False


def _align(price: float, tick: float) -> float:
    if tick <= 0:
        return round(price, 6)
    return round(round(price / tick) * tick, 6)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _fnum(value, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Кластер плотности и план
# ---------------------------------------------------------------------------
def _side_map(levels: list[dict] | None, tick: float) -> tuple[dict[int, float], dict[int, dict]]:
    """Свести уровни одной стороны в {тик: объём} и метаданные уровня."""
    mp: dict[int, float] = {}
    meta: dict[int, dict] = {}
    if tick <= 0:
        return mp, meta
    for lv in levels or []:
        price = _fnum(lv.get("price"))
        qty = _fnum(lv.get("quantity") if lv.get("quantity") is not None else lv.get("qty"))
        if price <= 0 or qty <= 0:
            continue
        k = int(round(price / tick))
        mp[k] = mp.get(k, 0.0) + qty
        meta[k] = lv
    return mp, meta


def _book_avg_qty(mp_bids: dict[int, float], mp_asks: dict[int, float]) -> float:
    vals = list(mp_bids.values()) + list(mp_asks.values())
    return sum(vals) / len(vals) if vals else 0.0


def detect_cluster(
    levels: list[dict] | None,
    tick: float,
    *,
    side: str,
    avg_qty: float | None = None,
    chain_ratio: float = 0.5,
    min_density_ratio: float = 3.0,
    lotsize: int = 1,
    other_avg_qty: float | None = None,
) -> dict | None:
    """Кластер вокруг самой крупной плотности одной стороны стакана.

    side = "bids" (поддержка, лонг) или "asks" (сопротивление, шорт).
    Соседние уровни берутся строго по шагу цены; пропуск шага обрывает цепочку.
    """
    mp, meta = _side_map(levels, tick)
    if not mp:
        return None
    # Самая крупная плотность: при равенстве — ближе к рынку.
    if side == "bids":
        anchor_k = max(mp, key=lambda k: (mp[k], k))
    else:
        anchor_k = max(mp, key=lambda k: (mp[k], -k))
    anchor_qty = mp[anchor_k]
    if anchor_qty <= 0:
        return None
    if avg_qty is None:
        vals = list(mp.values()) + ([other_avg_qty] if other_avg_qty else [])
        avg_qty = sum(vals) / len(vals) if vals else 0.0
    ratio = anchor_qty / avg_qty if avg_qty > 0 else 0.0
    anchor_meta = meta.get(anchor_k) or {}
    anchor_is_density = bool(anchor_meta.get("is_density")) or ratio >= float(min_density_ratio)
    if not anchor_is_density:
        return None
    threshold = anchor_qty * float(chain_ratio)
    lo = hi = anchor_k
    while (lo - 1) in mp and mp[lo - 1] >= threshold:
        lo -= 1
    while (hi + 1) in mp and mp[hi + 1] >= threshold:
        hi += 1
    level_rows = []
    total_qty = 0.0
    value_rub = 0.0
    for k in range(lo, hi + 1):
        qty = mp[k]
        price = _align(k * tick, tick)
        total_qty += qty
        value_rub += price * qty * max(int(lotsize), 1)
        lv = meta.get(k) or {}
        level_rows.append({
            "price": price,
            "tick_index": k,
            "quantity": qty,
            "ratio": round(qty / avg_qty, 2) if avg_qty > 0 else None,
            "is_density": bool(lv.get("is_density")) or (avg_qty > 0 and qty / avg_qty >= min_density_ratio),
        })
    near_k = hi if side == "bids" else lo
    far_k = lo if side == "bids" else hi
    return {
        "side": side,
        "anchor_k": anchor_k,
        "anchor_price": _align(anchor_k * tick, tick),
        "anchor_qty": anchor_qty,
        "anchor_ratio": round(ratio, 2),
        "near_k": near_k,
        "far_k": far_k,
        "near_price": _align(near_k * tick, tick),
        "far_price": _align(far_k * tick, tick),
        "lo_k": lo,
        "hi_k": hi,
        "levels": level_rows,
        "level_count": len(level_rows),
        "total_qty": total_qty,
        "total_ratio": round(total_qty / avg_qty, 2) if avg_qty > 0 else 0.0,
        "value_rub": round(value_rub, 2),
    }


def find_small_density_in_front(
    levels: list[dict] | None,
    tick: float,
    side: str,
    cluster: dict,
    *,
    avg_qty: float | None = None,
    min_ratio: float = 3.0,
) -> list[dict]:
    """Малые плотности между рынком и ближним краем кластера.

    Для лонга (биды) — уровни выше near_k; для шорта (аски) — ниже near_k.
    Уровень считается малой плотностью, если T-Invest пометил is_density или
    его ratio >= min_ratio.
    """
    mp, meta = _side_map(levels, tick)
    if not mp:
        return []
    near_k = int(cluster["near_k"])
    # Берём только ближайший к кластеру уровень со стороны рынка: если прямо
    # перед кластером стоит малая плотность, вход уходит на 2 шага от кластера.
    # Более дальние плотности после пустого/обычного уровня вход не сдвигают.
    front = [k for k in mp if (k > near_k if side == "bids" else k < near_k)]
    if not front:
        return []
    k = min(front, key=lambda x: abs(x - near_k))
    qty = mp[k]
    lv = meta.get(k) or {}
    ratio = _fnum(lv.get("ratio"), 0.0)
    if ratio <= 0 and avg_qty:
        ratio = qty / avg_qty
    if bool(lv.get("is_density")) or ratio >= float(min_ratio):
        return [{
            "price": _align(k * tick, tick),
            "quantity": qty,
            "ratio": round(ratio, 2),
            "is_density": bool(lv.get("is_density")),
        }]
    return []


def build_plan(
    side: str,
    cluster: dict,
    tick: float,
    small_front: list[dict] | None = None,
    cfg: dict | None = None,
) -> dict:
    """Лимитный вход, стоп за дальним краем и тейк +22 шага от входа."""
    cfg = {**DEFAULTS, **(cfg or {})}
    is_long = side == "bids"
    offset = (int(cfg["small_density_offset_ticks"]) if small_front
              else int(cfg["entry_offset_ticks"]))
    near_k = int(cluster["near_k"])
    far_k = int(cluster["far_k"])
    stop_off = int(cfg.get("stop_offset_ticks", 1))
    min_stop = max(0, int(cfg.get("min_stop_ticks", 0)))
    take = int(cfg["take_ticks"])
    if is_long:
        entry_k = near_k + offset
        stop_k = far_k - stop_off
        if entry_k - stop_k < min_stop:
            stop_k = entry_k - min_stop
        target_k = entry_k + take
        direction = 1
        order_side = "BUY"
    else:
        entry_k = near_k - offset
        stop_k = far_k + stop_off
        if stop_k - entry_k < min_stop:
            stop_k = entry_k + min_stop
        target_k = entry_k - take
        direction = -1
        order_side = "SELL"
    entry = _align(entry_k * tick, tick)
    stop = _align(stop_k * tick, tick)
    target = _align(target_k * tick, tick)
    return {
        "setup": "density",
        "ticker_side": side,
        "direction": direction,
        "order_side": order_side,
        "entry": entry,
        "stop": stop,
        "target": target,
        "tick": tick,
        "entry_k": entry_k,
        "stop_k": stop_k,
        "target_k": target_k,
        "entry_offset_ticks": offset,
        "small_density_ticks": [x["price"] for x in (small_front or [])],
        "stop_ticks": round(abs(entry - stop) / tick, 2) if tick > 0 else 0.0,
        "take_ticks": take,
        "cluster": {
            "side": side,
            "near_price": cluster["near_price"],
            "far_price": cluster["far_price"],
            "anchor_price": cluster["anchor_price"],
            "anchor_qty": cluster["anchor_qty"],
            "anchor_ratio": cluster["anchor_ratio"],
            "level_count": cluster["level_count"],
            "levels": cluster["levels"],
            "total_qty": cluster["total_qty"],
            "total_ratio": cluster["total_ratio"],
            "value_rub": cluster["value_rub"],
        },
    }


# ---------------------------------------------------------------------------
# ATR 10m + контекст H1–D1 (MOEX ISS)
# ---------------------------------------------------------------------------
def fetch_candles(ticker: str, interval: int, days: int, now: datetime | None = None,
                  board: str = "TQBR") -> list[dict]:
    now = (now or datetime.now(MSK)).astimezone(MSK)
    till = now.date()
    frm = till - timedelta(days=int(days))
    path = (
        f"/engines/stock/markets/shares/boards/{board}/securities/"
        f"{str(ticker).upper()}/candles.json"
    )
    try:
        doc = screener._iss(
            path,
            timeout=12.0,
            retries=2,
            interval=str(interval),
            **{"from": frm.isoformat(), "till": till.isoformat()},
        )
        rows = screener._block(doc, "candles")
    except Exception:  # noqa: BLE001 - без свечей ATR/контекст недоступны
        return []
    rows.sort(key=lambda r: str(r.get("begin") or ""))
    return rows


def atr_from_candles(rows: list[dict], period: int = 14) -> float | None:
    """Простой ATR по закрытым свечам (TR = max(H-L, |H-prevC|, |L-prevC|))."""
    clean = []
    for r in rows or []:
        hi = _fnum(r.get("high"))
        lo = _fnum(r.get("low"))
        cl = _fnum(r.get("close"))
        if hi <= 0 or lo <= 0 or cl <= 0:
            continue
        clean.append((hi, lo, cl))
    if len(clean) < 2:
        return None
    trs = []
    prev_close = None
    for hi, lo, cl in clean:
        if prev_close is None:
            tr = hi - lo
        else:
            tr = max(hi - lo, abs(hi - prev_close), abs(lo - prev_close))
        trs.append(tr)
        prev_close = cl
    use = trs[-(int(period) + 1):] if len(trs) > int(period) else trs
    if not use:
        return None
    return sum(use) / len(use)


def trend_stats(rows: list[dict], bars: int = 6, sma_n: int = 20) -> dict | None:
    closes = [_fnum(r.get("close")) for r in rows or []]
    closes = [c for c in closes if c > 0]
    if not closes:
        return None
    n = min(int(sma_n), len(closes))
    sma = sum(closes[-n:]) / n
    last = closes[-1]
    look = min(int(bars), max(len(closes) - 1, 0))
    base = closes[-1 - look] if look > 0 else closes[0]
    return {
        "bars": len(closes),
        "last": last,
        "sma": round(sma, 6),
        "vs_sma_pct": round((last / sma - 1.0) * 100.0, 3) if sma else 0.0,
        "chg_pct": round((last / base - 1.0) * 100.0, 3) if base else 0.0,
        "as_of": str((rows[-1] or {}).get("begin") or ""),
    }


def _component_score(stats: dict | None, direction: int, scale: float) -> float:
    if not stats:
        return 0.35
    aligned_vs = float(stats.get("vs_sma_pct") or 0.0) * direction
    aligned_chg = float(stats.get("chg_pct") or 0.0) * direction
    return _clamp(0.5 + (0.6 * aligned_vs + 0.4 * aligned_chg) / max(scale, 1e-6))


def context_score(h1: dict | None, d1: dict | None, direction: int, cfg: dict) -> float:
    """0..1: контекст H1 и D1 в сторону сделки (лонг +1, шорт −1)."""
    h1_s = _component_score(h1, direction, 3.0)
    d1_s = _component_score(d1, direction, 6.0)
    w_h1 = float(cfg.get("context_h1_weight", 0.4))
    w_d1 = float(cfg.get("context_d1_weight", 0.6))
    total = w_h1 + w_d1
    if total <= 0:
        return 0.5
    return _clamp((w_h1 * h1_s + w_d1 * d1_s) / total)


def atr_score(atr_ticks: float | None, cfg: dict) -> float:
    if atr_ticks is None or atr_ticks <= 0:
        return 0.0
    if atr_ticks < float(cfg.get("atr_min_ticks", 3.0)):
        return 0.0
    score = min(atr_ticks / max(float(cfg.get("atr_full_ticks", 25.0)), 1e-6), 1.0)
    high = float(cfg.get("atr_high_ticks", 80.0))
    if atr_ticks > high > 0:
        score *= max(0.3, 1.0 - (atr_ticks - high) / (2.0 * high))
    return _clamp(score)


def log_ratio_score(value: float, low: float, high: float) -> float:
    if value <= 0 or low <= 0 or high <= low:
        return 0.0
    if value <= low:
        return 0.0
    if value >= high:
        return 1.0
    return _clamp(math.log(value / low) / math.log(high / low))


def score_candidate(
    cand: dict,
    *,
    atr_ticks: float | None,
    h1: dict | None,
    d1: dict | None,
    cfg: dict,
) -> dict:
    direction = int(cand.get("plan", {}).get("direction", 1))
    abs_s = log_ratio_score(
        float(cand.get("value_rub") or 0.0),
        float(cfg["min_cluster_value_rub"]),
        float(cfg["full_cluster_value_rub"]),
    )
    min_rel = float(cfg["min_density_ratio"])
    full_rel = max(float(cfg["full_density_ratio"]), min_rel + 1e-6)
    rel = float(cand.get("total_ratio") or 0.0)
    rel_s = _clamp((rel - min_rel) / (full_rel - min_rel))
    atr_s = atr_score(atr_ticks, cfg)
    ctx_s = context_score(h1, d1, direction, cfg)
    weights = {
        "abs": float(cfg["w_abs_volume"]),
        "rel": float(cfg["w_rel_volume"]),
        "atr": float(cfg["w_atr"]),
        "context": float(cfg["w_context"]),
    }
    wsum = sum(weights.values()) or 1.0
    total = 100.0 * (
        weights["abs"] * abs_s
        + weights["rel"] * rel_s
        + weights["atr"] * atr_s
        + weights["context"] * ctx_s
    ) / wsum
    level_count = int((cand.get("cluster") or {}).get("level_count") or 0)
    single_bonus = (
        float(cfg.get("single_level_bonus_pct", 0.0))
        if bool(cfg.get("prefer_single_levels", False)) and level_count == 1
        else 0.0
    )
    total = min(100.0, total * (1.0 + single_bonus / 100.0))
    return {
        **cand,
        "score": round(total, 2),
        "atr_ticks": round(atr_ticks, 2) if atr_ticks is not None else None,
        "h1": h1,
        "d1": d1,
        "score_parts": {
            "abs_volume": round(abs_s, 3),
            "rel_volume": round(rel_s, 3),
            "atr": round(atr_s, 3),
            "context": round(ctx_s, 3),
            "single_level_bonus_pct": single_bonus,
        },
    }


def _load_cache(path: Path = CACHE_FILE) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _fresh(entry: dict | None, now_ts: float, ttl: float) -> bool:
    if not isinstance(entry, dict):
        return False
    try:
        return now_ts - float(entry.get("saved_at") or 0) <= float(ttl)
    except (TypeError, ValueError):
        return False


def _ticker_market_stats(
    ticker: str,
    now: datetime,
    cfg: dict,
    cache: dict,
    *,
    fetch_fn=None,
) -> dict:
    """ATR 10m, H1 и D1 по тикеру с дисковым кэшем."""
    fetch_fn = fetch_fn or fetch_candles
    now_ts = now.timestamp()
    cached = cache.get(ticker) if isinstance(cache.get(ticker), dict) else {}
    out = dict(cached)
    if not _fresh(cached.get("atr"), now_ts, float(cfg["cache_ttl_atr_sec"])):
        rows = fetch_fn(ticker, int(cfg["atr_interval"]), int(cfg["atr_lookback_days"]), now)
        atr = atr_from_candles(rows, int(cfg["atr_period"]))
        out["atr"] = {
            "saved_at": now_ts,
            "atr_abs": round(atr, 6) if atr is not None else None,
            "bars": len(rows),
        }
    if not _fresh(cached.get("h1"), now_ts, float(cfg["cache_ttl_h1_sec"])):
        rows = fetch_fn(ticker, 60, int(cfg["h1_lookback_days"]), now)
        out["h1"] = {
            "saved_at": now_ts,
            **(trend_stats(rows, int(cfg["h1_bars"])) or {"bars": 0}),
        }
    if not _fresh(cached.get("d1"), now_ts, float(cfg["cache_ttl_d1_sec"])):
        rows = fetch_fn(ticker, 24, int(cfg["d1_lookback_days"]), now)
        d1_stats = trend_stats(rows, int(cfg["d1_bars"]))
        out["d1"] = {"saved_at": now_ts, **(d1_stats or {"bars": 0})}
    cache[ticker] = out
    return out


# ---------------------------------------------------------------------------
# Вселенная TQBR и скан рынка
# ---------------------------------------------------------------------------
def _avg_turnover_map(rows: list[dict], cfg: dict, now: datetime) -> dict[str, float]:
    if not cfg.get("use_universe_history_cache", True):
        return {}
    date_key = now.astimezone(MSK).date().isoformat()
    cached = _load_cache(UNIVERSE_CACHE_FILE)
    if cached.get("date") == date_key and isinstance(cached.get("avg_turnover"), dict):
        return {str(k): float(v) for k, v in cached["avg_turnover"].items()}
    tickers = [str(r.get("SECID")) for r in rows if r.get("SECID")]
    if not tickers:
        return {}
    try:
        hist = screener.fetch_history(days=14, board=str(cfg.get("market", "TQBR")),
                                      tickers=tickers, timeout=10, retries=1)
    except Exception:  # noqa: BLE001 - без кэша используем сегодняшний оборот
        return {}
    avg: dict[str, float] = {}
    for ticker, hist_rows in hist.items():
        if hist_rows:
            stats = screener.day_stats(hist_rows)
            avg[ticker] = float(stats.get("avg_turnover") or 0.0)
    _atomic_write_json(UNIVERSE_CACHE_FILE, {"date": date_key, "avg_turnover": avg})
    return avg


def build_universe(rows: list[dict], cfg: dict, now: datetime, equity: float = 0.0) -> list[dict]:
    """Акции TQBR, проходящие ликвидность и минимальный размер лота."""
    stocks = []
    for row in rows or []:
        if str(row.get("SECTYPE") or "") not in ("1", "2", "D"):
            continue
        if screener.is_fund(row):
            continue
        tick = _fnum(row.get("MINSTEP"))
        lotsize = int(_fnum(row.get("LOTSIZE"), 1) or 1)
        last = _fnum(row.get("LAST"))
        if tick <= 0 or lotsize <= 0 or last < float(cfg["min_price"]):
            continue
        if row.get("TRADINGSTATUS") not in (None, "T", "N"):
            continue
        stocks.append(row)
    avg_map = _avg_turnover_map(stocks, cfg, now)
    min_avg = float(cfg["min_avg_turnover_rub"])
    min_today = float(cfg["min_today_turnover_rub"])
    budget = equity * float(cfg["size_pct_of_equity"]) / 100.0 if equity > 0 else 0.0
    out = []
    for row in stocks:
        ticker = str(row.get("SECID"))
        today_turnover = _fnum(row.get("VALTODAY_RUR")) or _fnum(row.get("VALTODAY"))
        avg_turnover = avg_map.get(ticker, 0.0)
        if avg_map:
            if avg_turnover < min_avg and today_turnover < min_today:
                continue
        elif today_turnover < min_avg:
            continue
        last = _fnum(row.get("LAST"))
        lotsize = int(_fnum(row.get("LOTSIZE"), 1) or 1)
        if budget > 0 and last * lotsize > budget + 1e-6:
            continue  # на 10% депозита не хватит даже один лот
        out.append(row)
    top_n = int(cfg.get("universe_top_n", 0) or 0)
    if top_n > 0 and len(out) > top_n:
        out.sort(
            key=lambda r: _fnum(r.get("VALTODAY_RUR")) or _fnum(r.get("VALTODAY")) or 0.0,
            reverse=True,
        )
        out = out[:top_n]
    return out


def filter_levels_by_distance(
    levels: list[dict] | None,
    tick: float,
    side: str,
    last: float,
    min_ticks: int,
    max_ticks: int,
) -> list[dict]:
    """Оставить уровни стакана в заданной зоне шагов от last.

    Для бидов расстояние считается вниз от last, для асков — вверх.
    0/0 — фильтр выключен.
    """
    if not levels:
        return []
    if min_ticks <= 0 and max_ticks <= 0:
        return list(levels)
    if tick <= 0 or last <= 0:
        return []
    out: list[dict] = []
    for lv in levels:
        price = _fnum(lv.get("price"))
        if price <= 0:
            continue
        dist = (last - price) / tick if side == "bids" else (price - last) / tick
        k = int(round(dist))
        lo_ok = k >= min_ticks if min_ticks > 0 else True
        hi_ok = k <= max_ticks if max_ticks > 0 else True
        if lo_ok and hi_ok:
            out.append(lv)
    return out


def book_candidates(
    ticker: str,
    row: dict,
    ob: dict,
    cfg: dict,
) -> list[dict]:
    """Все кандидаты по стакану одного тикера (биды = лонг, аски = шорт)."""
    tick = _fnum(row.get("MINSTEP"))
    lotsize = int(_fnum(row.get("LOTSIZE"), 1) or 1)
    if tick <= 0 or not isinstance(ob, dict):
        return []
    bids = ob.get("bids") or []
    asks = ob.get("asks") or []
    last = _fnum(row.get("LAST"))
    mp_bids, _ = _side_map(bids, tick)
    mp_asks, _ = _side_map(asks, tick)
    avg_qty = _book_avg_qty(mp_bids, mp_asks)
    if avg_qty <= 0:
        return []
    min_dist = int(cfg.get("density_min_distance_ticks", 0) or 0)
    max_dist = int(cfg.get("density_max_distance_ticks", 0) or 0)
    min_levels = max(1, int(cfg.get("min_cluster_levels", 1) or 1))
    out: list[dict] = []
    for side, levels in (("bids", bids), ("asks", asks)):
        zone = filter_levels_by_distance(
            levels, tick, side, last, min_dist, max_dist,
        )
        cluster = detect_cluster(
            zone, tick, side=side, avg_qty=avg_qty,
            chain_ratio=float(cfg["density_chain_ratio"]),
            min_density_ratio=float(cfg["min_density_ratio"]),
            lotsize=lotsize,
        )
        if not cluster:
            continue
        if int(cluster.get("level_count") or 0) < min_levels:
            continue
        small_front = find_small_density_in_front(
            zone, tick, side, cluster, avg_qty=avg_qty,
            min_ratio=float(cfg["small_density_ratio"]),
        )
        plan = build_plan(side, cluster, tick, small_front, cfg)
        anchor_dist = (
            round((last - float(cluster["anchor_price"])) / tick)
            if side == "bids" else
            round((float(cluster["anchor_price"]) - last) / tick)
        ) if last > 0 and tick > 0 else None
        out.append({
            "ticker": str(ticker).upper(),
            "name": row.get("SHORTNAME") or str(ticker).upper(),
            "side": side,
            "direction": plan["direction"],
            "order_side": plan["order_side"],
            "last": last,
            "tick": tick,
            "lotsize": lotsize,
            "value_rub": cluster["value_rub"],
            "total_qty": cluster["total_qty"],
            "total_ratio": cluster["total_ratio"],
            "anchor_ratio": cluster["anchor_ratio"],
            "anchor_distance_ticks": anchor_dist,
            "volume_rub": cluster["value_rub"],
            "plan": plan,
            "cluster": plan["cluster"],
            "small_density_front": small_front,
            "source": "T-Invest orderbook",
        })
    return out


def _fetch_orderbooks(tickers: list[str], cfg: dict, orderbook_fn=None) -> dict[str, dict]:
    depth = int(cfg.get("orderbook_depth", 40) or 40)
    fn = orderbook_fn or (lambda t: marketdata.orderbook(t, depth=depth))
    out: dict[str, dict] = {}
    if orderbook_fn is not None:
        for t in tickers:
            try:
                ob = orderbook_fn(t)
            except Exception:  # noqa: BLE001
                ob = None
            if ob:
                out[t] = ob
        return out
    workers = max(1, int(cfg.get("orderbook_workers", 12)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fn, t): t for t in tickers}
        for fut, t in futures.items():
            try:
                ob = fut.result()
            except Exception:  # noqa: BLE001
                ob = None
            if ob:
                out[t] = ob
    return out


def _fetch_market_stats(tickers: list[str], now: datetime, cfg: dict, cache: dict,
                        context_fn=None) -> None:
    if context_fn is not None:
        for t in tickers:
            context_fn(t, now, cfg, cache)
        return
    workers = max(1, int(cfg.get("context_workers", 6)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda t: _ticker_market_stats(t, now, cfg, cache), tickers))


def scan_market(
    cfg: dict,
    now: datetime | None = None,
    equity: float = 0.0,
    *,
    rows: list[dict] | None = None,
    orderbook_fn=None,
    context_fn=None,
    use_cache: bool = True,
) -> list[dict]:
    """Скан всего ликвидного TQBR и рейтинг лучших плотностей."""
    now = now or datetime.now(MSK)
    if rows is None:
        rows = screener.fetch_board(str(cfg.get("market", "TQBR")))
    universe = build_universe(rows, cfg, now, equity)
    if not universe:
        return []
    by_ticker = {str(r["SECID"]).upper(): r for r in universe}
    tickers = list(by_ticker)
    books = _fetch_orderbooks(tickers, cfg, orderbook_fn)
    raw: list[dict] = []
    for ticker, ob in books.items():
        row = by_ticker.get(ticker)
        if row:
            raw.extend(book_candidates(ticker, row, ob, cfg))
    if not raw:
        return []
    # Предварительный отбор самых сильных по объёму/кратности, чтобы не тянуть
    # ATR и контекст по сотням бумаг каждый прогон.
    for cand in raw:
        cand["_pre"] = log_ratio_score(
            float(cand["value_rub"]), float(cfg["min_cluster_value_rub"]),
            float(cfg["full_cluster_value_rub"]),
        ) * 0.6 + _clamp(
            (float(cand.get("total_ratio") or 0) - float(cfg["min_density_ratio"]))
            / max(float(cfg["full_density_ratio"]) - float(cfg["min_density_ratio"]), 1e-6)
        ) * 0.4
    raw.sort(key=lambda c: c["_pre"], reverse=True)
    pre_n = max(1, int(cfg.get("prefilter_candidates", 30)))
    pre = raw[:pre_n]
    pre_tickers = list(dict.fromkeys(c["ticker"] for c in pre))
    cache = _load_cache(CACHE_FILE) if use_cache else {}
    _fetch_market_stats(pre_tickers, now, cfg, cache, context_fn)
    scored: list[dict] = []
    for cand in pre:
        stats = cache.get(cand["ticker"]) or {}
        atr_abs = (stats.get("atr") or {}).get("atr_abs")
        tick = float(cand["tick"]) or 0.0
        atr_ticks = (float(atr_abs) / tick) if atr_abs and tick else None
        h1 = stats.get("h1") if isinstance(stats.get("h1"), dict) else None
        d1 = stats.get("d1") if isinstance(stats.get("d1"), dict) else None
        for key in ("saved_at",):
            if h1:
                h1 = {k: v for k, v in h1.items() if k != key}
            if d1:
                d1 = {k: v for k, v in d1.items() if k != key}
        item = score_candidate(cand, atr_ticks=atr_ticks, h1=h1, d1=d1, cfg=cfg)
        if item["score"] >= float(cfg["min_score"]):
            scored.append(item)
    scored.sort(key=lambda c: c["score"], reverse=True)
    # Один лучший кандидат на тикер (не открываем лонг и шорт одновременно).
    best_per_ticker: list[dict] = []
    seen: set[str] = set()
    for cand in scored:
        if cand["ticker"] in seen:
            continue
        seen.add(cand["ticker"])
        best_per_ticker.append(cand)
    max_n = max(1, int(cfg.get("max_new_per_scan", 10)))
    out = best_per_ticker[:max_n]
    if use_cache and cfg.get("write_cache", True):
        _atomic_write_json(CACHE_FILE, cache)
    return out


# ---------------------------------------------------------------------------
# Состояние, входы и проверка условий
# ---------------------------------------------------------------------------
# Провайдер метаданных (сектор/дивиденды) вынесен в переменную, чтобы тесты
# могли подменить его без сети; боевой путь — T-Invest read-only через кэш.
META_PROVIDER = market_filters.meta_for_tickers


def load_state(path: Path | None = None) -> dict:
    path = path or STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state not dict")
    except (OSError, ValueError):
        data = {}
    data.setdefault("pending", {})
    data.setdefault("positions", {})
    data.setdefault("last_cancel", {})
    data.setdefault("entries_today", {})
    data.setdefault("last_scan", {})
    data.setdefault("last_stop", {})
    return data


def save_state(state: dict, path: Path | None = None) -> None:
    _atomic_write_json(path or STATE_FILE, state)


def _today(now: datetime | None = None) -> str:
    return (now or datetime.now(MSK)).astimezone(MSK).date().isoformat()


def entries_allowed(root_cfg: dict, cfg: dict, now: datetime | None = None,
                    *, equity: float | None = None,
                    daily_pnl: float | None = None) -> tuple[bool, str]:
    now = (now or datetime.now(MSK)).astimezone(MSK)
    if not cfg.get("enabled", True):
        return False, "сетап плотностей выключен"
    auto = root_cfg.get("autotrade") or {}
    if not auto.get("enabled", True):
        return False, "автоторговля выключена"
    if _today(now) in {str(x) for x in (auto.get("no_entry_dates") or [])}:
        return False, f"{_today(now)}: новые входы запрещены (no_entry_dates)"
    state, note = pretrade._session_state(now, root_cfg)
    if state != "main":
        return False, note
    late, late_note = pretrade.late_entry_block(now, root_cfg)
    if late:
        return False, late_note
    limit_pct = float(cfg.get("max_daily_loss_pct", 2.0) or 0.0)
    if limit_pct > 0 and equity and equity > 0 and daily_pnl is not None:
        limit_rub = equity * limit_pct / 100.0
        if daily_pnl <= -limit_rub:
            return False, (f"дневной лимит убытка: {daily_pnl:+.2f} ₽ "
                           f"≤ −{limit_rub:.2f} ₽ ({limit_pct:g}% equity)")
    if not is_trading_day(now):
        return False, "MOEX ISS: сегодня торгов нет (праздник/выходной)"
    return True, "входы разрешены"


def _parse_ts_msk(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK)


def extract_stop_times(orders: list[dict] | None, now: datetime | None = None) -> dict[str, str]:
    """Тикер -> время последнего сработавшего SL сегодня (MSK ISO).

    Finam отдаёт SLTP-заявки со статусом ORDER_STATUS_SL_EXECUTED; время
    срабатывания — withdraw_at (accept_at — когда стоп поставили).
    """
    now_msk = (now or datetime.now(MSK)).astimezone(MSK)
    out: dict[str, datetime] = {}
    for o in orders or []:
        status = str(o.get("status") or "")
        if "SL_EXECUTED" not in status:
            continue
        sltp = o.get("sltp_order") or {}
        body = o.get("order") or {}
        sym = sltp.get("symbol") or body.get("symbol") or ""
        if not sym:
            continue
        ts = (_parse_ts_msk(o.get("withdraw_at"))
              or _parse_ts_msk(o.get("transact_at"))
              or _parse_ts_msk(o.get("accept_at")))
        if not ts or ts.date() != now_msk.date():
            continue
        if ts > now_msk + timedelta(minutes=1):
            continue
        ticker = str(sym).split("@")[0].upper()
        if ticker not in out or ts > out[ticker]:
            out[ticker] = ts
    return {k: v.isoformat() for k, v in out.items()}


def record_stop_times(state: dict, orders: list[dict] | None, now: datetime) -> dict[str, str]:
    """Записать сегодняшние стопы в state['last_stop'] для паузы на входы."""
    stops = extract_stop_times(orders, now)
    bucket = state.setdefault("last_stop", {})
    for ticker, iso in stops.items():
        old = bucket.get(ticker)
        if not old or str(iso) > str(old):
            bucket[ticker] = iso
    # чистим записи старше двух дней
    cutoff = now.astimezone(MSK).date() - timedelta(days=2)
    for ticker in list(bucket):
        ts = _parse_ts_msk(bucket.get(ticker))
        if ts is None or ts.date() < cutoff:
            bucket.pop(ticker, None)
    return bucket


def stop_cooldown_left(state: dict, ticker: str, now: datetime, pause_min: float) -> float:
    """Сколько минут ещё действует пауза после стопа (0 — можно входить)."""
    if pause_min <= 0:
        return 0.0
    raw = (state.get("last_stop") or {}).get(str(ticker).upper())
    ts = _parse_ts_msk(raw) if raw else None
    if ts is None:
        return 0.0
    elapsed = (now.astimezone(MSK) - ts).total_seconds() / 60.0
    left = pause_min - elapsed
    return max(0.0, left)


def _daily_realized_pnl(client: FinamClient, now: datetime) -> float | None:
    """Реализованный PnL по сделкам Finam за сегодня (FIFO, без комиссии).

    None — если API сделок недоступен: фильтр не блокирует торговлю вслепую.
    """
    try:
        import evening_report as er
        now_msk = now.astimezone(MSK)
        start = now_msk.replace(hour=0, minute=0, second=0, microsecond=0)
        raw = er.drop_repo(er._fetch_range(client, start, now_msk))
        seen: set[str] = set()
        trades = []
        for item in raw:
            trade_id = item.get("trade_id")
            if trade_id:
                if trade_id in seen:
                    continue
                seen.add(trade_id)
            ts = _parse_ts_msk(item.get("timestamp"))
            qty = num(item.get("size"))
            price = num(item.get("price"))
            if not ts or not qty or not price:
                continue
            trades.append({
                "ts": ts,
                "symbol": norm_symbol(item.get("symbol") or ""),
                "side": (item.get("side") or "").replace("SIDE_", ""),
                "qty": float(qty),
                "price": float(price),
                "order_id": item.get("order_id"),
            })
        trades.sort(key=lambda t: t["ts"])
        _, closed = er.match_fifo(trades)
        return round(sum(
            float(c.get("pnl") or 0.0) for c in closed
            if c.get("exit_ts") and c["exit_ts"].date() == now_msk.date()
        ), 2)
    except Exception:  # noqa: BLE001 - данные могут быть недоступны
        return None


def _active_entry_tickers(state: dict, positions: list[dict], active_orders: list[dict]) -> set[str]:
    """Тикеры открытых позиций и активных входных заявок (без SL/TP)."""
    tickers: set[str] = set()
    for rec in (state.get("positions") or {}).values():
        if rec.get("ticker"):
            tickers.add(str(rec["ticker"]).upper())
    for rec in (state.get("pending") or {}).values():
        if rec.get("ticker"):
            tickers.add(str(rec["ticker"]).upper())
    for p in positions or []:
        if num(p.get("quantity"), 0.0):
            tickers.add(str(p.get("symbol") or "").split("@")[0].upper())
    for o in active_orders or []:
        if o.get("sltp_order"):
            continue
        body = o.get("order") or {}
        sym = body.get("symbol")
        if sym and o.get("status") in {"ORDER_STATUS_NEW", "ORDER_STATUS_PARTIALLY_FILLED",
                                       "ORDER_STATUS_PENDING"}:
            tickers.add(str(sym).split("@")[0].upper())
    tickers.discard("")
    return tickers


def _sector_counts(state: dict, positions: list[dict], active_orders: list[dict],
                   meta: dict[str, dict], meta_fn=None, now: datetime | None = None) -> dict[str, int]:
    """Сколько позиций/активных входов уже приходится на каждый сектор."""
    tickers = _active_entry_tickers(state, positions, active_orders)
    missing = [t for t in tickers if t not in meta]
    if missing and meta_fn is not None:
        try:
            meta.update(meta_fn(sorted(missing), now) or {})
        except Exception:  # noqa: BLE001
            pass
    counts: dict[str, int] = {}
    for ticker in tickers:
        sector = str((meta.get(ticker) or {}).get("sector") or "").strip().lower()
        if sector:
            counts[sector] = counts.get(sector, 0) + 1
    return counts


_TRADING_DAY_CACHE: dict[str, bool] = {}


def is_trading_day(now: datetime | None = None) -> bool:
    """Торговый день по MOEX ISS (10-мин свечи SBER именно за сегодня).

    Вчерашние свечи в ответе не считаются: в праздник ISS отдаёт прошлую
    сессию. Отрицательный ответ не кэшируем на весь день — до открытия или
    при сбое ISS он мог быть преждевременным.
    """
    now = (now or datetime.now(MSK)).astimezone(MSK)
    key = now.date().isoformat()
    if _TRADING_DAY_CACHE.get(key):
        return True
    rows = fetch_candles("SBER", 10, 1, now, board=str(DEFAULTS.get("market", "TQBR")))
    has_today = any(str(r.get("begin") or "").startswith(key) for r in rows or [])
    if has_today:
        _TRADING_DAY_CACHE[key] = True
        return True
    return False


def size_lots(equity: float, price: float, lotsize: int, pct: float,
              max_order_value: float | None = None) -> int:
    if price <= 0 or lotsize <= 0 or equity <= 0:
        return 0
    budget = equity * float(pct) / 100.0
    if max_order_value is not None:
        budget = min(budget, float(max_order_value))
    return max(int(budget // (price * lotsize)), 0)


def _stock_positions_value(account: dict) -> float:
    total = 0.0
    for p in account.get("positions") or []:
        sym = str(p.get("symbol") or "")
        if sym.upper().endswith("@RTSX"):
            continue
        qty = abs(num(p.get("quantity"), 0.0) or 0.0)
        price = num(p.get("current_price")) or num(p.get("average_price")) or 0.0
        total += qty * price
    return total


def planned_exposure_pct(account: dict, state: dict, active_orders: list[dict] | None = None) -> float:
    equity = num(account.get("equity"), 0.0) or 0.0
    if equity <= 0:
        return 0.0
    invested = _stock_positions_value(account)
    pending_value = 0.0
    pending_ids = set(state.get("pending") or {})
    for oid, rec in (state.get("pending") or {}).items():
        if oid in pending_ids:
            pending_value += float(rec.get("quantity") or 0) * float(rec.get("entry") or 0)
    # Прочие активные заявки на акции (не SL/TP), не учтённые в pending.
    for o in active_orders or []:
        if o.get("order_id") in pending_ids or o.get("sltp_order"):
            continue
        body = o.get("order") or {}
        sym = str(body.get("symbol") or "")
        if sym.upper().endswith("@RTSX"):
            continue
        if o.get("status") not in {"ORDER_STATUS_NEW", "ORDER_STATUS_PARTIALLY_FILLED", "ORDER_STATUS_PENDING"}:
            continue
        qty = abs(num(body.get("quantity"), 0.0) or 0.0)
        executed = abs(num(o.get("executed_quantity"), 0.0) or 0.0)
        price = num(body.get("limit_price")) or num(o.get("price")) or 0.0
        if qty > executed:
            pending_value += (qty - executed) * price
    return round((invested + pending_value) / equity * 100.0, 2)


def _is_futures_symbol(symbol: str) -> bool:
    return str(symbol or "").upper().endswith("@RTSX")


def _order_map(orders: list[dict] | None) -> dict[str, dict]:
    return {str(o.get("order_id")): o for o in orders or [] if o.get("order_id")}


def _find_active_sltp(client: FinamClient, symbol: str, close_side: str) -> list[dict]:
    out = []
    for o in client.active_orders() or []:
        s = o.get("sltp_order") or {}
        if not s:
            continue
        if norm_symbol(s.get("symbol") or "") != norm_symbol(symbol):
            continue
        side = str(s.get("side") or "")
        if close_side.upper() in side.upper() or (close_side == "SELL" and "SIDE_SELL" in side) \
                or (close_side == "BUY" and "SIDE_BUY" in side):
            out.append(o)
    return out


def _place_density_protection(
    client: FinamClient,
    symbol: str,
    short: bool,
    quantity: int,
    stop: float,
    target: float,
    tick: float,
    now: datetime,
    comment: str,
    cfg: dict | None = None,
) -> dict:
    close_side = "BUY" if short else "SELL"
    sltp_side = "BUY" if short else "SELL"
    cfg = cfg or DEFAULTS
    from pretrade import load_config as _load_pre_cfg
    sltp_cfg = {
        **_load_pre_cfg(),
        "sltp_min_stop_pct": float(cfg.get("sltp_min_stop_pct", 0.0)),
        "sltp_min_take_pct": float(cfg.get("sltp_min_take_pct", 0.0)),
    }
    verdict = preflight_sltp(
        client, symbol, quantity, sl_price=stop, tp_price=target,
        side=close_side, now=now, allow_short=short, cfg=sltp_cfg,
    )
    if not verdict.ok:
        return {"error": [c.detail for c in verdict.failures], "sl": stop, "tp": target}
    sl_limit = _align(stop * (1.0 + SL_LIMIT_SLIPPAGE_FRAC if short else 1.0 - SL_LIMIT_SLIPPAGE_FRAC), tick)
    if not short and sl_limit >= stop:
        sl_limit = _align(stop - tick, tick)
    if short and sl_limit <= stop:
        sl_limit = _align(stop + tick, tick)
    try:
        sltp = client.place_sltp(
            symbol, sltp_side, quantity, sl_price=stop, tp_price=target,
            sl_limit_price=sl_limit, comment=comment,
        )
        return {
            "order_id": sltp.get("order_id"),
            "status": sltp.get("status"),
            "sl": stop,
            "tp": target,
            "limit": sl_limit,
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}", "sl": stop, "tp": target}


def _position_entry(client: FinamClient, symbol: str, fallback: float) -> float:
    try:
        for p in client.positions() or []:
            if norm_symbol(p.get("symbol") or "") == norm_symbol(symbol):
                avg = num(p.get("average_price"))
                if avg and avg > 0:
                    return float(avg)
    except Exception:  # noqa: BLE001
        pass
    return float(fallback or 0.0)


def _last_price(client: FinamClient, symbol: str) -> float | None:
    try:
        last = num(client.quote(symbol).get("last"))
        return float(last) if last and last > 0 else None
    except Exception:  # noqa: BLE001
        return None


def _stop_breached(stop: float, last: float | None, short: bool) -> bool:
    """Цена уже за стопом: SL/TP с исходной геометрией поставить нельзя."""
    if not stop or last is None or last <= 0:
        return False
    return last >= stop if short else last <= stop


def _emergency_close_position(
    client: FinamClient,
    symbol: str,
    short: bool,
    quantity: int,
    reason: str,
) -> dict:
    """Аварийно закрыть незащищённую позицию по рынку."""
    side = "BUY" if short else "SELL"
    try:
        order = client.place_order(
            symbol, side, int(quantity), order_type="ORDER_TYPE_MARKET",
            comment=f"density emergency close: {reason}"[:128],
        )
        return {
            "order_id": order.get("order_id"),
            "status": order.get("status"),
            "side": side,
            "quantity": int(quantity),
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def open_position(
    client: FinamClient,
    state: dict,
    pending: dict,
    filled_qty: int,
    now: datetime,
    cfg: dict,
    *,
    notify: bool = True,
) -> dict:
    """Зафиксировать исполнение лимитной заявки и выставить SL/TP."""
    symbol = norm_symbol(pending["symbol"])
    ticker = symbol.split("@")[0]
    tick = float(pending.get("tick") or 0.0)
    direction = int(pending.get("direction") or 1)
    short = direction < 0
    planned_entry = float(pending.get("entry") or 0.0)
    entry = _position_entry(client, symbol, planned_entry)
    if entry <= 0:
        entry = planned_entry
    stop = float(pending.get("stop") or 0.0)
    take_ticks = int(cfg.get("take_ticks", 22))
    target = _align(entry + direction * take_ticks * tick, tick) if tick else entry + direction * take_ticks
    quantity = int(filled_qty or pending.get("quantity") or 0)
    prot = _place_density_protection(
        client, symbol, short, quantity, stop, target, tick, now,
        "density setup SL/TP", cfg=cfg,
    )
    emergency = None
    if prot.get("error") and _stop_breached(stop, _last_price(client, symbol), short):
        # Цена уже пробила стоп, пока заявка исполнялась: SL/TP с исходной
        # геометрией не встанет, поэтому не оставляем позицию без защиты.
        emergency = _emergency_close_position(
            client, symbol, short, quantity, "стоп пробит сразу после входа",
        )
    rec = {
        "symbol": symbol,
        "ticker": ticker,
        "direction": direction,
        "entry": entry,
        "stop": stop,
        "original_stop": float(pending.get("stop") or stop),
        "target": target,
        "tick": tick,
        "quantity": quantity,
        "order_id": pending.get("order_id"),
        "sltp_order_id": prot.get("order_id"),
        "opened_at": now.isoformat(),
        "be_done": False,
        "trail_trigger_ticks": int(cfg.get("trail_trigger_ticks", 8)),
        "trail_tp_ticks": int(cfg.get("trail_tp_ticks", 28)),
        "plan": {
            "setup": "density",
            "entry": entry,
            "stop": stop,
            "target": target,
            "take_ticks": take_ticks,
            "cluster": pending.get("cluster"),
        },
    }
    if prot.get("error"):
        rec["sltp_error"] = prot.get("error")
    if emergency is not None:
        rec["emergency_close"] = emergency
        if emergency.get("order_id"):
            rec["emergency_close_order_id"] = emergency["order_id"]
            rec["emergency_close_at"] = now.isoformat()
    state.setdefault("positions", {})[symbol] = rec
    _journal({
        "ts": now.isoformat(),
        "action": "autotrade", "strategy": "density",
        "status": "filled",
        "order_id": pending.get("order_id"),
        "symbol": symbol,
        "ticker": ticker,
        "direction": direction,
        "quantity": quantity,
        "entry": entry,
        "stop": stop,
        "target": target,
        "plan": rec["plan"],
        "sltp": prot,
        "emergency_close": emergency,
    })
    if emergency is not None:
        _journal({
            "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
            "status": "emergency_close", "symbol": symbol, "ticker": ticker,
            "direction": direction, "quantity": quantity, "entry": entry,
            "stop": stop, "reason": "стоп пробит сразу после входа",
            "order": emergency,
        })
    if notify:
        msg = (
            f"📈 Сетап плотностей: исполнена заявка {ticker} "
            f"{'ЛОНГ' if direction > 0 else 'ШОРТ'} {quantity} шт @ {entry}, "
            f"SL {stop} / TP {target}"
        )
        if prot.get("error"):
            msg += f"\n⚠️ Защита не выставлена: {prot['error']}"
        if emergency is not None:
            if emergency.get("order_id"):
                msg += (f"\n🚨 Стоп пробит сразу после входа — позиция закрыта "
                        f"по рынку (заявка {emergency.get('order_id')})")
            else:
                msg += f"\n🚨 Не удалось закрыть позицию по рынку: {emergency.get('error')}"
        _notify(msg, cfg)
    return rec


def reconcile_pending(
    client: FinamClient,
    state: dict,
    cfg: dict,
    now: datetime,
    *,
    orders: list[dict] | None = None,
    orderbook_fn=None,
    notify: bool = True,
) -> list[dict]:
    """Проверить активные лимитные заявки: исполнение или уход плотности."""
    events: list[dict] = []
    pending = state.setdefault("pending", {})
    omap = _order_map(orders) if orders is not None else None
    for oid in list(pending):
        rec = pending.get(oid) or {}
        order = None
        if omap is not None:
            order = omap.get(str(oid))
        if order is None:
            try:
                order = client.order(str(oid))
            except Exception:  # noqa: BLE001
                order = None
        if order is None:
            # Заявка могла уже исчезнуть из истории (например, после рестарта API).
            pending.pop(oid, None)
            events.append({"order_id": oid, "event": "missing"})
            continue
        status = str(order.get("status") or "")
        executed = num(order.get("executed_quantity"), 0.0) or 0.0
        qty = int(rec.get("quantity") or 0)
        terminal = status in {
            "ORDER_STATUS_FILLED", "ORDER_STATUS_CANCELLED", "ORDER_STATUS_CANCELED",
            "ORDER_STATUS_REJECTED", "ORDER_STATUS_DISABLED", "ORDER_STATUS_EXPIRED",
        }
        if executed > 0 and (status == "ORDER_STATUS_FILLED" or executed >= qty or terminal):
            filled_qty = int(round(min(executed, qty or executed)))
            if status not in {"ORDER_STATUS_FILLED", "ORDER_STATUS_CANCELLED",
                              "ORDER_STATUS_CANCELED", "ORDER_STATUS_REJECTED",
                              "ORDER_STATUS_DISABLED"}:
                # Частично исполнена — снимаем остаток, чтобы не оставить
                # незащищённый кусок.
                try:
                    client.cancel_order(str(oid))
                except Exception:  # noqa: BLE001
                    pass
            pending.pop(oid, None)
            pos = open_position(client, state, {**rec, "order_id": oid}, filled_qty, now, cfg, notify=notify)
            events.append({"order_id": oid, "event": "filled", "ticker": pos["ticker"]})
            continue
        if executed > 0 and status == "ORDER_STATUS_PARTIALLY_FILLED":
            # Защищаем исполненную часть, остаток снимаем.
            try:
                client.cancel_order(str(oid))
            except Exception:  # noqa: BLE001
                pass
            pending.pop(oid, None)
            pos = open_position(client, state, {**rec, "order_id": oid}, int(round(executed)), now, cfg, notify=notify)
            events.append({"order_id": oid, "event": "partial_filled", "ticker": pos["ticker"]})
            continue
        if terminal:
            pending.pop(oid, None)
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": "cancelled" if "CANCEL" in status or "DISABLED" in status else "rejected",
                "order_id": oid, "symbol": rec.get("symbol"), "order_status": status,
            })
            events.append({"order_id": oid, "event": "terminal", "status": status})
            if notify and ("REJECT" in status or "CANCEL" in status):
                _notify(
                    f"Сетап плотностей: заявка {rec.get('ticker')} {rec.get('order_side')} "
                    f"закрыта ({status})", cfg,
                )
            continue
        # Заявка ещё в стакане — проверяем, жива ли плотность.
        ticker = rec.get("ticker") or str(rec.get("symbol") or "").split("@")[0]
        ob = None
        try:
            ob = (
                orderbook_fn(ticker) if orderbook_fn else
                marketdata.orderbook(ticker, depth=int(cfg.get("orderbook_depth", 40) or 40))
            )
        except Exception:  # noqa: BLE001
            ob = None
        if not ob:
            continue  # нет данных — заявку не снимаем вслепую
        side = rec.get("ticker_side") or ("bids" if int(rec.get("direction") or 1) > 0 else "asks")
        if not (ob.get(side) or []):
            # Стакан очищается после закрытия сессии/на перезапуске сервиса:
            # пустая сторона — это отсутствие данных, а не уход плотности.
            continue
        tick = float(rec.get("tick") or 0.0)
        anchor_price = float(rec.get("anchor_price") or 0.0)
        anchor_qty = float(rec.get("anchor_qty") or 0.0)
        mp, _ = _side_map(ob.get(side) or [], tick)
        anchor_k = int(round(anchor_price / tick)) if tick > 0 and anchor_price > 0 else None
        cur_qty = mp.get(anchor_k, 0.0) if anchor_k is not None else 0.0
        gone = cur_qty < anchor_qty * float(cfg.get("density_gone_ratio", 0.5))
        # Если цена уже ушла за стоп до исполнения — сетап недействителен.
        if not gone:
            bids_map = _side_map(ob.get("bids") or [], tick)[0]
            asks_map = _side_map(ob.get("asks") or [], tick)[0]
            best_bid = max(bids_map) * tick if bids_map else 0
            best_ask = min(asks_map) * tick if asks_map else 0
            stop = float(rec.get("stop") or 0.0)
            if int(rec.get("direction") or 1) > 0 and stop > 0 and best_ask and best_ask <= stop:
                gone = True
                cur_qty = -cur_qty
            elif int(rec.get("direction") or 1) < 0 and stop > 0 and best_bid and best_bid >= stop:
                gone = True
                cur_qty = -cur_qty
        if gone:
            try:
                client.cancel_order(str(oid))
            except Exception as exc:  # noqa: BLE001
                _journal({
                    "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                    "status": "cancel_error", "order_id": oid, "error": str(exc),
                })
                continue
            pending.pop(oid, None)
            reason = (
                f"плотность ушла: уровень {anchor_price} был {anchor_qty:g} шт, "
                f"стал {max(cur_qty, 0):g} шт"
                if cur_qty >= 0 else f"цена прошла стоп {rec.get('stop')} до исполнения"
            )
            state.setdefault("last_cancel", {})[ticker] = now.isoformat()
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": "cancelled_density_gone", "order_id": oid,
                "symbol": rec.get("symbol"), "ticker": ticker,
                "anchor_price": anchor_price,
                "anchor_qty_initial": anchor_qty,
                "anchor_qty_now": max(cur_qty, 0),
                "reason": reason,
            })
            events.append({"order_id": oid, "event": "cancelled", "ticker": ticker, "reason": reason})
            if notify:
                _notify(
                    f"Сетап плотностей: снята заявка {ticker} "
                    f"{'BUY' if int(rec.get('direction') or 1) > 0 else 'SELL'} "
                    f"@{rec.get('entry')} — {reason}", cfg,
                )
    return events


def manage_positions(
    client: FinamClient,
    state: dict,
    cfg: dict,
    now: datetime,
    *,
    positions: list[dict] | None = None,
    orders: list[dict] | None = None,
    notify: bool = True,
) -> list[dict]:
    """Специальный трейлинг сетапа: +8 шагов -> SL в безубыток, TP +28."""
    events: list[dict] = []
    pos_list = positions if positions is not None else (client.positions() or [])
    actual = {norm_symbol(p.get("symbol") or ""): p for p in pos_list if (num(p.get("quantity"), 0.0) or 0.0) != 0}
    active_sltp = None
    if orders is not None:
        active_sltp = [o for o in orders if o.get("sltp_order") and
                       o.get("status") in {"ORDER_STATUS_NEW", "ORDER_STATUS_WATCHING",
                                           "ORDER_STATUS_PARTIALLY_FILLED", "ORDER_STATUS_PENDING"}]
    for symbol in list(state.get("positions") or {}):
        rec = state["positions"].get(symbol) or {}
        p = actual.get(symbol)
        if not p:
            ticker = str(rec.get("ticker") or symbol.split("@")[0]).upper()
            stop = float(rec.get("stop") or 0.0)
            short_closed = int(rec.get("direction") or 1) < 0
            last_closed = None
            try:
                last_closed = num(client.quote(symbol).get("last"))
            except Exception:  # noqa: BLE001
                last_closed = None
            if stop and _stop_breached(stop, last_closed, short_closed):
                state.setdefault("last_stop", {})[ticker] = now.isoformat()
            state["positions"].pop(symbol, None)
            events.append({"symbol": symbol, "event": "closed"})
            continue
        qty_raw = num(p.get("quantity"), 0.0) or 0.0
        short = int(rec.get("direction") or 1) < 0
        volume = abs(int(round(qty_raw)))
        if qty_raw == 0 or (short and qty_raw > 0) or (not short and qty_raw < 0):
            ticker = str(rec.get("ticker") or symbol.split("@")[0]).upper()
            stop = float(rec.get("stop") or 0.0)
            last_closed = num(p.get("current_price")) or None
            if stop and _stop_breached(stop, last_closed, short):
                state.setdefault("last_stop", {})[ticker] = now.isoformat()
            state["positions"].pop(symbol, None)
            events.append({"symbol": symbol, "event": "closed"})
            continue
        rec["quantity"] = volume
        tick = float(rec.get("tick") or cfg.get("tick") or 0.0)
        entry = float(rec.get("entry") or 0.0)
        direction = int(rec.get("direction") or 1)
        ticker = rec.get("ticker") or symbol.split("@")[0]
        if tick <= 0 or entry <= 0:
            continue
        last = None
        try:
            last = num(client.quote(symbol).get("last"))
        except Exception:  # noqa: BLE001
            last = None
        if not last:
            last = num(p.get("current_price")) or entry
        profit_ticks = (last - entry) / tick * direction
        close_side = "BUY" if short else "SELL"
        # Лучшая достигнутая цена (MFE): трейлинг должен успевать за ценой.
        best = float(rec.get("best_price") or 0.0)
        if best <= 0:
            best = entry
        if (direction > 0 and last > best) or (direction < 0 and last < best):
            best = last
        rec["best_price"] = best
        trigger_ticks = float(cfg.get("trail_trigger_ticks", 8))
        action = None
        if not rec.get("be_done") and profit_ticks >= trigger_ticks - 1e-9:
            action = "trailing_be"
            new_stop = _align(entry, tick)
            new_target = _align(entry + direction * float(cfg.get("trail_tp_ticks", 28)) * tick, tick)
            comment = "density trail +8 -> BE, TP +28"
        elif rec.get("be_done"):
            gap_ticks = max(1, int(cfg.get("trail_gap_ticks", 8)))
            min_improve = max(1, int(cfg.get("trail_min_improve_ticks", 2))) * tick
            old_stop = float(rec.get("stop") or 0.0)
            old_target = float(rec.get("target") or 0.0)
            cand_stop = _align(best - direction * gap_ticks * tick, tick)
            # Стоп не уходит хуже безубытка и не откатывается назад.
            if direction > 0:
                cand_stop = max(cand_stop, _align(entry, tick))
            else:
                cand_stop = min(cand_stop, _align(entry, tick))
            improvement = (cand_stop - old_stop) * direction
            if improvement + 1e-9 >= min_improve:
                action = "trailing_move"
                new_stop = cand_stop
                cand_target = _align(best + direction * gap_ticks * tick, tick)
                if direction > 0:
                    new_target = max(old_target, cand_target)
                else:
                    new_target = min(old_target, cand_target)
                comment = "density trailing stop by best price"
        if action:
            old_stop = float(rec.get("stop") or 0.0)
            old_target = float(rec.get("target") or 0.0)
            if active_sltp is None:
                try:
                    active_sltp = [o for o in client.active_orders() if o.get("sltp_order")]
                except Exception:  # noqa: BLE001
                    active_sltp = []
            old_orders = []
            for o in active_sltp or []:
                s = o.get("sltp_order") or {}
                if not s:
                    continue
                if norm_symbol(s.get("symbol") or "") != norm_symbol(symbol):
                    continue
                side = str(s.get("side") or "").upper()
                if (close_side == "SELL" and "SELL" in side) or (close_side == "BUY" and "BUY" in side):
                    old_orders.append(o)
            for o in old_orders:
                try:
                    client.cancel_order(o.get("order_id"))
                except Exception:  # noqa: BLE001
                    pass
            prot = _place_density_protection(
                client, symbol, short, volume, new_stop, new_target, tick, now,
                comment, cfg=cfg,
            )
            if prot.get("error"):
                # Пытаемся восстановить прежнюю защиту.
                restore = _place_density_protection(
                    client, symbol, short, volume, old_stop, old_target, tick, now,
                    "density trail restore", cfg=cfg,
                )
                rec["sltp_error"] = prot.get("error")
                rec["trail_attempts"] = int(rec.get("trail_attempts") or 0) + 1
                rec["trail_error_at"] = now.isoformat()
                if restore.get("order_id"):
                    rec["sltp_order_id"] = restore.get("order_id")
                    rec.pop("trail_restore_error", None)
                elif restore.get("error"):
                    rec["trail_restore_error"] = restore.get("error")
                _journal({
                    "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                    "status": "trail_error", "symbol": symbol, "ticker": ticker,
                    "attempts": rec["trail_attempts"],
                    "error": prot.get("error"), "restore": restore, "old_stop": old_stop,
                    "old_target": old_target, "new_stop": new_stop, "new_target": new_target,
                })
                if notify:
                    extra = (f"; восстановить старую защиту тоже не удалось: {restore['error']}"
                             if restore.get("error") else "")
                    _notify(f"⚠️ Сетап плотностей: не удалось передвинуть защиту {ticker}: "
                            f"{prot['error']}{extra}", cfg)
                events.append({"symbol": symbol, "event": "trail_error"})
                continue
            if action == "trailing_be":
                rec["be_done"] = True
                rec["trailed_at"] = now.isoformat()
            rec["stop"] = new_stop
            rec["target"] = new_target
            rec["sltp_order_id"] = prot.get("order_id")
            rec["trail_best_price"] = best
            rec.pop("sltp_error", None)
            rec.setdefault("plan", {})["stop"] = new_stop
            rec["plan"]["target"] = new_target
            event_name = "trailing_be" if action == "trailing_be" else "trailing_move"
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": event_name, "symbol": symbol, "ticker": ticker,
                "entry": entry, "last": last, "best": best,
                "profit_ticks": round(profit_ticks, 2),
                "old_stop": old_stop, "new_stop": new_stop,
                "old_target": old_target, "new_target": new_target,
                "sltp": prot,
                "plan": {"setup": "density", "entry": entry, "stop": new_stop, "target": new_target},
            })
            events.append({"symbol": symbol, "event": event_name})
            if notify:
                if action == "trailing_be":
                    _notify(
                        f"🔒 Сетап плотностей: {ticker} прошёл +{profit_ticks:.0f} шагов — "
                        f"SL в безубыток {new_stop}, TP сдвинут на {new_target}", cfg,
                    )
                else:
                    _notify(
                        f"🔒 Сетап плотностей: {ticker} подтянул защиту — "
                        f"SL {old_stop}→{new_stop}, TP {old_target}→{new_target} "
                        f"(лучшая {best})", cfg,
                    )
            continue
        # Защита могла не встать при филе — доливаем/повторяем.
        if active_sltp is None:
            try:
                active_sltp = [o for o in client.active_orders() if o.get("sltp_order")]
            except Exception:  # noqa: BLE001
                active_sltp = []
        have = 0
        for o in active_sltp or []:
            s = o.get("sltp_order") or {}
            if not s:
                continue
            if norm_symbol(s.get("symbol") or "") != norm_symbol(symbol):
                continue
            if int(num(s.get("quantity_sl"), 0.0) or 0) > 0:
                have += int(num(s.get("quantity_sl"), 0.0) or 0)
        if have < volume:
            stop = float(rec.get("stop") or 0.0)
            prot = _place_density_protection(
                client, symbol, short, volume - have, stop,
                float(rec.get("target") or 0.0), tick, now, "density setup top-up SL/TP",
                cfg=cfg,
            )
            if prot.get("order_id"):
                rec["sltp_order_id"] = prot.get("order_id")
                rec.pop("sltp_error", None)
                rec.pop("sltp_notified_error", None)
                rec.pop("emergency_close", None)
                rec.pop("emergency_close_order_id", None)
                rec.pop("emergency_close_at", None)
                events.append({"symbol": symbol, "event": "protection_topup"})
            else:
                rec["sltp_error"] = prot.get("error")
                if _stop_breached(stop, last, short):
                    # Позиция без защиты и цена уже за стопом — закрываем
                    # по рынку. Повторную заявку шлём не чаще раза в 2 минуты.
                    retry = True
                    at = rec.get("emergency_close_at")
                    if rec.get("emergency_close_order_id") and at:
                        try:
                            retry = (
                                now - datetime.fromisoformat(str(at))
                            ).total_seconds() >= 120
                        except Exception:  # noqa: BLE001
                            retry = True
                    if retry:
                        em = _emergency_close_position(
                            client, symbol, short, volume,
                            "защита не встала, стоп пробит",
                        )
                        rec["emergency_close"] = em
                        if em.get("order_id"):
                            rec["emergency_close_order_id"] = em["order_id"]
                            rec["emergency_close_at"] = now.isoformat()
                        state.setdefault("last_stop", {})[str(ticker).upper()] = now.isoformat()
                        _journal({
                            "ts": now.isoformat(), "action": "autotrade",
                            "strategy": "density", "status": "emergency_close",
                            "symbol": symbol, "ticker": ticker,
                            "direction": direction, "quantity": volume,
                            "entry": entry, "stop": stop, "last": last,
                            "reason": "защита не встала, стоп пробит",
                            "sltp_error": prot.get("error"), "order": em,
                        })
                        events.append({
                            "symbol": symbol, "event": "emergency_close",
                            "order": em,
                        })
                        if notify:
                            if em.get("order_id"):
                                _notify(
                                    f"🚨 Сетап плотностей: {ticker} без защиты, "
                                    f"стоп {stop} пробит (last {last}) — закрываю "
                                    f"по рынку {volume} шт (заявка {em.get('order_id')})",
                                    cfg,
                                )
                            else:
                                _notify(
                                    f"🚨 Сетап плотностей: {ticker} без защиты, "
                                    f"стоп {stop} пробит (last {last}), закрыть "
                                    f"по рынку не удалось: {em.get('error')}", cfg,
                                )
                    else:
                        events.append({
                            "symbol": symbol, "event": "emergency_close_pending",
                        })
                else:
                    err_text = str(prot.get("error"))
                    if notify and rec.get("sltp_notified_error") != err_text:
                        _notify(
                            f"⚠️ Сетап плотностей: у {ticker} не встала защита "
                            f"({prot.get('error')}), повторим на следующем скане",
                            cfg,
                        )
                    rec["sltp_notified_error"] = err_text
                    events.append({"symbol": symbol, "event": "protection_error"})
    return events


# ---------------------------------------------------------------------------
# Размещение новых заявок
# ---------------------------------------------------------------------------
def _blocked_symbols(state: dict, positions: list[dict], active_orders: list[dict]) -> set[str]:
    blocked: set[str] = set()
    for oid, rec in (state.get("pending") or {}).items():
        sym = norm_symbol(rec.get("symbol") or rec.get("ticker") or "")
        if sym:
            blocked.add(sym)
    for sym in (state.get("positions") or {}):
        blocked.add(norm_symbol(sym))
    for p in positions or []:
        sym = norm_symbol(p.get("symbol") or "")
        if sym and (num(p.get("quantity"), 0.0) or 0.0) != 0:
            blocked.add(sym)
    for o in active_orders or []:
        if o.get("sltp_order"):
            continue
        body = o.get("order") or {}
        sym = body.get("symbol")
        if sym and o.get("status") in {"ORDER_STATUS_NEW", "ORDER_STATUS_PARTIALLY_FILLED",
                                       "ORDER_STATUS_PENDING"}:
            blocked.add(norm_symbol(sym))
    return blocked


def place_orders(
    client: FinamClient,
    state: dict,
    candidates: list[dict],
    cfg: dict,
    now: datetime,
    *,
    account: dict,
    positions: list[dict] | None = None,
    active_orders: list[dict] | None = None,
    root_cfg: dict | None = None,
    notify: bool = True,
    preflight_fn=None,
) -> list[dict]:
    """Разместить лучшие кандидаты в пределах 12 заявок / 120% депозита."""
    root_cfg = root_cfg or load_config()
    events: list[dict] = []
    if positions is None:
        positions = client.positions() or []
    if active_orders is None:
        active_orders = client.active_orders() or []
    equity = num(account.get("equity"), 0.0) or 0.0
    if equity <= 0:
        return events
    pending = state.setdefault("pending", {})
    limit_active = int(cfg.get("max_orders_active", 12))
    slots = max(0, int(cfg.get("max_new_per_scan", 10)))
    slots = min(slots, limit_active - len(pending))
    if slots <= 0:
        return events
    exposure_cap = float(cfg.get("max_total_exposure_pct", 120.0))
    exposure = planned_exposure_pct(account, state, active_orders)
    blocked = _blocked_symbols(state, positions, active_orders)
    today = _today(now)
    entries_today = state.setdefault("entries_today", {}).setdefault(today, {})
    cooldown_min = float(cfg.get("reentry_cooldown_min", 10))
    pause_min = float(cfg.get("pause_after_stop_min", 30.0))
    sector_limit = int(cfg.get("max_positions_per_sector", 2) or 0)
    sector_enabled = bool(cfg.get("sector_limit_enabled", True)) and sector_limit > 0
    dividend_enabled = bool(cfg.get("dividend_filter_enabled", True))
    dividend_days = int(cfg.get("dividend_guard_days", 3) or 0)
    meta: dict[str, dict] = {}
    if sector_enabled or (dividend_enabled and dividend_days > 0):
        wanted = _active_entry_tickers(state, positions, active_orders)
        wanted.update(str(c.get("ticker") or "").upper() for c in candidates)
        wanted.discard("")
        if wanted and META_PROVIDER is not None:
            try:
                meta.update(META_PROVIDER(sorted(wanted), now) or {})
            except Exception:  # noqa: BLE001 - фильтры fail-open
                pass
    sector_counts = (_sector_counts(state, positions, active_orders, meta,
                                    META_PROVIDER, now)
                     if sector_enabled else {})
    preflight_fn = preflight_fn or preflight
    pcfg = {
        **root_cfg,
        "max_price_deviation_pct": float(cfg.get("max_price_deviation_pct", 100.0)),
        "max_spread_pct": float(cfg.get("max_spread_pct", root_cfg.get("max_spread_pct", 0.4))),
        "max_order_value_rub": float(cfg.get("max_order_value_rub", 50000.0)),
        # Вход стоит на кластере, а не по лучшему bid/ask; глубина топ-5 не
        # показательна. Лимит 120% депозита допускает маржинальные заявки.
        "check_depth": False,
        "allow_margin": True,
    }
    for cand in candidates:
        if slots <= 0:
            break
        ticker = str(cand["ticker"]).upper()
        symbol = norm_symbol(ticker)
        if symbol in blocked:
            continue
        left = stop_cooldown_left(state, ticker, now, pause_min)
        if left > 0:
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": "skipped_stop_cooldown", "ticker": ticker,
                "minutes_left": round(left, 1),
            })
            continue
        last_cancel = state.get("last_cancel", {}).get(ticker)
        if last_cancel and cooldown_min > 0:
            try:
                dt = datetime.fromisoformat(str(last_cancel))
                if (now - dt).total_seconds() < cooldown_min * 60:
                    continue
            except ValueError:
                pass
        cand_meta = meta.get(ticker) or {}
        if dividend_enabled and dividend_days > 0 and market_filters.dividend_gap_soon(
                cand_meta, now, dividend_days):
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": "skipped_dividend_gap", "ticker": ticker,
                "meta": cand_meta,
            })
            continue
        sector = str(cand_meta.get("sector") or "").strip().lower()
        if sector_enabled and sector and sector_counts.get(sector, 0) >= sector_limit:
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": "skipped_sector_correlation", "ticker": ticker,
                "sector": sector, "sector_positions": sector_counts.get(sector, 0),
                "limit": sector_limit,
            })
            continue
        plan = cand.get("plan") or {}
        entry = float(plan.get("entry") or 0.0)
        stop = float(plan.get("stop") or 0.0)
        target = float(plan.get("target") or 0.0)
        tick = float(cand.get("tick") or 0.0)
        lotsize = int(cand.get("lotsize") or 1)
        if entry <= 0 or stop <= 0 or target <= 0 or tick <= 0:
            continue
        lots = size_lots(
            equity, entry, lotsize, float(cfg.get("size_pct_of_equity", 10.0)),
            float(cfg.get("max_order_value_rub", 50000.0)),
        )
        if lots <= 0:
            continue
        quantity = lots * lotsize
        value = quantity * entry
        if value < float(cfg.get("min_position_value_rub", 2000.0)):
            continue
        if exposure + value / equity * 100.0 > exposure_cap + 1e-9:
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": "skipped_exposure", "ticker": ticker,
                "value": round(value, 2), "exposure_pct": exposure,
                "cap": exposure_cap,
            })
            continue
        direction = int(plan.get("direction") or (1 if cand.get("side") == "bids" else -1))
        order_side = "BUY" if direction > 0 else "SELL"
        verdict = preflight_fn(
            client, symbol, order_side, quantity, round(entry, 6),
            order_type="ORDER_TYPE_LIMIT", cfg=pcfg, now=now,
            allow_short=direction < 0,
        )
        if not verdict.ok:
            reason = [c.detail for c in verdict.failures]
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": "blocked", "ticker": ticker, "side": order_side,
                "entry": entry, "quantity": quantity, "reason": reason,
                "card": verdict.card,
            })
            events.append({"event": "blocked", "ticker": ticker, "reason": reason})
            continue
        try:
            order = client.place_order(
                symbol, order_side, quantity, order_type="ORDER_TYPE_LIMIT",
                limit_price=round(entry, 6), comment="density setup",
            )
        except Exception as exc:  # noqa: BLE001
            _journal({
                "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                "status": "error", "ticker": ticker, "side": order_side,
                "error": f"{type(exc).__name__}: {exc}",
            })
            events.append({"event": "error", "ticker": ticker, "error": str(exc)})
            continue
        oid = str(order.get("order_id") or "")
        order_status = str(order.get("status") or "")
        executed = num(order.get("executed_quantity"), 0.0) or 0.0
        if not oid:
            events.append({"event": "error", "ticker": ticker, "error": "нет order_id"})
            continue
        rec = {
            "order_id": oid,
            "symbol": symbol,
            "ticker": ticker,
            "name": cand.get("name"),
            "side": cand.get("side"),
            "ticker_side": cand.get("side"),
            "order_side": order_side,
            "direction": direction,
            "quantity": quantity,
            "lots": lots,
            "lotsize": lotsize,
            "entry": entry,
            "stop": stop,
            "target": target,
            "tick": tick,
            "anchor_price": float((plan.get("cluster") or {}).get("anchor_price") or 0.0),
            "anchor_qty": float((plan.get("cluster") or {}).get("anchor_qty") or 0.0),
            "cluster": plan.get("cluster"),
            "entry_offset_ticks": plan.get("entry_offset_ticks"),
            "stop_ticks": plan.get("stop_ticks"),
            "take_ticks": plan.get("take_ticks"),
            "score": cand.get("score"),
            "score_parts": cand.get("score_parts"),
            "atr_ticks": cand.get("atr_ticks"),
            "h1": cand.get("h1"),
            "d1": cand.get("d1"),
            "value_rub": round(value, 2),
            "placed_at": now.isoformat(),
            "status": "active",
            "order_status": order_status,
        }
        pending[oid] = rec
        blocked.add(symbol)
        slots -= 1
        exposure += value / equity * 100.0
        entries_today[ticker] = entries_today.get(ticker, 0) + 1
        if sector:
            sector_counts[sector] = sector_counts.get(sector, 0) + 1
        _journal({
            "ts": now.isoformat(), "action": "autotrade", "strategy": "density",
            "status": "placed", "order_id": oid, "symbol": symbol,
            "ticker": ticker, "side": order_side, "quantity": quantity,
            "lots": lots, "entry": entry, "stop": stop, "target": target,
            "order_status": order_status, "score": cand.get("score"),
            "score_parts": cand.get("score_parts"), "atr_ticks": cand.get("atr_ticks"),
            "cluster": plan.get("cluster"), "plan": plan,
        })
        events.append({"event": "placed", "ticker": ticker, "order_id": oid,
                       "side": order_side, "entry": entry, "quantity": quantity})
        if notify:
            _notify(
                f"📌 Сетап плотностей: заявка {ticker} {order_side} {quantity} шт "
                f"@{entry} (SL {stop}, TP {target}, score {cand.get('score')})", cfg,
            )
        if executed > 0 and (order_status == "ORDER_STATUS_FILLED" or executed >= quantity):
            pending.pop(oid, None)
            open_position(client, state, {**rec, "order_id": oid}, int(round(executed)), now, cfg, notify=notify)
            events.append({"event": "filled_immediately", "ticker": ticker, "order_id": oid})
    return events


# ---------------------------------------------------------------------------
# Оркестрация и CLI
# ---------------------------------------------------------------------------
def state_summary(state: dict | None = None) -> str:
    state = state or load_state()
    pending = state.get("pending") or {}
    positions = state.get("positions") or {}
    lines = [f"Сетап плотностей: активных заявок {len(pending)}, открытых позиций {len(positions)}"]
    for oid, rec in pending.items():
        lines.append(
            f"  заявка {rec.get('ticker')} {rec.get('order_side')} {rec.get('quantity')} "
            f"@{rec.get('entry')} (SL {rec.get('stop')} / TP {rec.get('target')})"
        )
    for sym, rec in positions.items():
        lines.append(
            f"  позиция {rec.get('ticker')} {'лонг' if int(rec.get('direction') or 1) > 0 else 'шорт'} "
            f"{rec.get('quantity')} @ {rec.get('entry')} (SL {rec.get('stop')} / TP {rec.get('target')}"
            f"{', BE' if rec.get('be_done') else ''})"
        )
    scan = state.get("last_scan") or {}
    top = scan.get("top") or []
    if top:
        lines.append(f"  последний скан {scan.get('generated_at')}: " + ", ".join(
            f"{c.get('ticker')} {c.get('side')} score={c.get('score')}" for c in top[:5]
        ))
    return "\n".join(lines)


def run_once(
    client: FinamClient | None = None,
    root_cfg: dict | None = None,
    cfg: dict | None = None,
    now: datetime | None = None,
    *,
    dry_run: bool = False,
    notify: bool = True,
    scan_fn=None,
    orderbook_fn=None,
    state_path: Path | None = None,
) -> dict:
    root_cfg = root_cfg or load_config()
    cfg = cfg or load_density_config(root_cfg)
    now = (now or datetime.now(MSK)).astimezone(MSK)
    state = load_state(state_path)
    out: dict = {"ts": now.isoformat(), "events": []}
    if dry_run:
        equity = 0.0
        if client is not None:
            try:
                equity = client.equity()
            except Exception:  # noqa: BLE001
                equity = 0.0
        cands = (scan_fn or scan_market)(cfg, now, equity)
        out["candidates"] = cands
        return out
    if client is None:
        client = FinamClient()
    notify = bool(notify and cfg.get("notify_telegram", True))
    try:
        orders = client.orders()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"orders: {type(exc).__name__}: {exc}"
        _journal({"ts": now.isoformat(), "action": "autotrade", "strategy": "density",
                  "status": "api_error", "error": out["error"]})
        return out
    out["events"].extend(reconcile_pending(
        client, state, cfg, now, orders=orders,
        orderbook_fn=orderbook_fn, notify=notify,
    ))
    record_stop_times(state, orders, now)
    try:
        account = client.account()
        positions = client.positions()
        active_orders = client.active_orders()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"account: {type(exc).__name__}: {exc}"
        save_state(state, state_path)
        return out
    out["events"].extend(manage_positions(
        client, state, cfg, now, positions=positions, orders=active_orders, notify=notify,
    ))
    equity = num(account.get("equity"), 0.0) or 0.0
    session_now, _ = pretrade._session_state(now, root_cfg)
    daily_pnl = _daily_realized_pnl(client, now) if session_now == "main" else None
    out["daily_realized_pnl"] = daily_pnl
    allowed, reason = entries_allowed(root_cfg, cfg, now, equity=equity, daily_pnl=daily_pnl)
    out["entries_allowed"] = allowed
    out["entries_reason"] = reason
    if allowed:
        # После возможных филов/смен перечитаем позиции и активные заявки.
        try:
            account = client.account()
            positions = client.positions()
            active_orders = client.active_orders()
        except Exception:  # noqa: BLE001
            pass
        slots_left = (
            int(cfg.get("max_orders_active", 12)) - len(state.get("pending") or {})
        )
        if slots_left <= 0:
            cands = []
            out["events"].append({"event": "no_slots", "active_orders": len(state.get("pending") or {})})
            out["exposure_pct"] = planned_exposure_pct(account, state, active_orders)
            out["summary"] = state_summary(state)
            save_state(state, state_path)
            return out
        cands = (scan_fn or scan_market)(cfg, now, num(account.get("equity"), 0.0) or 0.0)
        out["candidates"] = cands
        out["exposure_pct"] = planned_exposure_pct(account, state, active_orders)
        if cands:
            out["events"].extend(place_orders(
                client, state, cands, cfg, now, account=account,
                positions=positions, active_orders=active_orders,
                root_cfg=root_cfg, notify=notify,
            ))
        state["last_scan"] = {
            "generated_at": now.isoformat(),
            "top": [
                {
                    "ticker": c.get("ticker"), "side": c.get("side"),
                    "direction": c.get("direction"), "score": c.get("score"),
                    "entry": (c.get("plan") or {}).get("entry"),
                    "stop": (c.get("plan") or {}).get("stop"),
                    "target": (c.get("plan") or {}).get("target"),
                    "value_rub": c.get("value_rub"),
                    "total_ratio": c.get("total_ratio"),
                    "atr_ticks": c.get("atr_ticks"),
                    "score_parts": c.get("score_parts"),
                }
                for c in cands
            ],
        }
        p = Path(SCAN_FILE)
        _atomic_write_json(p, state["last_scan"])
    out["summary"] = state_summary(state)
    save_state(state, state_path)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Автоторговля сетапом плотностей стакана")
    parser.add_argument("--dry-run", action="store_true", help="только скан и рейтинг, без заявок")
    parser.add_argument("--equity", type=float, default=0.0, help="equity для dry-run")
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = load_config()
    cfg = load_density_config(root)
    if args.dry_run:
        now = datetime.now(MSK)
        equity = args.equity
        client = None
        if not equity:
            try:
                client = FinamClient()
                equity = client.equity()
            except Exception:  # noqa: BLE001 - dry-run работает и без Finam
                equity = 0.0
        cands = scan_market(cfg, now, equity)
        if args.json:
            print(json.dumps(cands, ensure_ascii=False, indent=2))
        else:
            print(f"Сетап плотностей: dry-run {now:%Y-%m-%d %H:%M MSK}, equity {equity:,.2f} ₽, "
                  f"кандидатов {len(cands)}")
            for i, c in enumerate(cands, 1):
                p = c["plan"]
                parts = c.get("score_parts") or {}
                print(
                    f"{i:2}. {c['ticker']:7} {c['side']:4} score {c['score']:5.1f} "
                    f"entry {p['entry']:.4g} stop {p['stop']:.4g} target {p['target']:.4g} "
                    f"({p['stop_ticks']:.0f}/{p['take_ticks']} шагов, off {p['entry_offset_ticks']}) "
                    f"vol {c['value_rub']/1e6:.2f} млн ₽ ratio {c['total_ratio']:.1f} "
                    f"ATR10 {c.get('atr_ticks')} шагов "
                    f"parts abs={parts.get('abs_volume')} rel={parts.get('rel_volume')} "
                    f"atr={parts.get('atr')} ctx={parts.get('context')}"
                )
        return 0
    result = run_once(notify=not args.no_telegram)
    if result.get("error"):
        print(f"Сетап плотностей: ошибка — {result['error']}")
        return 3
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(result.get("summary") or state_summary())
        for ev in result.get("events") or []:
            print(f"  событие: {ev}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
