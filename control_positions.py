#!/usr/bin/env python3
"""Контроль открытых сделок: текущие цены, PnL и наличие защитных заявок.

Каждый час (автоматизация). Смотрит /accounts/{id}/orders и позиции,
печатает карточку по каждой позиции. Если позиция без SL/TP — пишет
«РИСК: без защиты».

Правила (от пользователя):
  - стопы ставятся на акциях (лонги);
  - проверка каждые 10 минут: вся ли позиция покрыта SL (доливаем недостающее);
  - тейк-профит — +10% от средней цены входа (TP доливается, если его нет);
  - при прибыли > 1% SL переносится в безубыток (вход);
  - далее каждый 1% прибыли стоп трейлится на 1% прибыли выше входа;
  - при прибыли > aggressive_from (3%) стоп ставится на aggressive_trail_frac (0.5%)
    от текущей цены — агрессивный трейлинг.
"""
from finam_client import FinamClient, norm_symbol, num
from pretrade import load_config

AGGRESSIVE_PROFIT_PCT = 3.0
AGGRESSIVE_TRAIL_FRAC = 0.005
STOP_LOSS_FRAC = 0.005  # дистанция стоп-лосса от цены для unprotected лонгов
TAKE_PROFIT_FRAC = 0.10  # тейк-профит: +10% от средней цены входа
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


def _tp_target(entry: float | None, last: float | None) -> float | None:
    """Тейк +10% от входа; если рынок уже выше цели — не ставим (работает трейлинг)."""
    if not entry or entry <= 0 or not last:
        return None
    tp = round(entry * (1.0 + TAKE_PROFIT_FRAC), 4)
    return tp if tp > last * 1.001 else None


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
        tp_target = _tp_target(entry, last)
        # Если объём защиты не совпадает с позицией (несколько SL или частичный
        # стоп) — консолидируем: снимаем всё и ставим один SL+TP на весь объём.
        old = [o for o in sl_orders if o["sl"] > 0 or o["tp"] > 0]
        for o in old:
            if o.get("order_id"):
                c.cancel_order(o["order_id"])
        ladder = _ladder(target_sl, last)
        placed = False
        last_exc: Exception | None = None
        comment = f"trail aggressive (прибыль > {aggressive_from}%)" if profit_pct > aggressive_from else "trail 1%/1%"
        for cand in ladder:
            try:
                c.place_sltp(sym, "SIDE_SELL", int(qty), sl_price=cand, tp_price=tp_target, comment=comment)
                tp_note = f" / TP {tp_target:.4f}" if tp_target else ""
                print(f"{sym}: SL {cand:.4f}{tp_note} (PnL +{profit_pct:.2f}%)")
                placed = True
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if not placed:
            print(f"{sym}: не удалось выставить SL {target_sl}: {last_exc}")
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
        tp_target = _tp_target(entry, last)
        covered_tp = sum(o["tp_qty"] for o in sl_map.get(sym, []) if o["tp"] > 0)
        if tp_target and covered_tp + missing > qty:
            tp_target = None  # тейк уже покрыт отдельной заявкой — не дублируем
        ladder = _ladder(target_sl, last)
        placed = False
        last_exc: Exception | None = None
        for cand in ladder:
            try:
                c.place_sltp(sym, "SIDE_SELL", missing, sl_price=cand, tp_price=tp_target,
                             comment=f"stop loss (top-up {missing}/{qty} шт)")
                tp_note = f" / TP {tp_target:.4f}" if tp_target else ""
                print(f"{sym}: SL {cand:.4f}{tp_note} на {missing} шт (было защищено {covered}/{qty})")
                placed = True
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if not placed:
            print(f"{sym}: не удалось выставить SL {target_sl}: {last_exc}")


def place_take_profits(c: FinamClient) -> None:
    """Доливает TP +10% от входа, если позиция покрыта тейком не полностью."""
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
        tp_target = _tp_target(entry, last)
        if not tp_target:
            # цена уже выше цели +10% — продажу ведёт трейлинг, TP не ставим
            continue
        covered = sum(o["tp_qty"] for o in sl_map.get(sym, []) if o["tp"] > 0)
        if covered > qty:
            print(f"{sym}: ⚠️ TP на {covered} шт при позиции {qty} — лишняя защита, проверьте дубли")
            continue
        missing = qty - covered
        if missing <= 0:
            continue  # тейк уже полный
        placed = False
        last_exc: Exception | None = None
        for cand in _tp_ladder(tp_target, last):
            try:
                c.place_sltp(sym, "SIDE_SELL", missing, tp_price=cand,
                             comment=f"take profit +10% (top-up {missing}/{qty} шт)")
                print(f"{sym}: TP {cand:.4f} на {missing} шт (было {covered}/{qty})")
                placed = True
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if not placed:
            print(f"{sym}: не удалось выставить TP {tp_target}: {last_exc}")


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
