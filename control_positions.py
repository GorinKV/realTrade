#!/usr/bin/env python3
"""Контроль открытых сделок: текущие цены, PnL и наличие защитных заявок.

Каждый час (автоматизация). Смотрит /accounts/{id}/orders и позиции,
печатает карточку по каждой позиции. Если позиция без SL/TP — пишет
«РИСК: без защиты».

Правила (от пользователя):
  - стопы ставятся на акциях (лонги);
  - проверка каждые 10 минут: вся ли позиция покрыта SL (доливаем недостающее);
  - тейк-профит — вход + 2.5 дневных ATR (ATR% из истории MOEX ISS);
    TP доливается, если его нет, и переставляется, если уровень устарел;
  - при прибыли > 1% SL переносится в безубыток (вход);
  - далее каждый 1% прибыли стоп трейлится на 1% прибыли выше входа;
  - при прибыли > aggressive_from (3%) стоп ставится на aggressive_trail_frac (0.5%)
    от текущей цены — агрессивный трейлинг.
"""
import screener
from finam_client import FinamClient, norm_symbol, num
from pretrade import load_config

AGGRESSIVE_PROFIT_PCT = 3.0
AGGRESSIVE_TRAIL_FRAC = 0.005
STOP_LOSS_FRAC = 0.005  # дистанция стоп-лосса от цены для unprotected лонгов
TAKE_PROFIT_ATR = 2.5  # тейк-профит: вход + 2.5 дневных ATR
TP_REPLACE_TOLERANCE = 0.02  # TP переставляем, если уровень отличается больше чем на 2%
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
            "qty": int(num(s.get("quantity_sl"), 0) or 0),
            "sl": num(s.get("sl_price")) or 0.0,
            "tp_qty": int(num(s.get("quantity_tp"), 0) or 0),
            "tp": num(s.get("tp_price")) or 0.0,
        })
    return out


def _atr_pct_map() -> dict[str, float]:
    """ATR% по бумагам из дневной истории MOEX ISS (кэш на процесс)."""
    global _ATR_CACHE
    if _ATR_CACHE is None:
        try:
            hist = screener.fetch_history()
            _ATR_CACHE = {
                sec: screener.day_stats(rows)["atr_pct"]
                for sec, rows in hist.items()
                if rows and screener.day_stats(rows)["atr_pct"]
            }
        except Exception as exc:  # noqa: BLE001
            print(f"ATR: история MOEX недоступна ({exc}) — TP не переставляем")
            _ATR_CACHE = {}
    return _ATR_CACHE


def atr_pct_for(symbol: str) -> float | None:
    """Дневной ATR% бумаги по её тикеру; None, если данных нет."""
    sec = (symbol or "").split("@")[0].upper()
    if not sec:
        return None
    return _atr_pct_map().get(sec)


def _tp_target(entry: float | None, last: float | None, symbol: str | None = None) -> float | None:
    """Тейк = вход + 2.5 ATR; если ATR нет или рынок уже выше цели — не ставим."""
    if not entry or entry <= 0 or not last or not symbol:
        return None
    atr_pct = atr_pct_for(symbol)
    if not atr_pct:
        return None
    tp = round(entry * (1.0 + TAKE_PROFIT_ATR * atr_pct / 100.0), 4)
    return tp if tp > last * 1.001 else None


def _place_protection(c: FinamClient, sym: str, qty: int, last: float,
                      sl_price: float | None, tp_price: float | None,
                      comment: str) -> bool:
    """Ставит SL+TP на qty, перебирая округления цен под шаг тикера."""
    last_exc: Exception | None = None
    sl_cands = ([None] if not sl_price
                else (_ladder(sl_price, last) or [sl_price]))
    tp_cands = ([None] if not tp_price
                else (_tp_ladder(tp_price, last) or [tp_price]))
    for cand_tp in tp_cands:
        for cand_sl in sl_cands:
            try:
                c.place_sltp(sym, "SIDE_SELL", qty, sl_price=cand_sl,
                             tp_price=cand_tp, comment=comment)
                sl_note = f"SL {cand_sl:.4f}" if cand_sl else "SL —"
                tp_note = f"TP {cand_tp:.4f}" if cand_tp else "TP —"
                print(f"{sym}: {sl_note} / {tp_note} на {qty} шт ({comment})")
                return True
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
    print(f"{sym}: не удалось выставить защиту: {last_exc}")
    return False


def _ladder(price: float, last: float) -> list[float]:
    """Цена и её округления до 3/2/1 знака — API требует кратность шагу."""
    out: list[float] = []
    for cand in (price, round(price, 3), round(price, 2), round(price, 1)):
        if cand not in out and 0 < cand < last:
            out.append(cand)
    return out


def _tp_ladder(price: float, last: float) -> list[float]:
    """То же для тейка: цена должна быть выше рынка, иначе заявка исполнится сразу."""
    out: list[float] = []
    for cand in (price, round(price, 3), round(price, 2), round(price, 1)):
        if cand not in out and cand > last * 1.0005:
            out.append(cand)
    return out


def trail_longs(c: FinamClient) -> None:
    for p in c.positions() or []:
        qty = num(p.get("quantity"))
        if not qty or qty < 0:  # только лонги
            continue
        sym = norm_symbol(p.get("symbol") or "")
        entry = num(p.get("average_price"))
        last = num(p.get("current_price"))
        pnl = num(p.get("unrealized_pnl"), 0.0) or 0.0
        if not entry or not pnl or not last:
            continue
        profit_pct = (last / entry - 1.0) * 100
        if profit_pct < 1.0:
            continue
        aggressive_from, aggressive_trail = _trail_params()
        market_tighten = (index_change_pct(c) or 0.0) < 0.0  # индекс падает -> стоп строже
        if profit_pct > aggressive_from:
            # Агрессивный трейлинг: стоп в aggressive_trail от текущей цены
            dist = aggressive_trail
            if market_tighten:
                dist = min(dist, MOEX_TIGHTEN_FRACTION)  # индекс падает -> стоп поменьше (построже)
            target_sl = last * (1.0 - dist)
        else:
            # Классический трейлинг: стоп = вход + (прибыль - 1)% -> в безубыток при >1%
            if market_tighten:
                target_sl = entry  # индекс падает -> стоп строже: ужесточить до безубытка
            else:
                target_sl = entry * (1.0 + max(0.0, profit_pct - 1.0) / 100.0)
        target_sl = round(target_sl, 4)
        if last:
            target_sl = min(target_sl, last - 0.001)  # SL должен быть ниже цены
        if not target_sl or target_sl >= last:
            continue
        sl_orders = _sl_orders_by_symbol(c.active_orders()).get(sym, [])
        active_sl = [o for o in sl_orders if o["sl"] > 0]
        covered = sum(o["qty"] for o in active_sl)
        cur_sl = max((o["sl"] for o in active_sl), default=0.0)
        if covered == int(qty) and cur_sl >= target_sl - 0.001:
            continue
        tp_target = _tp_target(entry, last, sym)
        # Если объём защиты не совпадает с позицией (несколько SL или частичный
        # стоп) — консолидируем: снимаем всё и ставим один SL+TP на весь объём.
        old = [o for o in sl_orders if o["sl"] > 0 or o["tp"] > 0]
        for o in old:
            if o.get("order_id"):
                c.cancel_order(o["order_id"])
        comment = (f"trail aggressive (прибыль > {aggressive_from}%)"
                   if profit_pct > aggressive_from else "trail 1%/1%")
        if not _place_protection(c, sym, int(qty), last, target_sl, tp_target,
                                 f"{comment}, PnL +{profit_pct:.2f}%"):
            for o in old:
                try:
                    c.place_sltp(sym, "SIDE_SELL", o["qty"],
                                 sl_price=o["sl"] or None, tp_price=o["tp"] or None,
                                 comment="trail (restore)")
                    print(f"{sym}: старая защита восстановлена (SL {o['sl']} / TP {o['tp']})")
                except Exception as exc2:  # noqa: BLE001
                    print(f"{sym}: ВОССТАНОВИТЬ ЗАЩИТУ НЕ УДАЛОСЬ: {exc2}")


def place_stops_for_unprotected(c: FinamClient) -> None:
    """Доливает SL, если позиция не защищена или защищена частично.

    Трейлинг (trail_longs) проставляет стоп только при прибыли > 1%, поэтому
    unprotected-позиции без стопа — в т.ч. убыточные лонги — оставались без
    защиты. Если SL покрывает лишь часть позиции (BTBR 30 из 40), стоп
    добавляется на недостающий объём, а не пропускается.
    """
    sl_map = _sl_orders_by_symbol(c.active_orders())
    for p in c.positions() or []:
        qty = int(num(p.get("quantity")) or 0)
        if qty <= 0:  # только лонги
            continue
        sym = norm_symbol(p.get("symbol") or "")
        covered = sum(o["qty"] for o in sl_map.get(sym, []) if o["sl"] > 0)
        if covered > qty:
            print(f"{sym}: ⚠️ SL на {covered} шт при позиции {qty} — лишняя защита, проверьте дубли")
            continue
        missing = qty - covered
        if missing <= 0:
            continue  # защита полная — не трогаем
        entry = num(p.get("average_price")) or 0.0
        last = num(p.get("current_price"))
        if not last:
            continue
        target_sl = round(min(entry or last, last) * (1.0 - STOP_LOSS_FRAC), 4)
        if not target_sl or target_sl >= last:
            continue
        tp_target = _tp_target(entry, last, sym)
        covered_tp = sum(o["tp_qty"] for o in sl_map.get(sym, []) if o["tp"] > 0)
        if tp_target and covered_tp + missing > qty:
            tp_target = None  # тейк уже покрыт отдельной заявкой — не дублируем
        _place_protection(c, sym, missing, last, target_sl, tp_target,
                          f"stop loss (top-up {missing}/{qty} шт, "
                          f"было защищено {covered}/{qty})")


def place_take_profits(c: FinamClient) -> None:
    """Доливает TP = вход + 2.5 ATR и переставляет устаревший уровень.

    Уровень считается устаревшим, если отличается от цели больше чем на
    TP_REPLACE_TOLERANCE (например, старый TP +10% после перехода на ATR).
    При перестановке SL сохраняется (берётся максимальный действующий).
    """
    sl_map = _sl_orders_by_symbol(c.active_orders())
    for p in c.positions() or []:
        qty = int(num(p.get("quantity")) or 0)
        if qty <= 0:  # только лонги
            continue
        sym = norm_symbol(p.get("symbol") or "")
        entry = num(p.get("average_price")) or 0.0
        last = num(p.get("current_price"))
        if not entry or not last:
            continue
        tp_target = _tp_target(entry, last, sym)
        if not tp_target:
            # цена уже выше цели или нет ATR — продажу ведёт трейлинг
            continue
        orders = sl_map.get(sym, [])
        covered = sum(o["tp_qty"] for o in orders if o["tp"] > 0)
        tp_cur = max((o["tp"] for o in orders if o["tp"] > 0), default=0.0)
        stale = bool(tp_cur) and abs(tp_cur - tp_target) / tp_target > TP_REPLACE_TOLERANCE
        if covered == 0:
            _place_protection(c, sym, qty, last, None, tp_target,
                              "take profit 2.5 ATR")
            continue
        if covered == qty and not stale:
            continue  # тейк полный и уровень актуальный
        if 0 < covered < qty and not stale:
            # уровень верный — доливаем только недостающее, SL не трогаем
            if _place_protection(c, sym, qty - covered, last, None, tp_target,
                                 f"take profit 2.5 ATR (top-up {qty - covered}/{qty} шт)"):
                continue
        # уровень устарел или покрытие не совпадает с позицией — переставляем всё
        sl_cur = max((o["sl"] for o in orders if o["sl"] > 0), default=0.0)
        old = [o for o in orders if (o["sl"] > 0 or o["tp"] > 0) and o.get("order_id")]
        for o in old:
            c.cancel_order(o["order_id"])
        if not _place_protection(c, sym, qty, last, sl_cur or None, tp_target,
                                 "take profit 2.5 ATR (re-place)"):
            for o in old:
                try:
                    c.place_sltp(sym, "SIDE_SELL", o["qty"],
                                 sl_price=o["sl"] or None, tp_price=o["tp"] or None,
                                 comment="take profit (restore)")
                except Exception as exc2:  # noqa: BLE001
                    print(f"{sym}: ВОССТАНОВИТЬ ЗАЩИТУ НЕ УДАЛОСЬ: {exc2}")


def main() -> None:
    c = FinamClient()
    trail_longs(c)
    place_stops_for_unprotected(c)
    place_take_profits(c)
    sl_map = _sl_orders_by_symbol(c.active_orders())
    positions = c.positions()
    print(f"## Контроль позиций {c.account_id}")
    for p in positions or []:
        sym = norm_symbol(p.get("symbol") or "")
        qty = int(num(p.get("quantity")) or 0)
        if not qty:
            continue
        orders = sl_map.get(sym, [])
        sl = max((o["sl"] for o in orders if o["sl"] > 0), default=0.0) or None
        covered_sl = sum(o["qty"] for o in orders if o["sl"] > 0)
        tp = max((o["tp"] for o in orders if o["tp"] > 0), default=0.0) or None
        covered_tp = sum(o["tp_qty"] for o in orders if o["tp"] > 0)
        parts = []
        if sl:
            parts.append(f"SL {sl}" + (f" ({covered_sl}/{qty})" if covered_sl < qty else ""))
        if tp:
            parts.append(f"TP {tp}" + (f" ({covered_tp}/{qty})" if covered_tp < qty else ""))
        protected = " / ".join(parts) if parts else "РИСК: без SL/TP"
        if sl and covered_sl < qty:
            protected = "⚠️ " + protected
        print(f"{sym}: {qty:+d} шт, last {num(p.get('current_price')):.4f}, "
              f"PnL {num(p.get('unrealized_pnl'), 0):+.2f} ₽, {protected}")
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


if __name__ == "__main__":
    main()
