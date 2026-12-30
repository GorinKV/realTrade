#!/usr/bin/env python3
"""Контроль открытых сделок: текущие цены, PnL и наличие защитных заявок.

Два режима запуска (cron):
  * `--futures-only` — каждую минуту: стопы/тейки/трейлинг фьючерсов;
  * `--stocks-only` — каждые 30 минут: стопы/тейки/трейлинг акций.
Без флагов выполняется всё сразу (ручной запуск).

Смотрит /accounts/{id}/orders и позиции, печатает карточку по каждой позиции.
Если позиция без SL/TP — пишет «РИСК: без защиты».

Правила (от пользователя):
  - стопы ставятся на акциях: лонги и шорты равноправны (лонг закрывается
    SELL-стопом ниже входа, шорт — BUY-стопом выше входа);
  - проверка акций каждые 30 минут: вся ли позиция покрыта SL (доливаем недостающее);
  - тейк-профит — вход ± 2.5 дневных ATR (ATR% из истории MOEX ISS);
    TP доливается, если его нет, и переставляется, если уровень устарел;
  - при прибыли > 1% SL переносится в безубыток (вход);
  - далее каждый 1% прибыли стоп трейлится на 1% прибыли;
  - при прибыли > aggressive_from (3%) стоп ставится на aggressive_trail_frac (0.5%)
    от текущей цены — агрессивный трейлинг.
"""
import argparse
import json
import math
import time
from pathlib import Path

import futures_rules
import screener
from finam_client import FinamClient, norm_symbol, num
from pretrade import load_config

# Отметки «сервис жив» для Пантеона, отдельно по режимам: по mtime считается
# trade_service_up{component="stops_futures"|"stops_stocks"} (см. trade_metrics.py).
# Раздельные файлы нужны, чтобы падение минутного фьючерсного cron не маскировалось
# свежим акционным heartbeat (и наоборот).
HEARTBEAT_FILES = {
    "futures": Path(__file__).with_name("control_positions_futures.heartbeat"),
    "stocks": Path(__file__).with_name("control_positions_stocks.heartbeat"),
}

AGGRESSIVE_PROFIT_PCT = 3.0
AGGRESSIVE_TRAIL_FRAC = 0.005
STOP_LOSS_FRAC = 0.005  # аварийный стоп 0.5% от цены, если плана сделки нет
JOURNAL = Path(__file__).with_name("trades_journal.jsonl")
DENSITY_STATE_FILE = Path(__file__).with_name("density_state.json")
TAKE_PROFIT_ATR = 2.5  # тейк-профит: вход + 2.5 дневных ATR
TP_REPLACE_TOLERANCE = 0.02  # TP переставляем, если уровень отличается больше чем на 2%
# Стоп-заявка при срабатывании превращается в лимитную по этой цене (SELL ниже
# стопа, BUY выше). Без лимита брокер шлёт рыночную заявку, а по части бумаг
# (BAZA: «Market orders are not permitted») она отклоняется — стоп не работает.
SL_LIMIT_SLIPPAGE_FRAC = 0.05
# Фьючерсы: ценовой коридор биржи уже, чем 5% — лимит стопа на 5% выше
# уровня отклонялся с «(10032) Цена заявки вне лимита» (GNH7 17.12).
FUTURES_SL_LIMIT_SLIPPAGE_FRAC = 0.005
# Не переставляем стоп ради улучшения меньше 0.15%: иначе каждые 30 минут
# отмена+новая заявка, разрывы в защите и десятки отклонённых заявок.
TRAIL_MIN_IMPROVE_FRAC = 0.0015
# Фьючерсы: правило вынесено в futures_rules (SL в пунктах контракта,
# TP = 1.5 × SL, при прибыли в размер SL — безубыток и TP на 2R).
FUTURES_TP_R = futures_rules.TP_R
FUTURES_BE_R = futures_rules.BE_R
FUTURES_TP_R_AFTER_BE = futures_rules.TP_R_AFTER_BE
# ATR% кэшируется на диск: дневные бары меняются раз в сутки, а история MOEX
# по каждой бумаге — отдельный HTTP-запрос. Без кэша прогон тянул историю по
# всей доске TQBR (463 бумаги, ~42 с) и при тормозах MOEX мог висеть час,
# держа общий flock: 17.12 из-за этого минутные фьючерсные запуски не писали
# heartbeat с 03:05 до 04:20, а плитка «Стопы акций» гасла с 03:25 до 04:35.
ATR_CACHE_FILE = Path(__file__).with_name("atr_cache.json")
ATR_CACHE_TTL = 12 * 3600
ATR_FETCH_TIMEOUT = 10.0
ATR_FETCH_RETRIES = 2
_ATR_CACHE: dict[str, float] | None = None
MOEX_INDEX = "RTSI@MISX"
MOEX_TIGHTEN_FRACTION = 0.003  # при падении индекса стопы ужесточиваются до этой дистанции


def index_change_pct(c: FinamClient) -> float | None:
    """Дневная процентная изменение индекса МосБиржи (RTSI@MISX); None если нет данных."""
    try:
        q = c.quote(MOEX_INDEX) or {}
    except Exception:
        return None
    last = num(q.get("last"))
    open_ = num(q.get("open"))
    if not last or not open_ or open_ <= 0:
        return None
    return (last / open_ - 1.0) * 100.0


def _trail_params(cfg: dict | None = None) -> tuple[float, float]:
    """(агрессивный порог прибыли в %, агрессивный отступ от цены в долях)."""
    cfg = cfg or load_config()
    stocks = ((cfg.get("trailing") or {}).get("stocks") or {})
    return (
        float(stocks.get("aggressive_from_profit_pct") or AGGRESSIVE_PROFIT_PCT),
        float(stocks.get("aggressive_trail_frac") or AGGRESSIVE_TRAIL_FRAC),
    )


def _sl_orders_by_symbol(orders) -> dict[str, list[dict]]:
    """Активные SLTP-заявки по символам: {sym: [{order_id, qty, sl}]}.

    У одной позиции может быть несколько SLTP (например, докупали после
    установки стопа), поэтому символ собирается списком, а не перезаписывается.
    """
    out: dict[str, list[dict]] = {}
    for o in orders or []:
        s = o.get("sltp_order") or {}
        sym = s.get("symbol")
        if not sym:
            continue
        out.setdefault(norm_symbol(sym), []).append({
            "order_id": o.get("order_id"),
            "side": s.get("side") or "",
            "qty": int(num(s.get("quantity_sl"), 0) or 0),
            "sl": num(s.get("sl_price")) or 0.0,
            "tp_qty": int(num(s.get("quantity_tp"), 0) or 0),
            "tp": num(s.get("tp_price")) or 0.0,
            "limit": num(s.get("limit_price")) or 0.0,
        })
    return out


def _is_short(qty: float | int | None) -> bool:
    """Шорт: отрицательное количество в позиции."""
    return (num(qty, 0.0) or 0.0) < 0


def _protect_side(short: bool) -> str:
    """Чем закрываем позицию: лонг продаём, шорт покупаем."""
    return "SIDE_BUY" if short else "SIDE_SELL"


def _order_side(order: dict) -> str:
    """Сторона защитной заявки; у старых записей поля нет — считаем лонгом."""
    return order.get("side") or "SIDE_SELL"


def _fresh_last(c: FinamClient, sym: str, fallback: float | None = None) -> float | None:
    """Последняя цена из свежей котировки, иначе из позиции.

    Позиция отдаёт цену с задержкой: по ней стоп иногда считался выше рынка,
    и брокер отклонял его как мгновенно сработавший маркет.
    """
    try:
        last = num((c.quote(sym) or {}).get("last"))
        if last:
            return last
    except Exception:  # noqa: BLE001 - котировка не должна ломать контроль
        pass
    return fallback


_TICK_CACHE: dict[str, float] = {}


def _tick_size(c: FinamClient, sym: str) -> float:
    """Шаг цены бумаги: min_step * 10^-decimals (CNRU: 2, 1 -> 0.2)."""
    if sym not in _TICK_CACHE:
        try:
            tick = futures_rules.tick_size(c.asset(sym))
        except Exception:  # noqa: BLE001 - без шага считаем 0.01
            tick = 0.01
        _TICK_CACHE[sym] = tick or 0.01
    return _TICK_CACHE[sym]


def _sl_limit_price(c: FinamClient, sym: str, sl_price: float, side: str) -> float:
    """Лимитная цена заявки, которая уйдёт при срабатывании стопа.

    Лонг (SELL): ниже стопа, шорт (BUY): выше — чтобы заявка точно исполнилась.
    Цена выравнивается по шагу бумаги: иначе брокер отвечает
    «{37} Invalid value for field: SLPrice».
    """
    tick = _tick_size(c, sym)
    slippage = (FUTURES_SL_LIMIT_SLIPPAGE_FRAC if sym.upper().endswith("@RTSX")
                else SL_LIMIT_SLIPPAGE_FRAC)
    if side == "SIDE_BUY":
        cand = max(sl_price * (1.0 + slippage), sl_price + tick)
        cand = math.ceil(cand / tick - 1e-9) * tick
        if cand <= sl_price:
            cand += tick
    else:
        cand = min(sl_price * (1.0 - slippage), sl_price - tick)
        cand = math.floor(cand / tick + 1e-9) * tick
        if cand >= sl_price:
            cand -= tick
    return round(cand, 6)


def _load_atr_cache() -> dict[str, float]:
    """ATR% с диска, если кэш не старше ATR_CACHE_TTL."""
    try:
        data = json.loads(ATR_CACHE_FILE.read_text(encoding="utf-8"))
        if time.time() - float(data.get("saved_at") or 0) > ATR_CACHE_TTL:
            return {}
        return {str(k): float(v) for k, v in (data.get("atr") or {}).items() if v}
    except (OSError, ValueError, TypeError):
        return {}


def _save_atr_cache(cache: dict[str, float]) -> None:
    """Атомарно сохранить ATR%, чтобы параллельный прогон не прочитал половину."""
    tmp = ATR_CACHE_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(
            json.dumps({"saved_at": time.time(), "atr": cache}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(ATR_CACHE_FILE)
    except OSError:
        pass


def _atr_pct_map(tickers: list[str] | None = None) -> dict[str, float]:
    """ATR% по бумагам: кэш в памяти и на диске, запрос только по недостающим.

    tickers=None — запросить всю доску (для ручных сценариев); обычный вызов
    передаёт тикеры открытых позиций, чтобы не тянуть 463 бумаги.
    """
    global _ATR_CACHE
    if _ATR_CACHE is None:
        _ATR_CACHE = _load_atr_cache()
    wanted = None if tickers is None else list(dict.fromkeys(
        (t or "").split("@")[0].upper() for t in tickers if t
    ))
    missing = wanted if wanted is None else [t for t in wanted if t not in _ATR_CACHE]
    if wanted is not None and not missing:
        return _ATR_CACHE
    try:
        hist = screener.fetch_history(
            tickers=missing, timeout=ATR_FETCH_TIMEOUT, retries=ATR_FETCH_RETRIES
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ATR: история MOEX недоступна ({exc}) — беру кэш, TP не переставляем")
        return _ATR_CACHE
    for sec, rows in hist.items():
        if not rows:
            continue
        atr = screener.day_stats(rows)["atr_pct"]
        if atr:
            _ATR_CACHE[sec] = atr
    _save_atr_cache(_ATR_CACHE)
    return _ATR_CACHE


def atr_pct_for(symbol: str) -> float | None:
    """Дневной ATR% бумаги по её тикеру; None, если данных нет."""
    sec = (symbol or "").split("@")[0].upper()
    if not sec:
        return None
    return _atr_pct_map([sec]).get(sec)


def warm_atr_for_positions(c: FinamClient) -> None:
    """Заранее загрузить ATR% по бумагам из позиций — одним батчем.

    Тогда place_stops_for_unprotected/place_take_profits читают ATR из кэша,
    а не делают по запросу на каждую бумагу.
    """
    try:
        positions = c.positions() or []
    except Exception:  # noqa: BLE001
        return
    tickers = [
        norm_symbol(p.get("symbol") or "")
        for p in positions
        if abs(int(num(p.get("quantity")) or 0)) > 0
    ]
    if tickers:
        _atr_pct_map(tickers)


def density_position_symbols(state_path: Path | None = None) -> set[str]:
    """Символы открытых позиций сетапа плотностей (у них свой трейлинг +8→BE/TP+28).

    Общий трейлинг акций (1% → безубыток и агрессивный >3%) и пересчёт TP
    по 2.5 ATR к этим позициям не применяются: правило сетапа фиксирует
    SL на безубытке и TP +28 шагов после прохода +8 шагов и дальше не трейлит.
    """
    path = state_path or DENSITY_STATE_FILE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    positions = state.get("positions") if isinstance(state, dict) else None
    if not isinstance(positions, dict):
        return set()
    return {norm_symbol(sym) for sym in positions if sym}


def plan_levels_from_journal(symbol: str, journal: Path | None = None) -> dict | None:
    """Последний план автоторговли по символу: {'stop': ..., 'target': ...}.

    Если заявка исполнилась, а защиту поставить не успели, контроль позиций
    берёт стоп из плана сделки (1.2 ATR), а не аварийный STOP_LOSS_FRAC 0.5%.
    """
    path = journal or JOURNAL
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-200:]
    except OSError:
        return None
    sym = norm_symbol(symbol)
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("action") != "autotrade":
            continue
        if norm_symbol(row.get("symbol") or "") != sym:
            continue
        plan = row.get("plan") or {}
        stop, target = num(plan.get("stop")), num(plan.get("target"))
        if stop or target:
            return {"stop": stop, "target": target, "setup": plan.get("setup"), "ts": row.get("ts")}
    return None


def _tp_target(entry: float | None, last: float | None, symbol: str | None = None,
               short: bool = False) -> float | None:
    """Тейк = вход ± 2.5 ATR (лонг вверх, шорт вниз); если ATR нет или цель уже достигнута — не ставим."""
    if not entry or entry <= 0 or not last or not symbol:
        return None
    atr_pct = atr_pct_for(symbol)
    if not atr_pct:
        return None
    if short:
        tp = round(entry * (1.0 - TAKE_PROFIT_ATR * atr_pct / 100.0), 4)
        return tp if tp < last * 0.999 else None
    tp = round(entry * (1.0 + TAKE_PROFIT_ATR * atr_pct / 100.0), 4)
    return tp if tp > last * 1.001 else None


def _place_protection(c: FinamClient, sym: str, qty: int, last: float,
                      sl_price: float | None, tp_price: float | None,
                      comment: str, side: str = "SIDE_SELL") -> bool:
    """Ставит SL+TP на qty, перебирая округления цен под шаг тикера."""
    last_exc: Exception | None = None
    tick = _tick_size(c, sym)
    sl_cands = ([None] if not sl_price
                else (_ladder(sl_price, last, side, tick) or [sl_price]))
    tp_cands = ([None] if not tp_price
                else (_tp_ladder(tp_price, last, side, tick) or [tp_price]))
    for cand_tp in tp_cands:
        for cand_sl in sl_cands:
            try:
                if cand_sl:
                    limit = _sl_limit_price(c, sym, cand_sl, side)
                elif cand_tp:
                    # TP-заявка тоже должна уходить лимитом: маркет по BAZA/CNRU запрещён
                    limit = _sl_limit_price(c, sym, cand_tp, side)
                else:
                    limit = None
                c.place_sltp(sym, side, qty, sl_price=cand_sl,
                             tp_price=cand_tp, sl_limit_price=limit,
                             comment=comment)
                sl_note = f"SL {cand_sl:.4f}" if cand_sl else "SL —"
                tp_note = f"TP {cand_tp:.4f}" if cand_tp else "TP —"
                lim_note = f" (лимит {limit})" if limit else ""
                print(f"{sym}: {sl_note} / {tp_note}{lim_note} на {qty} шт ({comment})")
                return True
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
    print(f"{sym}: не удалось выставить защиту: {last_exc}")
    return False


def _aligned_ladder_candidates(price: float, tick: float | None) -> list[float]:
    """Кандидаты цены: при известном шаге — только кратные шагу, иначе старые округления."""
    if tick and tick > 0:
        raw = [
            round(price / tick) * tick,
            math.floor(price / tick + 1e-9) * tick,
            math.ceil(price / tick - 1e-9) * tick,
            price,
        ]
        out: list[float] = []
        for cand in raw:
            k = cand / tick
            if abs(k - round(k)) > 1e-6:
                continue
            aligned = round(round(k) * tick, 6)
            if aligned > 0 and aligned not in out:
                out.append(aligned)
        return out
    return [price, round(price, 3), round(price, 2), round(price, 1)]


def _ladder(price: float, last: float, side: str = "SIDE_SELL",
            tick: float | None = None) -> list[float]:
    """Цена стопа, выровненная по шагу бумаги/фьючерса.

    API требует кратность шагу цены: прежние округления до 3/2/1 знака
    отклонялись «400 INVALID_ARGUMENT: SLActivationPrice» на фьючерсах с
    нестандартным шагом. Лонг (SIDE_SELL): стоп ниже рынка, шорт — выше.
    """
    out: list[float] = []
    for cand in _aligned_ladder_candidates(price, tick):
        ok = 0 < cand < last if side == "SIDE_SELL" else cand > last
        if cand not in out and ok:
            out.append(cand)
    return out


def _tp_ladder(price: float, last: float, side: str = "SIDE_SELL",
               tick: float | None = None) -> list[float]:
    """То же для тейка: лонг — выше рынка, шорт — ниже, иначе заявка исполнится сразу."""
    out: list[float] = []
    for cand in _aligned_ladder_candidates(price, tick):
        ok = cand > last * 1.0005 if side == "SIDE_SELL" else 0 < cand < last * 0.9995
        if cand not in out and ok:
            out.append(cand)
    return out


def _futures_points(cfg: dict, sym: str) -> float | None:
    """Размер стопа по фьючерсу в пунктах цены (trade_config.futures_stops)."""
    return futures_rules.stop_points(cfg, sym)


def _align(price: float, tick: float) -> float:
    """Округление цены до шага бумаги."""
    return futures_rules.align(price, tick)


def _trailed_by_script(cfg: dict, sym: str) -> bool:
    """Фьючерс ведёт trailing.py (есть в trade_config.trailing) — не трогаем.

    Иначе два менеджера будут спорить за одну позицию: trailing тянет стоп за
    лучшей ценой и TP не ставит, а manage_futures ставит SL/TP от входа.
    """
    trailing = (cfg or {}).get("trailing") or {}
    ticker = (sym or "").split("@")[0].upper()
    for key, value in trailing.items():
        if str(key).startswith("_") or not isinstance(value, dict):
            continue
        if ticker == str(key).upper():
            return True
    return False


def manage_futures(c: FinamClient) -> set[str]:
    """Фьючерсы: SL/TP в пунктах, безубыток и сдвиг TP по правилу владельца.

    - SL = вход ∓ N пунктов, TP = вход ± 1.5N;
    - прибыль строго больше N пунктов (первый тик сверх 1R: GN 15.1 = 151 пп):
      SL = вход (безубыток), TP = вход ± 2N
      (сдвиг на половину переноса стопа — 0.5N).
    """
    cfg = load_config()
    touched: set[str] = set()
    orders_map = _sl_orders_by_symbol(c.active_orders())
    for p in c.positions() or []:
        qty = int(num(p.get("quantity")) or 0)
        if not qty:
            continue
        sym = norm_symbol(p.get("symbol") or "")
        points = _futures_points(cfg, sym)
        if not points or _trailed_by_script(cfg, sym):
            continue
        short = qty < 0
        volume = abs(qty)
        want = _protect_side(short)
        entry = num(p.get("average_price")) or 0.0
        last = _fresh_last(c, sym, num(p.get("current_price")))
        if not entry or not last:
            continue
        tick = _tick_size(c, sym)
        offset = futures_rules.stop_offset(points, tick)
        step_pts = futures_rules.trail_step(cfg, sym)
        step = futures_rules.stop_offset(step_pts, tick) if step_pts else 0.0
        profit = (entry - last) if short else (last - entry)
        profit_ticks = profit / tick if tick else 0.0
        be_at = offset * FUTURES_BE_R
        orders = [o for o in orders_map.get(sym, []) if _order_side(o) == want]
        covered_sl = sum(o["qty"] for o in orders if o["sl"] > 0)
        covered_tp = sum(o["tp_qty"] for o in orders if o["tp"] > 0)
        cur_sl = (min((o["sl"] for o in orders if o["sl"] > 0), default=0.0) if short
                  else max((o["sl"] for o in orders if o["sl"] > 0), default=0.0))
        cur_tp = (min((o["tp"] for o in orders if o["tp"] > 0), default=0.0) if short
                  else max((o["tp"] for o in orders if o["tp"] > 0), default=0.0))
        # Первый сдвиг стопа — строго сверх 1R: при прибыли БОЛЬШЕ размера
        # стопа (GOLDM: 15.1 = 151 пп при стопе 15.0 = 150 пп).
        be = profit > be_at + 1e-9
        if not be and covered_sl == volume and cur_sl:
            # Безубыток не откатывается: цена вернулась к входу, но стоп уже
            # стоит на нём (или лучше) — значит 1R был пройден ранее. Без этого
            # TP отъезжал с 2R назад на 1.5R, и сделка закрывалась раньше правила
            # (шорт BRF7 15.12: TP 83.86 -> 84.01, выход на 1.5R вместо 2R).
            be = cur_sl <= entry + 1e-9 if short else cur_sl >= entry - 1e-9
        sl_target, tp_target = futures_rules.levels(entry, offset, short, breakeven=be)
        shift = futures_rules.trail_shift(profit, be_at, step) if step else 0.0
        if shift > 0:
            # шаг прибыли сверх 1R — стоп на шаг ближе, тейк остаётся на 2R
            sl_target = entry - shift if short else entry + shift
        sl_target = futures_rules.align(sl_target, tick)
        tp_target = futures_rules.align(tp_target, tick)
        if covered_sl == volume and cur_sl:
            # трейлинг только ужесточает: откат цены не отодвигает стоп назад
            sl_target = min(cur_sl, sl_target) if short else max(cur_sl, sl_target)
        sl_ok = covered_sl == volume and abs(cur_sl - sl_target) <= tick / 2 + 1e-9
        tp_ok = covered_tp == volume and abs(cur_tp - tp_target) <= tick / 2 + 1e-9
        if sl_ok and tp_ok:
            continue
        old = [o for o in orders if (o["sl"] > 0 or o["tp"] > 0) and o.get("order_id")]
        for o in old:
            c.cancel_order(o["order_id"])
        if shift > 0:
            comment = (f"фьючерс: трейлинг {shift / step:.0f}×{step_pts:g} пп "
                       f"(прибыль {profit_ticks:.0f} пп) — SL {sl_target:g}, TP 2R")
        elif be and profit > be_at + 1e-9:
            comment = (f"фьючерс: прибыль {profit_ticks:.0f} пп > {points:g} — "
                       f"SL в безубыток, TP 2R")
        elif be:
            comment = "фьючерс: SL уже в безубытке — TP 2R"
        else:
            comment = f"фьючерс: SL {points:g} пп, TP 1.5R"
        if _place_protection(c, sym, volume, last, sl_target, tp_target, comment, side=want):
            touched.add(sym)
        else:
            for o in old:
                try:
                    c.place_sltp(sym, _order_side(o), o["qty"],
                                 sl_price=o["sl"] or None, tp_price=o["tp"] or None,
                                 sl_limit_price=(_sl_limit_price(c, sym, o["sl"], _order_side(o))
                                                 if o["sl"] else None),
                                 comment="фьючерс (restore)")
                except Exception as exc:  # noqa: BLE001
                    print(f"{sym}: ВОССТАНОВИТЬ ЗАЩИТУ НЕ УДАЛОСЬ: {exc}")
    return touched


def _limit_far_enough(order: dict, side: str) -> bool:
    """Лимит стопа достаточно далеко от уровня, чтобы сработать при гэпе."""
    level = order.get("sl") or order.get("tp") or 0.0
    if order.get("limit", 0.0) <= 0 or level <= 0:
        return False
    dist = ((level - order["limit"]) if side == "SIDE_SELL"
            else (order["limit"] - level)) / level
    return dist >= SL_LIMIT_SLIPPAGE_FRAC * 0.9


def rearm_limit_stops(c: FinamClient, skip: set[str] | None = None) -> set[str]:
    """Переставляет уже стоящие SLTP, у которых нет лимитной цены.

    Стоп без limit_price при срабатывании уходит рыночной заявкой; по части
    бумаг (BAZA: «Market orders are not permitted») брокер её отклоняет, и
    позиция остаётся без защиты. Уровни SL/TP сохраняются — меняется только
    способ исполнения.
    """
    touched: set[str] = set()
    skip = skip or set()
    cfg = load_config()
    sl_map = _sl_orders_by_symbol(c.active_orders())
    for p in c.positions() or []:
        qty = int(num(p.get("quantity")) or 0)
        if not qty:
            continue
        short = qty < 0
        volume = abs(qty)
        sym = norm_symbol(p.get("symbol") or "")
        if sym in skip or _futures_points(cfg, sym):
            continue
        want = _protect_side(short)
        orders = [o for o in sl_map.get(sym, []) if _order_side(o) == want]
        if not orders or all(_limit_far_enough(o, want) for o in orders):
            continue
        covered = sum(o["qty"] for o in orders if o["sl"] > 0)
        tps = [o["tp"] for o in orders if o["tp"] > 0]
        if covered not in (0, volume) or (covered == 0 and not tps):
            continue  # неполное покрытие долечит place_stops_for_unprotected
        sl_cur = (min((o["sl"] for o in orders if o["sl"] > 0), default=0.0) if short
                  else max((o["sl"] for o in orders if o["sl"] > 0), default=0.0))
        tp_cur = (min(tps) if short else max(tps)) if tps else 0.0
        last = _fresh_last(c, sym, num(p.get("current_price")))
        if not last:
            continue
        old = [o for o in orders if o.get("order_id")]
        for o in old:
            c.cancel_order(o["order_id"])
        if _place_protection(c, sym, volume, last, sl_cur or None, tp_cur or None,
                             "re-arm: лимитная цена стопа", side=want):
            touched.add(sym)
        else:
            for o in old:
                try:
                    c.place_sltp(sym, _order_side(o), o["qty"],
                                 sl_price=o["sl"] or None, tp_price=o["tp"] or None,
                                 comment="re-arm (restore)")
                    print(f"{sym}: старая защита восстановлена (SL {o['sl']} / TP {o['tp']})")
                except Exception as exc:  # noqa: BLE001
                    print(f"{sym}: ВОССТАНОВИТЬ ЗАЩИТУ НЕ УДАЛОСЬ: {exc}")
    return touched


def trail_longs(c: FinamClient, skip: set[str] | None = None) -> set[str]:
    """Трейлинг лонгов и шортов: стоп только ужесточается, никогда не ослабляется.

    Возвращает символы, по которым защита уже переставлена в этом прогоне:
    следующие проходы их пропускают, иначе из-за задержки выдачи заявок
    ставился дубль на весь объём.
    """
    touched: set[str] = set()
    skip = skip or set()
    cfg = load_config()
    for p in c.positions() or []:
        qty = num(p.get("quantity"))
        if not qty:
            continue
        short = qty < 0
        volume = abs(int(qty))
        sym = norm_symbol(p.get("symbol") or "")
        if sym in skip or _futures_points(cfg, sym):
            continue
        entry = num(p.get("average_price"))
        last = _fresh_last(c, sym, num(p.get("current_price")))
        if not entry or not last:
            continue
        profit_pct = ((entry / last) - 1.0) * 100 if short else (last / entry - 1.0) * 100
        if profit_pct < 1.0:
            continue
        aggressive_from, aggressive_trail = _trail_params()
        market_tighten = (index_change_pct(c) or 0.0) < 0.0  # индекс падает -> стоп строже
        if profit_pct > aggressive_from:
            # Агрессивный трейлинг: стоп в aggressive_trail от текущей цены
            dist = aggressive_trail
            if market_tighten:
                dist = min(dist, MOEX_TIGHTEN_FRACTION)  # индекс падает -> стоп поменьше (построже)
            target_sl = last * (1.0 + dist) if short else last * (1.0 - dist)
        else:
            # Классический трейлинг: стоп = вход ± (прибыль - 1)% -> в безубыток при >1%.
            # При падении индекса не откатываем стоп к входу: это ослабляло уже
            # подтянутую защиту и полностью останавливало трейлинг (ALRS/CBOM 18.12).
            trail_pct = max(0.0, profit_pct - 1.0) / 100.0
            if short:
                target_sl = entry * (1.0 - trail_pct)
            else:
                target_sl = entry * (1.0 + trail_pct)
        target_sl = round(target_sl, 4)
        if short:
            target_sl = max(target_sl, last + 0.001)  # SL шорта должен быть выше цены
            if target_sl <= last:
                continue
        else:
            target_sl = min(target_sl, last - 0.001)  # SL лонга должен быть ниже цены
            if target_sl >= last:
                continue
        want = _protect_side(short)
        sl_orders = _sl_orders_by_symbol(c.active_orders()).get(sym, [])
        active_sl = [o for o in sl_orders if o["sl"] > 0 and _order_side(o) == want]
        covered = sum(o["qty"] for o in active_sl)
        cur_sl = (min((o["sl"] for o in active_sl), default=0.0) if short
                  else max((o["sl"] for o in active_sl), default=0.0))
        tight_enough = (cur_sl <= target_sl + 0.001) if short else (cur_sl >= target_sl - 0.001)
        improve = (cur_sl - target_sl) if short else (target_sl - cur_sl)
        # Переставляем только если защита неполная или улучшение заметное.
        if covered == volume and (tight_enough or improve < cur_sl * TRAIL_MIN_IMPROVE_FRAC):
            continue
        tp_target = _tp_target(entry, last, sym, short)
        # Если объём защиты не совпадает с позицией (несколько SL или частичный
        # стоп) — консолидируем: снимаем всё и ставим один SL+TP на весь объём.
        old = [o for o in sl_orders if o["sl"] > 0 or o["tp"] > 0]
        for o in old:
            if o.get("order_id"):
                c.cancel_order(o["order_id"])
        comment = (f"trail aggressive (прибыль > {aggressive_from}%)"
                   if profit_pct > aggressive_from else "trail 1%/1%")
        if not _place_protection(c, sym, volume, last, target_sl, tp_target,
                                 f"{comment}, PnL +{profit_pct:.2f}%", side=want):
            for o in old:
                try:
                    c.place_sltp(sym, _order_side(o), o["qty"],
                                 sl_price=o["sl"] or None, tp_price=o["tp"] or None,
                                 sl_limit_price=(_sl_limit_price(c, sym, o["sl"], _order_side(o))
                                                 if o["sl"] else None),
                                 comment="trail (restore)")
                    print(f"{sym}: старая защита восстановлена (SL {o['sl']} / TP {o['tp']})")
                except Exception as exc2:  # noqa: BLE001
                    print(f"{sym}: ВОССТАНОВИТЬ ЗАЩИТУ НЕ УДАЛОСЬ: {exc2}")
        else:
            touched.add(sym)
    return touched


def place_stops_for_unprotected(c: FinamClient, skip: set[str] | None = None) -> set[str]:
    """Доливает SL, если позиция не защищена или защищена частично.

    Работает симметрично для лонгов и шортов: лонг закрывается SELL-стопом
    ниже входа, шорт — BUY-стопом выше входа. Заявки не той стороны (например,
    SELL-стоп на шорте, который увеличил бы позицию) снимаются.
    `skip` — символы, защиту которых уже переставил трейлинг в этом прогоне.
    """
    touched: set[str] = set()
    skip = skip or set()
    cfg = load_config()
    sl_map = _sl_orders_by_symbol(c.active_orders())
    for p in c.positions() or []:
        qty = int(num(p.get("quantity")) or 0)
        if not qty:  # нулевых позиций не бывает, но защищаемся
            continue
        short = qty < 0
        volume = abs(qty)
        sym = norm_symbol(p.get("symbol") or "")
        if sym in skip or _futures_points(cfg, sym):
            continue
        want = _protect_side(short)
        orders = list(sl_map.get(sym, []))
        wrong = [o for o in orders if (o["sl"] > 0 or o["tp"] > 0) and _order_side(o) != want]
        for o in wrong:
            if o.get("order_id"):
                try:
                    c.cancel_order(o["order_id"])
                    print(f"{sym}: снята защита не той стороны {o['order_id']} "
                          f"({'шорт' if short else 'лонг'})")
                except Exception as exc:  # noqa: BLE001
                    print(f"{sym}: снять защиту не той стороны {o['order_id']} не удалось: {exc}")
        orders = [o for o in orders if o not in wrong]
        covered = sum(o["qty"] for o in orders if o["sl"] > 0 and _order_side(o) == want)
        if covered > volume:
            print(f"{sym}: ⚠️ SL на {covered} шт при позиции {volume} — лишняя защита, проверьте дубли")
            continue
        missing = volume - covered
        if missing <= 0:
            continue  # защита полная — не трогаем
        entry = num(p.get("average_price")) or 0.0
        last = _fresh_last(c, sym, num(p.get("current_price")))
        if not last:
            continue
        plan = plan_levels_from_journal(sym)
        plan_sl = num(plan.get("stop")) if plan else 0.0
        plan_tp = num(plan.get("target")) if plan else 0.0
        sl_note = "аварийный 0.5%"
        if plan_sl and ((short and plan_sl > last) or (not short and 0 < plan_sl < last)):
            target_sl = plan_sl
            sl_note = "план ATR"
        elif short:
            target_sl = round(max(entry or last, last) * (1.0 + STOP_LOSS_FRAC), 4)
            if target_sl <= last:
                continue
        else:
            target_sl = round(min(entry or last, last) * (1.0 - STOP_LOSS_FRAC), 4)
            if target_sl >= last:
                continue
        tp_target = None
        if plan_tp and ((short and plan_tp < last) or (not short and plan_tp > last)):
            tp_target = plan_tp
        if not tp_target:
            tp_target = _tp_target(entry, last, sym, short)
        covered_tp = sum(o["tp_qty"] for o in orders if o["tp"] > 0 and _order_side(o) == want)
        if tp_target and covered_tp + missing > volume:
            tp_target = None  # тейк уже покрыт отдельной заявкой — не дублируем
        if _place_protection(c, sym, missing, last, target_sl, tp_target,
                             f"stop loss ({sl_note}, top-up {missing}/{volume} шт, "
                             f"было защищено {covered}/{volume})", side=want):
            touched.add(sym)
    return touched


def place_take_profits(c: FinamClient, skip: set[str] | None = None) -> None:
    """Доливает TP = вход ± 2.5 ATR и переставляет устаревший уровень.

    Для шорта цель ниже входа. Уровень считается устаревшим, если отличается
    от цели больше чем на TP_REPLACE_TOLERANCE. При перестановке SL сохраняется.
    `skip` — символы, которые уже обработаны в этом прогоне.
    """
    skip = skip or set()
    cfg = load_config()
    sl_map = _sl_orders_by_symbol(c.active_orders())
    for p in c.positions() or []:
        qty = int(num(p.get("quantity")) or 0)
        if not qty:
            continue
        short = qty < 0
        volume = abs(qty)
        sym = norm_symbol(p.get("symbol") or "")
        if sym in skip or _futures_points(cfg, sym):
            continue
        entry = num(p.get("average_price")) or 0.0
        last = _fresh_last(c, sym, num(p.get("current_price")))
        if not entry or not last:
            continue
        want = _protect_side(short)
        orders = [o for o in sl_map.get(sym, []) if _order_side(o) == want]
        tp_target = _tp_target(entry, last, sym, short)
        if not tp_target:
            # цель уже достигнута или нет ATR — выход ведёт трейлинг
            continue
        covered = sum(o["tp_qty"] for o in orders if o["tp"] > 0)
        tp_cur = max((o["tp"] for o in orders if o["tp"] > 0), default=0.0)
        stale = bool(tp_cur) and abs(tp_cur - tp_target) / tp_target > TP_REPLACE_TOLERANCE
        if tp_cur:
            # Тейк, который уже ближе к рынку, чем расчётная цель 2,5 ATR,
            # не отодвигаем (ручной или подтянутый тейк, как 0.1% от цены).
            # Отдаляем тейк только если он дальше цели.
            tp_valid = (tp_cur < last) if short else (tp_cur > last)
            tp_tighter = (tp_cur >= tp_target) if short else (tp_cur <= tp_target)
            stale = not (tp_valid and tp_tighter) and stale
        if covered == 0:
            _place_protection(c, sym, volume, last, None, tp_target,
                              "take profit 2.5 ATR", side=want)
            continue
        if covered == volume and not stale:
            continue  # тейк полный и уровень актуальный
        if 0 < covered < volume and not stale:
            # уровень верный — доливаем только недостающее, SL не трогаем
            if _place_protection(c, sym, volume - covered, last, None, tp_target,
                                 f"take profit 2.5 ATR (top-up {volume - covered}/{volume} шт)",
                                 side=want):
                continue
        # уровень устарел или покрытие не совпадает с позицией — переставляем всё
        sl_cur = (min((o["sl"] for o in orders if o["sl"] > 0), default=0.0) if short
                  else max((o["sl"] for o in orders if o["sl"] > 0), default=0.0))
        old = [o for o in orders if (o["sl"] > 0 or o["tp"] > 0) and o.get("order_id")]
        for o in old:
            c.cancel_order(o["order_id"])
        if not _place_protection(c, sym, volume, last, sl_cur or None, tp_target,
                                 "take profit 2.5 ATR (re-place)", side=want):
            for o in old:
                try:
                    c.place_sltp(sym, _order_side(o), o["qty"],
                                 sl_price=o["sl"] or None, tp_price=o["tp"] or None,
                                 sl_limit_price=(_sl_limit_price(c, sym, o["sl"], _order_side(o))
                                                 if o["sl"] else None),
                                 comment="take profit (restore)")
                except Exception as exc2:  # noqa: BLE001
                    print(f"{sym}: ВОССТАНОВИТЬ ЗАЩИТУ НЕ УДАЛОСЬ: {exc2}")


def write_heartbeat(account: str, positions: list, active_orders: list,
                    mode: str = "all") -> None:
    """Сохранить отметку успешного прогона: доказательство жизни для Пантеона.

    Пишем в конце main(), когда стопы/тейки уже расставлены и осиротевшие
    SLTP сняты: если скрипт упал посередине, файл останется старым и
    соответствующая метрика trade_service_up погаснет.

    Режимы пишут в разные файлы:
      * futures — control_positions_futures.heartbeat (cron раз в минуту);
      * stocks  — control_positions_stocks.heartbeat (cron раз в 30 минут);
      * all     — ручной запуск, оба блока сразу: обновляет оба файла, чтобы
                  не поднимать ложную тревогу «cron не ходит» после ручного прогона.
    Поле mode в JSON показывает, какой режим отметился (futures / stocks / all).
    """
    payload = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "epoch": time.time(),
        "mode": mode,
        "account": account,
        "positions": sum(
            1 for p in positions or [] if abs(int(num(p.get("quantity")) or 0)) > 0
        ),
        "active_orders": len(active_orders or []),
    }
    targets = list(HEARTBEAT_FILES.values()) if mode == "all" else [HEARTBEAT_FILES[mode]]
    text = json.dumps(payload, ensure_ascii=False) + "\n"
    for path in targets:
        path.write_text(text, encoding="utf-8")


def _snapshot(c: FinamClient, attempts: int = 4) -> tuple[dict, list]:
    """Активные SLTP и позиции.

    attempts > 1 — ждём, пока API покажет только что поставленные заявки,
    чтобы карточка не написала ложное «без стопа». В минутном режиме хватает
    одной попытки: лишние запросы каждую минуту не нужны.
    """
    sl_map: dict = {}
    positions: list = []
    for attempt in range(max(1, attempts)):
        sl_map = _sl_orders_by_symbol(c.active_orders())
        positions = c.positions() or []
        uncovered = [
            norm_symbol(p.get("symbol") or "")
            for p in positions
            if abs(int(num(p.get("quantity")) or 0)) > 0
            and not any(o["sl"] > 0 for o in sl_map.get(norm_symbol(p.get("symbol") or ""), []))
        ]
        if not uncovered or attempt == attempts - 1:
            break
        time.sleep(0.5)
    return sl_map, positions


def print_card(account: str, positions: list, sl_map: dict) -> None:
    """Карточка позиций: цена, PnL, покрытие SL/TP."""
    print(f"## Контроль позиций {account}")
    for p in positions or []:
        sym = norm_symbol(p.get("symbol") or "")
        qty = int(num(p.get("quantity")) or 0)
        if not qty:
            continue
        orders = sl_map.get(sym, [])
        volume = abs(qty)
        sl = max((o["sl"] for o in orders if o["sl"] > 0), default=0.0) or None
        covered_sl = sum(o["qty"] for o in orders if o["sl"] > 0)
        tp = max((o["tp"] for o in orders if o["tp"] > 0), default=0.0) or None
        covered_tp = sum(o["tp_qty"] for o in orders if o["tp"] > 0)
        parts = []
        if sl:
            parts.append(f"SL {sl}" + (f" ({covered_sl}/{volume})" if covered_sl < volume else ""))
        if tp:
            parts.append(f"TP {tp}" + (f" ({covered_tp}/{volume})" if covered_tp < volume else ""))
        protected = " / ".join(parts) if parts else "РИСК: без SL/TP"
        if sl and covered_sl < volume:
            protected = "⚠️ " + protected
        print(f"{sym}: {qty:+d} шт, last {num(p.get('current_price')):.4f}, "
              f"PnL {num(p.get('unrealized_pnl'), 0):+.2f} ₽, {protected}")


def cancel_orphans(c: FinamClient, positions: list, sl_map: dict) -> None:
    """Снять SLTP по бумагам, где позиции уже нет.

    Иначе осиротевший SELL-стоп при следующей покупке откроет шорт.
    """
    for sym, orders in sl_map.items():
        if any(norm_symbol(p.get("symbol") or "") == sym and num(p.get("quantity"))
               for p in positions or []):
            continue
        for o in orders:
            oid = o.get("order_id")
            try:
                c.cancel_order(oid)
                print(f"{sym}: позиции нет — осиротевший SLTP {oid} снят (защита от шорта)")
            except Exception as exc:  # noqa: BLE001
                print(f"{sym}: позиции нет, снять SLTP {oid} не удалось: {exc}")


def main(mode: str = "all") -> None:
    """mode: all (ручной запуск), futures (cron 1 мин), stocks (cron 30 мин)."""
    c = FinamClient()
    skip: set[str] = set()
    if mode in ("all", "futures"):
        skip |= manage_futures(c)
    if mode in ("all", "stocks"):
        warm_atr_for_positions(c)
        density_syms = density_position_symbols()
        # Позиции сетапа плотностей ведёт density_autotrade.py: его специальный
        # трейлинг +8 шагов → безубыток / TP +28 и фиксированный TP не должны
        # перебиваться общим трейлингом 1%/3% и 2.5 ATR.
        skip |= rearm_limit_stops(c, skip | density_syms)
        skip |= trail_longs(c, skip | density_syms)
        # Аварийное доливание защиты оставляем как страховку: если защита уже
        # полная, функция ничего не меняет, а при сбое возьмёт план из журнала.
        skip |= place_stops_for_unprotected(c, skip)
        place_take_profits(c, skip | density_syms)

    # Минутный режим не тратит запросы на повторы и печатает карточку только
    # когда что-то менял: иначе каждый прогон — лишние вызовы API и шум в логе.
    sl_map, positions = _snapshot(c, attempts=1 if mode == "futures" else 4)
    if mode != "futures" or skip:
        print_card(c.account_id, positions, sl_map)
    cancel_orphans(c, positions, sl_map)
    write_heartbeat(c.account_id, positions, c.active_orders(), mode)


def parse_mode(argv: list[str] | None = None) -> str:
    """Режим из аргументов командной строки: futures / stocks / all."""
    parser = argparse.ArgumentParser(
        description="Контроль стопов, тейков и трейлинга (realTrade)."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--futures-only", action="store_true",
        help="только фьючерсы — cron каждую минуту",
    )
    group.add_argument(
        "--stocks-only", action="store_true",
        help="только акции — cron каждые 30 минут",
    )
    args = parser.parse_args(argv)
    if args.futures_only:
        return "futures"
    if args.stocks_only:
        return "stocks"
    return "all"


if __name__ == "__main__":
    main(parse_mode())
