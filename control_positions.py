#!/usr/bin/env python3
"""Контроль открытых сделок: текущие цены, PnL и наличие защитных заявок.

Каждый час (автоматизация). Смотрит /accounts/{id}/orders и позиции,
печатает карточку по каждой позиции. Если позиция без SL/TP — пишет
«РИСК: без защиты».

Правила (от пользователя):
  - стопы ставятся на акциях (лонги);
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
        active = {o.get("sltp_order", {}).get("symbol"): o for o in c.active_orders() if o.get("sltp_order")}
        s = active.get(sym) or {}
        sltp = s.get("sltp_order") or {}
        cur_sl = num(sltp.get("sl_price")) or 0.0
        if cur_sl and cur_sl >= target_sl - 0.001:
            continue
        if s.get("order_id"):
            c.cancel_order(s["order_id"])
        # API принимает SL и выше входа, но требует цену, кратную шагу инструмента.
        # Пробуем точную цену, затем округляем до 3/2/1 знака.
        ladder: list[float] = []
        for cand in (target_sl, round(target_sl, 3), round(target_sl, 2), round(target_sl, 1)):
            if cand not in ladder and 0 < cand < last:
                ladder.append(cand)
        placed = False
        last_exc: Exception | None = None
        comment = f"trail aggressive (прибыль > {aggressive_from}%)" if profit_pct > aggressive_from else "trail 1%/1%"
        for cand in ladder:
            try:
                c.place_sltp(sym, "SIDE_SELL", int(qty), sl_price=cand, comment=comment)
                print(f"{sym}: SL {cand:.4f} (PnL +{profit_pct:.2f}%)")
                placed = True
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if not placed:
            print(f"{sym}: не удалось выставить SL {target_sl}: {last_exc}")
            if cur_sl and cur_sl < last:
                try:
                    c.place_sltp(sym, "SIDE_SELL", int(qty), sl_price=cur_sl, comment="trail 1%/1% (restore)")
                    print(f"{sym}: старый стоп {cur_sl} восстановлен")
                except Exception as exc2:  # noqa: BLE001
                    print(f"{sym}: ВОССТАНОВИТЬ СТОП НЕ УДАЛОСЬ: {exc2}")


def place_stops_for_unprotected(c: FinamClient) -> None:
    """Длины без активного SLTP получают стоп-лосс (STOP_LOSS_FRAC от цены).

    Трейлинг (trail_longs) проставляет стоп только при прибыли > 1%, поэтому
    unprotected-позиции без стопа — в т.ч. убыточные лонги — оставались без
    защиты. По standing-процедуре владельца стопы не должны забываться.
    """
    active = {o.get("sltp_order", {}).get("symbol"): o for o in c.active_orders() if o.get("sltp_order")}
    for p in c.positions() or []:
        qty = num(p.get("quantity"))
        if not qty or qty < 0:  # только лонги
            continue
        sym = norm_symbol(p.get("symbol") or "")
        s = active.get(sym) or {}
        sltp = s.get("sltp_order") or {}
        if num(sltp.get("sl_price")):
            continue  # уже есть стоп — не трогаем
        entry = num(p.get("average_price"))
        last = num(p.get("current_price"))
        if not last:
            continue
        qty_i = int(qty)
        target_sl = min(entry, last) * (1.0 - STOP_LOSS_FRAC)
        target_sl = round(target_sl, 4)
        if not target_sl or target_sl >= last:
            continue
        ladder: list[float] = []
        for cand in (target_sl, round(target_sl, 3), round(target_sl, 2), round(target_sl, 1)):
            if cand not in ladder and 0 < cand < last:
                ladder.append(cand)
        placed = False
        for cand in ladder:
            try:
                c.place_sltp(sym, "SIDE_SELL", qty_i, sl_price=cand, comment=f"stop loss (unprotected, PnL {num(p.get('unrealized_pnl'), 0):+.2f} ₽)")
                print(f"{sym}: SL {cand:.4f} (unprotected) поставлен")
                placed = True
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        if not placed:
            print(f"{sym}: не удалось выставить SL {target_sl}: {last_exc}")


def main() -> None:
    c = FinamClient()
    trail_longs(c)
    place_stops_for_unprotected(c)
    active = {o.get("sltp_order", {}).get("symbol"): o for o in c.active_orders() if o.get("sltp_order")}
    positions = c.positions()
    print(f"## Контроль позиций {c.account_id}")
    for p in positions or []:
        sym = p.get("symbol") or ""
        qty = num(p.get("quantity"))
        if not qty:
            continue
        s = active.get(sym)
        sltp = (s or {}).get("sltp_order") or {}
        sl = num(sltp.get("sl_price")) or None
        tp = num(sltp.get("tp_price")) or None
        protected = f"SL {sl}" + (f" / TP {tp}" if tp else "")
        print(f"{sym}: {qty:+.0f} шт, last {num(p.get('current_price')):.4f}, PnL {num(p.get('unrealized_pnl'), 0):+.2f} ₽, {protected if sl else 'РИСК: без SL/TP'}")
    for sym, o in active.items():
        if not any(p.get("symbol") == sym and num(p.get("quantity")) for p in positions or []):
            oid = o.get("order_id")
            try:
                c.cancel_order(oid)
                print(f"{sym}: позиции нет — осиротевший SLTP {oid} снят (защита от шорта)")
            except Exception as exc:  # noqa: BLE001
                print(f"{sym}: позиции нет, снять SLTP {oid} не удалось: {exc}")


if __name__ == "__main__":
    main()
