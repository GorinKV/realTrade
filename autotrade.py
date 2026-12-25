#!/usr/bin/env python3
"""Правило автоторговли: не больше 50 сделок в день и нагрузка < 95%.

После каждого часового анализа:
  1. считаем исполненные сегодня сделки и нагрузку на депозит
     (стоимость позиций / equity, а также маржа / equity — берём максимум);
  2. если сделок < 3 и нагрузка < 95% — выбираем «самую надёжную и прибыльную»
     бумагу из кандидатов скринера;
  3. покупаем 1 лот лимитом по лучшему аску (после pretrade-проверки);
  4. если заявка исполнилась — сразу выставляем SL/TP из плана.

Надёжность = score скринера + подтверждение потоком T-Invest − штраф за спред.
Прибыльность = ожидаемый ход до цели (move_pct) и R:R.
Поток «против» — кандидат отбрасывается.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import futures_rules
from finam_client import FinamClient, book_summary, norm_symbol, num
from futures_rules import stop_points as futures_stop_points
from pretrade import load_config, preflight, preflight_sltp

MSK = ZoneInfo("Europe/Moscow")
JOURNAL = Path(__file__).with_name("trades_journal.jsonl")
# Стоп-заявка при срабатывании уходит лимитом на 5% хуже уровня: рыночную
# брокер отклоняет по части бумаг («Market orders are not permitted»).
SL_LIMIT_SLIPPAGE_FRAC = 0.05

AUTOTRADE_DEFAULTS: dict = {
    "enabled": True,
    # Даты (МСК, YYYY-MM-DD), в которые запрещены новые входы (лонг и шорт).
    # Защитные SL/TP и закрытие позиций продолжают работать.
    "no_entry_dates": [],
    "max_trades_per_day": 50,
    "max_deposit_load_pct": 95.0,
    "size_pct_of_equity": 10.0,
    "max_trades_per_symbol_per_day": 1,
    # Второй шанс: если среди «нетронутых» сегодня тикеров нет надёжных
    # кандидатов, один и тот же тикер можно купить второй раз (до 2 покупок/день).
    "max_buys_per_symbol_per_day": 2,
    "min_score": 45.0,
    "max_spread_pct": 0.25,
    "min_move_pct": 1.5,
    "require_flow_not_against": True,
    "with_protection": True,
    # Фонды (БПИФ/ETF) волатильнее и хуже переносят просадку — покупаем
    # половину обычного размера (10% депозита -> 5%).
    "fund_size_multiplier": 0.5,
    # Риск одной сделки до стопа плана (1.2 ATR). Второе ограничение размера:
    # 10% депозита — это потолок стоимости, а не размер. При высоком ATR
    # (LSRG 13.9%) риск 0.5% equity не покрывает и лот — такую бумагу не берём.
    "risk_pct_of_equity": 0.5,
    # Ждём исполнение лимитной заявки и сразу ставим защиту, а не отдаём это
    # cron-у: между филом и cron позиция остаётся без стопа.
    "fill_wait_timeout_s": 60.0,
    "fill_wait_poll_s": 3.0,
    # Шорт по акциям (зеркальный «in play short»). По умолчанию выключен:
    # шорт требует маржинальной бумаги и займа у брокера.
    "allow_short": False,
    # 23.12.2026 по отчёту об убытках:
    #  * pullback/bounce отключены (WR 12–14% и 20%);
    #  * ход до цели в рублях ≥ cost_multiplier × (комиссия туда-обратно + спред);
    #  * мелкие позиции < min_position_value_rub ₽ не берём (2000 ₽ ≈ 7% equity
    #    при текущем депозите; порог 8–10 тыс. ₽ заблокировал бы все входы).
    "disabled_setups": ["pullback", "bounce"],
    "cost_multiplier": 4.0,
    "min_position_value_rub": 2000.0,
    "commission_pct": 0.075,
}


def autotrade_cfg(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    user = cfg.get("autotrade") or {}
    out = {**AUTOTRADE_DEFAULTS, **user}
    # Комиссия — из общего trade_config (или из блока autotrade, если задана там).
    out["commission_pct"] = float(
        user.get("commission_pct", cfg.get("commission_pct", AUTOTRADE_DEFAULTS["commission_pct"]))
    )
    return out


def _today(now: datetime | None = None) -> str:
    return (now or datetime.now(MSK)).astimezone(MSK).date().isoformat()


def count_today_trades(orders: list[dict], now: datetime | None = None) -> int:
    """Исполненные сегодня заявки (executed_quantity > 0, дата по MSK)."""
    today = _today(now)
    count = 0
    for order in orders:
        if (num(order.get("executed_quantity"), 0.0) or 0.0) <= 0:
            continue
        ts = order.get("transact_at") or order.get("accept_at") or ""
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(MSK)
        except ValueError:
            continue
        if dt.date().isoformat() == today:
            count += 1
    return count


def today_traded_symbols(orders: list[dict], now: datetime | None = None) -> set[str]:
    """Символы, по которым сегодня уже были исполненные сделки."""
    today = _today(now)
    out: set[str] = set()
    for order in orders:
        if (num(order.get("executed_quantity"), 0.0) or 0.0) <= 0:
            continue
        ts = order.get("transact_at") or order.get("accept_at") or ""
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(MSK)
        except ValueError:
            continue
        if dt.date().isoformat() != today:
            continue
        body = order.get("order") or {}
        symbol = body.get("symbol") or (order.get("sltp_order") or {}).get("symbol")
        if symbol:
            out.add(symbol)
    return out


def today_buys_by_symbol(orders: list[dict], now: datetime | None = None) -> dict[str, int]:
    """Сколько исполненных покупок (SIDE_BUY) по каждому тикеру сегодня (MSK).

    Нужно для правила «второй раз»: тикер можно купить повторно, если
    сегодняшних покупок по нему меньше max_buys_per_symbol_per_day (2).
    """
    today = _today(now)
    out: dict[str, int] = {}
    for order in orders:
        if (num(order.get("executed_quantity"), 0.0) or 0.0) <= 0:
            continue
        ts = order.get("transact_at") or order.get("accept_at") or ""
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(MSK)
        except ValueError:
            continue
        if dt.date().isoformat() != today:
            continue
        body = order.get("order") or {}
        side = str(body.get("side") or order.get("side") or "").upper()
        if side not in ("SIDE_BUY", "BUY"):
            continue
        symbol = body.get("symbol") or (order.get("sltp_order") or {}).get("symbol")
        if symbol:
            sym = norm_symbol(symbol)
            out[sym] = out.get(sym, 0) + 1
    return out


FUTURES_SUFFIX = "@RTSX"


def is_futures(symbol: str | None) -> bool:
    """Фьючерс Finam торгуется на RTSX: SiZ6@RTSX, BRF7@RTSX."""
    return str(symbol or "").upper().endswith(FUTURES_SUFFIX)


def _units_rub(obj) -> float:
    """Сумма из {"units": "9912", "nanos": 240000000}."""
    if isinstance(obj, dict) and ("units" in obj or "nanos" in obj):
        return float(obj.get("units") or 0) + float(obj.get("nanos") or 0) / 1e9
    return num(obj, 0.0) or 0.0


def futures_initial_margin(client: FinamClient, account: dict) -> float:
    """ГО открытых фьючерсов, ₽. При ошибке данных — 0 (маржа считается целиком)."""
    total = 0.0
    for p in account.get("positions") or []:
        sym = p.get("symbol")
        if not is_futures(sym):
            continue
        qty = abs(num(p.get("quantity"), 0.0) or 0.0)
        if not qty:
            continue
        try:
            params = client.asset_params(sym)
        except Exception:  # noqa: BLE001
            return 0.0
        total += qty * _units_rub(params.get("long_initial_margin"))
    return total


def deposit_load_pct(account: dict, futures_margin: float = 0.0) -> tuple[float, dict]:
    """Нагрузка на депозит: max(акции/equity, (маржа − ГО фьючерсов)/equity), %.

    Фьючерсы в нагрузку не считаются (правило владельца 11.12.2026):
    их номинал не входит в позиции, а ГО вычитается из маржи брокера.
    """
    equity = num(account.get("equity"), 0.0) or 0.0
    invested = 0.0
    futures_notional = 0.0
    for p in account.get("positions") or []:
        qty = abs(num(p.get("quantity"), 0.0) or 0.0)  # шорт нагружает депозит так же, как лонг
        price = num(p.get("current_price")) or num(p.get("average_price")) or 0.0
        if is_futures(p.get("symbol")):
            futures_notional += qty * price
            continue
        invested += qty * price
    margin = num((account.get("portfolio_mc") or {}).get("initial_margin"), 0.0) or 0.0
    margin_net = max(margin - max(float(futures_margin or 0.0), 0.0), 0.0)
    detail = {
        "invested": round(invested, 2),
        "margin": round(margin, 2),
        "margin_net": round(margin_net, 2),
        "futures_notional": round(futures_notional, 2),
        "equity": equity,
    }
    if equity <= 0:
        return 0.0, detail
    pct = max(invested / equity * 100, margin_net / equity * 100)
    return round(pct, 2), detail


def size_lots(
    equity: float,
    price: float,
    lotsize: int,
    pct: float,
    cash: float,
    max_order_value: float | None = None,
) -> int:
    """Сколько целых лотов купить на pct% депозита (не больше кэша и лимита)."""
    if price <= 0 or lotsize <= 0 or equity <= 0:
        return 0
    budget = equity * pct / 100
    if max_order_value is not None:
        budget = min(budget, max_order_value)
    budget = min(budget, cash * 0.95)
    return max(int(budget // (price * lotsize)), 0)


def size_pct_for(cand: dict, cfg: dict) -> float:
    """Процент депозита на сделку: фонды (БПИФ/ETF) — вдвое меньше."""
    pct = float(cfg.get("size_pct_of_equity", 10.0))
    if cand.get("is_fund"):
        pct *= float(cfg.get("fund_size_multiplier", 0.5))
    return pct


def risk_lots(
    equity: float,
    price: float,
    stop: float | None,
    lotsize: int,
    risk_pct: float,
) -> int | None:
    """Лоты из правила риска: убыток до стопа плана ≤ risk_pct % equity.

    None — если стопа в плане нет (тогда работает только лимит 10% депозита).
    0 — стоп настолько далеко (высокий ATR), что риск не покрывает и один лот:
    такую бумагу брать нельзя, иначе стоп придётся ставить в разы теснее плана.
    """
    if not stop or price <= 0 or lotsize <= 0 or equity <= 0 or stop >= price:
        return None
    risk_per_lot = (price - stop) * lotsize
    if risk_per_lot <= 0:
        return None
    return max(int(equity * risk_pct / 100.0 // risk_per_lot), 0)


def risk_lots_short(
    equity: float,
    price: float,
    stop: float | None,
    lotsize: int,
    risk_pct: float,
) -> int | None:
    """Лоты для шорта из правила риска: убыток до стопа сверху ≤ risk_pct % equity."""
    if not stop or price <= 0 or lotsize <= 0 or equity <= 0 or stop <= price:
        return None
    risk_per_lot = (stop - price) * lotsize
    if risk_per_lot <= 0:
        return None
    return max(int(equity * risk_pct / 100.0 // risk_per_lot), 0)


def wait_for_fill(
    client: FinamClient,
    order_id: str,
    quantity: int,
    timeout_s: float = 60.0,
    poll_s: float = 3.0,
) -> dict:
    """Ждёт исполнения заявки, чтобы сразу поставить защиту.

    Раньше защиту ставили только при мгновенном филе, а иначе её выставлял
    cron через 10–30 минут — и всё это время позиция была без стопа.
    """
    deadline = time.monotonic() + max(float(timeout_s), 0.0)
    status = ""
    executed = 0.0
    while True:
        try:
            order = client.order(str(order_id)) or {}
        except Exception as exc:  # noqa: BLE001 - сеть/503 не должны ронять цикл
            order = {}
            status = f"error: {type(exc).__name__}"
        else:
            status = str(order.get("status") or status)
            executed = num(order.get("executed_quantity"), 0.0) or 0.0
        if executed >= quantity or status == "ORDER_STATUS_FILLED":
            return {"filled": True, "order_status": status, "executed": executed}
        if status in {"ORDER_STATUS_CANCELLED", "ORDER_STATUS_REJECTED", "ORDER_STATUS_DISABLED"}:
            return {"filled": executed > 0, "order_status": status, "executed": executed}
        if time.monotonic() >= deadline:
            return {"filled": executed >= quantity, "order_status": status,
                    "executed": executed, "timeout": True}
        time.sleep(poll_s)


def pick_best(candidates: list[dict], cfg: dict) -> dict | None:
    """Самая надёжная и прибыльная: score + поток + спред + ожидаемый ход."""
    best: dict | None = None
    best_rank = float("-inf")
    disabled = {str(x).lower() for x in (cfg.get("disabled_setups") or [])}
    commission_pct = float(cfg.get("commission_pct", 0.075))
    cost_multiplier = float(cfg.get("cost_multiplier", 4.0))
    min_value = float(cfg.get("min_position_value_rub", 0.0) or 0.0)
    for cand in candidates:
        plan = cand.get("plan") or {}
        flow = cand.get("flow")
        if str(plan.get("setup") or "").lower() in disabled:
            continue
        if float(cand.get("score", 0)) < cfg["min_score"]:
            continue
        if cfg["require_flow_not_against"] and flow and flow.get("against"):
            continue
        spread = cand.get("spread_pct")
        if spread is None or spread > cfg["max_spread_pct"]:
            continue
        move_pct = float(plan.get("move_pct", 0))
        if move_pct < cfg["min_move_pct"]:
            continue
        if not plan.get("cost_ok", True):
            continue
        value = float(plan.get("value_rub") or plan.get("cost_rub") or 0.0)
        if value > 0:
            if value < min_value:
                continue
            profit_rub = value * move_pct / 100
            roundtrip_cost = value * (2 * commission_pct + float(spread)) / 100
            if profit_rub < cost_multiplier * roundtrip_cost:
                continue
        reliability = float(cand.get("score", 0))
        if flow and flow.get("confirmed"):
            reliability += 10
        reliability -= float(spread) * 20
        profit = min(float(plan.get("move_pct", 0)) * 2, 20) + min(float(plan.get("rr", 0)) * 2, 6)
        rank = reliability * 0.6 + profit * 0.4
        cand["_rank"] = round(rank, 2)
        if rank > best_rank:
            best, best_rank = cand, rank
    return best


def check_rule(client: FinamClient, cfg: dict, now: datetime | None = None) -> dict:
    account = client.account()
    trades = count_today_trades(client.orders(), now)
    load, detail = deposit_load_pct(account, futures_initial_margin(client, account))
    today = _today(now)
    no_entry_dates = {str(x) for x in (cfg.get("no_entry_dates") or [])}
    entries_blocked_today = today in no_entry_dates
    allowed = (
        bool(cfg["enabled"])
        and not entries_blocked_today
        and trades < int(cfg["max_trades_per_day"])
        and load < float(cfg["max_deposit_load_pct"])
    )
    if not cfg["enabled"]:
        reason = "автоторговля выключена"
    elif entries_blocked_today:
        reason = f"{today}: новые входы запрещены (no_entry_dates)"
    elif trades >= int(cfg["max_trades_per_day"]):
        reason = f"сделок сегодня {trades} ≥ {cfg['max_trades_per_day']}"
    elif load >= float(cfg["max_deposit_load_pct"]):
        reason = f"нагрузка {load}% ≥ {cfg['max_deposit_load_pct']}%"
    else:
        reason = f"сделок {trades} < {cfg['max_trades_per_day']}, нагрузка {load}% < {cfg['max_deposit_load_pct']}%"
    return {
        "allowed": allowed,
        "reason": reason,
        "trades_today": trades,
        "load_pct": load,
        "load_detail": detail,
    }


def _journal(entry: dict) -> None:
    with JOURNAL.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def enrich_candidates(client: FinamClient, candidates: list[dict], max_spread: float = 0.4) -> list[dict]:
    """Реальные bid/ask/стакан Finam + поток T-Invest; широкий спред — отбрасываем."""
    import marketdata

    out: list[dict] = []
    for cand in candidates:
        try:
            quote = client.quote(cand["ticker"])
            book = book_summary(client.orderbook(cand["ticker"]))
        except Exception:  # noqa: BLE001 - без стакана кандидат остаётся с пометкой
            cand["spread_pct"] = None
            out.append(cand)
            continue
        cand["finam_last"] = num(quote.get("last"))
        cand["finam_bid"] = num(quote.get("bid"))
        cand["finam_ask"] = num(quote.get("ask"))
        cand["spread_pct"] = round(book["spread_pct"], 3) if book["spread_pct"] is not None else None
        cand["bid_depth"] = round(book["bid_depth"], 0)
        if cand["spread_pct"] is not None and cand["spread_pct"] > max_spread:
            cand["reject"] = f"спред {cand['spread_pct']:.2f}% > {max_spread}%"
        marketdata.apply_flow(cand, 1 if cand.get("chg", 0) >= 0 else -1)
        out.append(cand)
    return [c for c in out if not c.get("reject")]


def _entry_price(client: FinamClient, symbol: str, fallback: float) -> float:
    try:
        book = book_summary(client.orderbook(symbol))
        if book.get("best_ask"):
            return float(book["best_ask"])
    except Exception:  # noqa: BLE001
        pass
    return fallback


def monitor_bounce_order(client: FinamClient, symbol: str, density: float, order_id: str, max_polls: int = 6, delay_s: float = 20.0) -> dict:
    """За лимитной заявкой bounce-сетапа: если плотность ушла (last <= плотность) — снять заявку.

    Вход «bounce» ставится чуть выше плотности (стоп у плотности). Следим за
    лимит-ордером: при уходе плотности (пробое стоп-уровня) заявку отменяем.
    """
    for _ in range(max_polls):
        time.sleep(delay_s)
        status = str((client.order(order_id) or {}).get("status") or "")
        if status and status != "ORDER_STATUS_NEW":
            return {"status": "done", "order_status": status}
        try:
            last = num(client.quote(symbol).get("last"))
        except Exception:  # noqa: BLE001
            last = None
        if last is not None and density and last <= density:
            client.cancel_order(order_id)
            return {"status": "cancelled", "order_status": status, "reason": f"плотность ушла: last {last} <= {density}"}
    return {"status": "timeout", "order_status": "ORDER_STATUS_NEW"}


def protection_levels(client: FinamClient, symbol: str, entry: float, plan: dict,
                      trades_cfg: dict) -> tuple[float | None, float | None, dict, dict]:
    """SL/TP для только что открытой позиции.

    Акции — уровни из плана (ATR). Фьючерсы — правило владельца: SL в пунктах
    контракта, TP = 1.5 × SL. Возвращает (SL, TP, план, дополнительные поля).
    """
    sl, tp = plan.get("stop"), plan.get("target")
    extra: dict = {}
    if not is_futures(symbol):
        # Шаг цены: MVID (шаг 0.05) отклоняет SL 39.87 как «неверное значение
        # SLActivationPrice» — уровень плана нужно привести к шагу бумаги.
        try:
            tick = futures_rules.tick_size(client.asset(symbol))
        except Exception:  # noqa: BLE001 - без шага ставим как есть
            tick = 0.0
        if tick > 0:
            sl = futures_rules.align(sl, tick) if sl else sl
            tp = futures_rules.align(tp, tick) if tp else tp
        return sl, tp, plan, extra
    pts = futures_stop_points(trades_cfg, symbol)
    if not pts:
        return None, None, plan, {
            "sltp": {"error": f"для фьючерса {symbol} нет правила стопов в trade_config"},
        }
    tick = futures_rules.tick_size(client.asset(symbol))
    sl, tp = futures_rules.levels(entry, futures_rules.stop_offset(pts, tick))
    sl, tp = futures_rules.align(sl, tick), futures_rules.align(tp, tick)
    plan = {**plan, "stop": sl, "target": tp, "futures_points": pts}
    extra["futures_stop_points"] = pts
    return sl, tp, plan, extra


def execute(client: FinamClient, cand: dict, cfg: dict, now: datetime | None = None) -> dict:
    """Купить лучшего кандидата на size_pct_of_equity % депозита; затем SL/TP."""
    lotsize = int(cand.get("lotsize") or 1)
    symbol = norm_symbol(cand["ticker"])
    price = _entry_price(client, symbol, float(cand.get("last") or 0.0))
    plan = cand.get("plan") or {}

    account = client.account()
    equity = num(account.get("equity"), 0.0) or 0.0
    cash = client.cash_rub()
    trades_cfg = load_config()
    size_pct = size_pct_for(cand, cfg)
    deposit_lots = size_lots(
        equity,
        price,
        lotsize,
        size_pct,
        cash,
        float(trades_cfg.get("max_order_value_rub", 1e12)),
    )
    risk_pct = float(cfg.get("risk_pct_of_equity", 0.5))
    plan_lots = None
    if not is_futures(symbol):
        plan_lots = risk_lots(equity, price, plan.get("stop"), lotsize, risk_pct)
    lots = deposit_lots if plan_lots is None else min(deposit_lots, plan_lots)
    if lots <= 0:
        if plan_lots == 0:
            reason = (
                f"риск {risk_pct}% equity ({equity * risk_pct / 100:.0f} ₽) не покрывает "
                f"и один лот {symbol}: стоп плана {plan.get('stop')} при цене {price} "
                f"(ATR {plan.get('atr_pct')}%)"
            )
        else:
            reason = (
                f"{size_pct}% депозита ({equity * size_pct / 100:.0f} ₽) "
                f"не хватает на лот {symbol} по {price}"
            )
        result = {"status": "skipped", "reason": reason}
        _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_skipped", **result})
        return result
    quantity = lots * lotsize
    value = quantity * price
    min_value = float(cfg.get("min_position_value_rub", 0.0) or 0.0)
    if value < min_value:
        result = {"status": "skipped", "reason": (
            f"позиция {value:.0f} ₽ < минимума {min_value:.0f} ₽ "
            f"({lots} лот × {lotsize} × {price})"
        )}
        _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_skipped", **result})
        return result
    spread = cand.get("spread_pct")
    if spread is not None:
        move_pct = float((cand.get("plan") or {}).get("move_pct", 0.0))
        profit_rub = value * move_pct / 100
        roundtrip_cost = value * (2 * float(cfg.get("commission_pct", 0.075)) + float(spread)) / 100
        if profit_rub < float(cfg.get("cost_multiplier", 4.0)) * roundtrip_cost:
            result = {"status": "skipped", "reason": (
                f"ход до цели {move_pct:.2f}% ({profit_rub:.0f} ₽) < "
                f"{cfg.get('cost_multiplier', 4.0)}× издержек ({roundtrip_cost:.0f} ₽: "
                f"комиссия + спред {spread}%)"
            )}
            _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_skipped", **result})
            return result
    load_after, _ = deposit_load_pct(account, futures_initial_margin(client, account))
    if load_after + value / equity * 100 >= float(cfg["max_deposit_load_pct"]):
        result = {"status": "skipped", "reason": f"после сделки нагрузка превысит {cfg['max_deposit_load_pct']}%"}
        _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_skipped", **result})
        return result

    verdict = preflight(
        client,
        symbol,
        "BUY",
        quantity,
        round(price, 4),
        order_type="ORDER_TYPE_LIMIT",
        now=now,
    )
    if not verdict.ok:
        result = {"status": "blocked", "reason": [c.detail for c in verdict.failures], "card": verdict.card}
        _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_blocked", **result})
        return result

    order = client.place_order(
        symbol, "BUY", quantity, limit_price=round(price, 4), comment="autotrade 1 lot"
    )
    status = order.get("status", "")
    filled = (num(order.get("executed_quantity"), 0.0) or 0.0) >= quantity or status == "ORDER_STATUS_FILLED"
    result: dict = {
        "status": "placed",
        "symbol": symbol,
        "quantity": quantity,
        "lots": lots,
        "deposit_lots": deposit_lots,
        "plan_lots": plan_lots,
        "size_pct": size_pct,
        "limit_price": round(price, 4),
        "order_id": order.get("order_id"),
        "order_status": status,
        "filled": filled,
        "score": cand.get("score"),
        "rank": cand.get("_rank"),
        "plan": plan,
        "flow": cand.get("flow"),
    }

    if not filled and order.get("order_id"):
        fill = wait_for_fill(
            client,
            str(order["order_id"]),
            quantity,
            timeout_s=float(cfg.get("fill_wait_timeout_s", 60.0)),
            poll_s=float(cfg.get("fill_wait_poll_s", 3.0)),
        )
        filled = bool(fill.get("filled"))
        result["fill_wait"] = fill
        result["filled"] = filled
        if fill.get("order_status"):
            result["order_status"] = fill["order_status"]

    if filled and cfg.get("with_protection", True):
        sl, tp, plan, extra = protection_levels(client, symbol, price, plan, trades_cfg)
        result.update(extra)
        if sl and tp:
            sverdict = preflight_sltp(client, symbol, quantity, sl_price=sl, tp_price=tp, now=now)
            if sverdict.ok:
                try:
                    tick = futures_rules.tick_size(client.asset(symbol))
                    sl_limit = futures_rules.align(sl * (1.0 - SL_LIMIT_SLIPPAGE_FRAC), tick)
                    sltp = client.place_sltp(
                        symbol, "SELL", quantity, sl_price=sl, tp_price=tp,
                        sl_limit_price=sl_limit, comment="autotrade",
                    )
                    result["sltp"] = {"order_id": sltp.get("order_id"), "status": sltp.get("status"),
                                      "sl": sl, "tp": tp, "limit": sl_limit}
                except Exception as exc:  # noqa: BLE001 - сделку уже совершили, журнал важнее
                    result["sltp"] = {"error": f"{type(exc).__name__}: {exc}", "sl": sl, "tp": tp}
            else:
                result["sltp"] = {"error": [c.detail for c in sverdict.failures]}
        elif "sltp" not in result:
            result["sltp"] = {"error": "в плане нет стопа/цели"}
    elif not filled:
        result["sltp"] = {"error": "заявка не исполнена — защиту выставить после фила"}
        if str(plan.get("setup")) == "bounce" and order.get("order_id"):
            result["bounce_monitor"] = monitor_bounce_order(
                client, symbol, float(plan.get("stop") or 0.0), str(order.get("order_id"))
            )

    _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade", **result})
    return result


def _bid_price(client: FinamClient, symbol: str, fallback: float) -> float:
    """Цена продажи в шорт — лучший бид стакана."""
    try:
        book = book_summary(client.orderbook(symbol))
        if book.get("best_bid"):
            return float(book["best_bid"])
    except Exception:  # noqa: BLE001
        pass
    return fallback


def execute_short(client: FinamClient, cand: dict, cfg: dict, now: datetime | None = None) -> dict:
    """Открыть шорт: продажа по лучшему биду, стоп сверху, цель снизу; затем SL/TP (side BUY)."""
    lotsize = int(cand.get("lotsize") or 1)
    symbol = norm_symbol(cand["ticker"])
    plan = cand.get("plan") or {}
    price = _bid_price(client, symbol, float(cand.get("last") or 0.0))

    # Не шортим бумагу, которая уже есть в портфеле (лонг или шорт).
    for p in client.positions():
        if p.get("symbol") == symbol and abs(num(p.get("quantity"), 0.0) or 0.0) > 0:
            result = {"status": "skipped", "reason": f"по {symbol} уже есть позиция — шорт не открываем"}
            _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_short_skipped", **result})
            return result

    account = client.account()
    equity = num(account.get("equity"), 0.0) or 0.0
    cash = client.cash_rub()
    trades_cfg = load_config()
    size_pct = size_pct_for(cand, cfg)
    deposit_lots = size_lots(
        equity,
        price,
        lotsize,
        size_pct,
        cash,
        float(trades_cfg.get("max_order_value_rub", 1e12)),
    )
    risk_pct = float(cfg.get("risk_pct_of_equity", 0.5))
    plan_lots = risk_lots_short(equity, price, plan.get("stop"), lotsize, risk_pct)
    lots = deposit_lots if plan_lots is None else min(deposit_lots, plan_lots)
    if lots <= 0:
        if plan_lots == 0:
            reason = (
                f"риск {risk_pct}% equity ({equity * risk_pct / 100:.0f} ₽) не покрывает "
                f"и один лот {symbol}: стоп плана {plan.get('stop')} при цене {price} "
                f"(ATR {plan.get('atr_pct')}%)"
            )
        else:
            reason = (
                f"{size_pct}% депозита ({equity * size_pct / 100:.0f} ₽) "
                f"не хватает на лот {symbol} по {price}"
            )
        result = {"status": "skipped", "reason": reason, "direction": -1}
        _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_short_skipped", **result})
        return result

    quantity = lots * lotsize
    value = quantity * price
    min_value = float(cfg.get("min_position_value_rub", 0.0) or 0.0)
    if value < min_value:
        result = {"status": "skipped", "direction": -1, "reason": (
            f"шорт {value:.0f} ₽ < минимума {min_value:.0f} ₽ "
            f"({lots} лот × {lotsize} × {price})"
        )}
        _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_short_skipped", **result})
        return result
    spread = cand.get("spread_pct")
    if spread is not None:
        move_pct = float((cand.get("plan") or {}).get("move_pct", 0.0))
        profit_rub = value * move_pct / 100
        roundtrip_cost = value * (2 * float(cfg.get("commission_pct", 0.075)) + float(spread)) / 100
        if profit_rub < float(cfg.get("cost_multiplier", 4.0)) * roundtrip_cost:
            result = {"status": "skipped", "direction": -1, "reason": (
                f"шорт: ход до цели {move_pct:.2f}% ({profit_rub:.0f} ₽) < "
                f"{cfg.get('cost_multiplier', 4.0)}× издержек ({roundtrip_cost:.0f} ₽)"
            )}
            _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_short_skipped", **result})
            return result
    load_after, _ = deposit_load_pct(account, futures_initial_margin(client, account))
    if load_after + value / equity * 100 >= float(cfg["max_deposit_load_pct"]):
        result = {"status": "skipped", "reason": f"после сделки нагрузка превысит {cfg['max_deposit_load_pct']}%", "direction": -1}
        _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_short_skipped", **result})
        return result

    verdict = preflight(
        client,
        symbol,
        "SELL",
        quantity,
        round(price, 4),
        order_type="ORDER_TYPE_LIMIT",
        now=now,
        allow_short=True,
    )
    if not verdict.ok:
        result = {"status": "blocked", "reason": [c.detail for c in verdict.failures], "card": verdict.card, "direction": -1}
        _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_short_blocked", **result})
        return result

    order = client.place_order(
        symbol, "SELL", quantity, limit_price=round(price, 4), comment="autotrade short"
    )
    status = order.get("status", "")
    filled = (num(order.get("executed_quantity"), 0.0) or 0.0) >= quantity or status == "ORDER_STATUS_FILLED"
    result: dict = {
        "status": "placed",
        "direction": -1,
        "symbol": symbol,
        "quantity": quantity,
        "lots": lots,
        "deposit_lots": deposit_lots,
        "plan_lots": plan_lots,
        "size_pct": size_pct,
        "limit_price": round(price, 4),
        "order_id": order.get("order_id"),
        "order_status": status,
        "filled": filled,
        "score": cand.get("score"),
        "rank": cand.get("_rank"),
        "plan": plan,
        "flow": cand.get("flow"),
    }

    if not filled and order.get("order_id"):
        fill = wait_for_fill(
            client,
            str(order["order_id"]),
            quantity,
            timeout_s=float(cfg.get("fill_wait_timeout_s", 60.0)),
            poll_s=float(cfg.get("fill_wait_poll_s", 3.0)),
        )
        filled = bool(fill.get("filled"))
        result["fill_wait"] = fill
        result["filled"] = filled
        if fill.get("order_status"):
            result["order_status"] = fill["order_status"]

    if filled and cfg.get("with_protection", True):
        sl, tp = plan.get("stop"), plan.get("target")
        try:
            tick = futures_rules.tick_size(client.asset(symbol))
        except Exception:  # noqa: BLE001
            tick = 0.0
        if tick > 0:
            sl = futures_rules.align(sl, tick) if sl else sl
            tp = futures_rules.align(tp, tick) if tp else tp
        if sl and tp:
            sl_limit = futures_rules.align(sl * (1.0 + SL_LIMIT_SLIPPAGE_FRAC), tick) if tick > 0 else sl * (1.0 + SL_LIMIT_SLIPPAGE_FRAC)
            sverdict = preflight_sltp(
                client, symbol, quantity, sl_price=sl, tp_price=tp, side="BUY", now=now, allow_short=True
            )
            if sverdict.ok:
                try:
                    sltp = client.place_sltp(
                        symbol, "BUY", quantity, sl_price=sl, tp_price=tp,
                        sl_limit_price=sl_limit, comment="autotrade short",
                    )
                    result["sltp"] = {"order_id": sltp.get("order_id"), "status": sltp.get("status"),
                                      "sl": sl, "tp": tp, "limit": sl_limit}
                except Exception as exc:  # noqa: BLE001
                    result["sltp"] = {"error": f"{type(exc).__name__}: {exc}", "sl": sl, "tp": tp}
            else:
                result["sltp"] = {"error": [c.detail for c in sverdict.failures], "sl": sl, "tp": tp}
        else:
            result["sltp"] = {"error": "в плане нет стопа/цели"}
    elif not filled:
        result["sltp"] = {"error": "заявка не исполнена — защиту выставить после фила"}

    _journal({"ts": datetime.now(MSK).isoformat(), "action": "autotrade_short", **result})
    return result


def maybe_short(client: FinamClient, short_candidates: list[dict], cfg: dict | None = None,
                now: datetime | None = None) -> dict:
    """Одна шорт-сделка по тому же правилу сделок/нагрузки (если allow_short)."""
    cfg = autotrade_cfg(cfg)
    if not cfg.get("allow_short"):
        return {"traded": False, "short": True, "reason": "автошорт выключен (allow_short=false)"}
    state = check_rule(client, cfg, now)
    if not state["allowed"]:
        return {"traded": False, "short": True, "state": state}
    orders = client.orders()
    traded_today = today_traded_symbols(orders, now)
    fresh = [c for c in short_candidates if norm_symbol(c["ticker"]) not in traded_today]
    best = pick_best(fresh, cfg)
    if best is None:
        return {"traded": False, "short": True, "state": state,
                "reason": "нет шорт-кандидатов, проходящих критерии надёжности"}
    result = execute_short(client, best, cfg, now)
    return {"traded": result.get("status") == "placed", "short": True, "state": state,
            "pick": best.get("ticker"), "result": result}


def maybe_trade(client: FinamClient, candidates: list[dict], cfg: dict | None = None, now: datetime | None = None) -> dict:
    """Проверить правило и, если можно, совершить одну сделку.

    Сначала — только тикеры, по которым сегодня сделок не было. Если среди
    них нет надёжных кандидатов, разрешается вторая покупка уже купленного
    сегодня тикера (`max_buys_per_symbol_per_day`, по умолчанию 2).
    """
    cfg = autotrade_cfg(cfg)
    state = check_rule(client, cfg, now)
    if not state["allowed"]:
        return {"traded": False, "state": state}

    orders = client.orders()
    traded_today = today_traded_symbols(orders, now)
    limit_per_symbol = int(cfg.get("max_trades_per_symbol_per_day", 1))
    fresh = candidates
    if limit_per_symbol > 0:
        fresh = [c for c in candidates if norm_symbol(c["ticker"]) not in traded_today]
    best = pick_best(fresh, cfg)
    repeat = False
    if best is None:
        max_buys = int(cfg.get("max_buys_per_symbol_per_day", 2))
        if max_buys > limit_per_symbol:
            bought = today_buys_by_symbol(orders, now)
            retry = [
                c for c in candidates
                if bought.get(norm_symbol(c["ticker"]), 0) < max_buys
            ]
            best = pick_best(retry, cfg)
            repeat = best is not None
    if best is None:
        return {"traded": False, "state": state, "reason": "нет кандидатов, проходящих критерии надёжности"}
    result = execute(client, best, cfg, now)
    if repeat:
        result["repeat_buy"] = True
        result["repeat_reason"] = (
            f"свободных тикеров нет — вторая покупка {best.get('ticker')} "
            f"(лимит {cfg.get('max_buys_per_symbol_per_day')} покупки/день)"
        )
    return {"traded": result.get("status") == "placed", "state": state,
            "pick": best.get("ticker"), "repeat": repeat, "result": result}


def render(result: dict) -> str:
    state = result.get("state") or {}
    head = "Автошорт (шорт)" if result.get("short") else "Автоторговля"
    reason = state.get("reason") or result.get("reason") or ""
    lines = [
        f"{head}: {'сделка' if result.get('traded') else 'пропуск'} — {reason}",
        f"  сделок сегодня: {state.get('trades_today')}, нагрузка: {state.get('load_pct')}%",
    ]
    if result.get("pick"):
        lines.append(f"  выбран: {result['pick']}")
    if result.get("repeat"):
        lines.append(f"  повторная покупка: {result.get('pick')} (свободных тикеров нет)")
    if not result.get("traded") and result.get("reason"):
        lines.append(f"  причина: {result['reason']}")
    res = result.get("result") or {}
    if res.get("order_id"):
        lines.append(
            f"  заявка {res['order_id']}: {res.get('symbol')} x{res.get('quantity')} "
            f"({res.get('lots')} лот, ~{res.get('size_pct')}% депозита) @{res.get('limit_price')} "
            f"({res.get('order_status')})"
        )
    if res.get("sltp"):
        sltp = res["sltp"]
        if sltp.get("order_id"):
            lines.append(f"  защита {sltp['order_id']}: SL {sltp.get('sl')} / TP {sltp.get('tp')}")
        elif sltp.get("error"):
            lines.append(f"  защита: {sltp['error']}")
    if res.get("reason"):
        lines.append(f"  пропуск: {res['reason']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Автоторговля по правилу сделок/нагрузки")
    parser.add_argument("--dry-run", action="store_true", help="только показать решение")
    parser.add_argument("--top", type=int, default=8)
    args = parser.parse_args(argv)

    import screener

    client = FinamClient()
    account = client.account()
    equity = num(account.get("equity"), 0.0) or 0.0
    cash = client.cash_rub()
    result_screen = screener.screen(equity=equity, cash=cash, top=args.top, pin=screener.load_pins())
    result_screen["candidates"] = enrich_candidates(client, result_screen["candidates"])
    result_screen["candidates"].sort(key=lambda c: c["score"], reverse=True)
    cfg = autotrade_cfg()
    state = check_rule(client, cfg)
    print(render({"traded": False, "state": state}))
    best = pick_best(result_screen["candidates"], cfg)
    if best:
        print(f"кандидат: {best['ticker']} score={best['score']} rank={best.get('_rank')} "
              f"ход {best['plan']['move_pct']}% спред {best.get('spread_pct')}%")
    else:
        print("кандидатов нет")
    if args.dry_run:
        return 0
    result = maybe_trade(client, result_screen["candidates"], cfg)
    print(render(result))
    return 0 if result.get("traded") or not result.get("result") else 3


if __name__ == "__main__":
    raise SystemExit(main())
