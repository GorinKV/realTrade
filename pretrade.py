#!/usr/bin/env python3
"""Предторговая проверка Финама: лимиты, ликвидность, поток, дубли.

Финам — единственная площадка исполнения (T-Инвест только данные).
Проверка обязательна перед каждой заявкой, потому что у Финама есть
ограничения по инструментам, ценам и плечу, а API-ошибка стоит времени.

Блокирующие проверки (заявка не уходит):
  * инструмент не торгуется / нет long;
  * количество не кратно лоту;
  * нет свежей котировки (старше quote_max_age_sec);
  * спред шире max_spread_pct;
  * в стакане на лучших уровнях меньше, чем нужно;
  * лимитная цена отличается от последней больше max_price_deviation_pct;
  * не хватает кэша (BUY) или позиции (SELL);
  * стоимость заявки выше max_order_value_rub или доли equity;
  * уже есть активная заявка по этому символу в ту же сторону;
  * вне торговой сессии или в выходной день (в вечернюю сессию входы
    запрещены, разрешено только закрытие позиции);
  * фьючерс: больше лимита входов в день или меньше паузы после стопа.

Предупреждения (не блокируют): широкий спред при маркет-заявке;
для защитных SL/TP — вне сессии (стоп можно ставить и после закрытия).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from finam_client import FinamClient, book_summary, norm_symbol, num
import trading_schedule

MSK = ZoneInfo("Europe/Moscow")
CONFIG_FILE = Path(__file__).with_name("trade_config.json")

DEFAULT_CONFIG: dict = {
    "max_spread_pct": 0.4,
    "max_price_deviation_pct": 1.0,
    "max_order_value_rub": 50_000,
    "max_position_share_pct": 25.0,
    "commission_pct": 0.075,          # проверено по отчёту Finam: 0.065% брокер + 0.01% бирж. сбор
    "risk_pct": 0.5,
    "quote_max_age_sec": 300,
    "allow_market_orders": True,
    "session": {
        "start": "07:15", "end": "18:40",
        "evening_start": "19:00", "evening_end": "23:50",
        "allow_evening_entries": False,
        "no_entry_last_min": 15,
    },
    "futures_limits": {
        "max_entries_per_symbol_per_day": 2,
        "pause_after_stop_min": 60,
    },
}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    blocking: bool = True


@dataclass
class Verdict:
    ok: bool
    checks: list[Check] = field(default_factory=list)
    card: dict = field(default_factory=dict)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.blocking]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and not c.blocking]

    def render(self) -> str:
        lines = ["ПРЕДТОРГОВАЯ ПРОВЕРКА ФИНАМ:"]
        for c in self.checks:
            mark = "✅" if c.ok else ("⛔" if c.blocking else "⚠️")
            lines.append(f"  {mark} {c.name}: {c.detail}")
        if self.card:
            lines.append("")
            lines.append("Карточка: " + json.dumps(self.card, ensure_ascii=False))
        lines.append("")
        lines.append("ИТОГ: " + ("можно выставлять" if self.ok else "ЗАПРЕЩЕНО — исправьте пункты выше"))
        return "\n".join(lines)


def load_config(path: Path = CONFIG_FILE) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        user = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    for key, value in user.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    return cfg


def _session_state(now: datetime, cfg: dict) -> tuple[str, str]:
    """Состояние окна: main / evening / evening_closed / closed / weekend."""
    session = cfg.get("session") or {}
    now = now.astimezone(MSK)
    if not trading_schedule.is_trading_day(now):
        return "weekend", "выходной день по расписанию MOEX (биржа не торгует)"
    minutes = now.hour * 60 + now.minute

    def parse(text: str, fallback: int) -> int:
        try:
            hh, mm = text.split(":")
            return int(hh) * 60 + int(mm)
        except (ValueError, AttributeError):
            return fallback

    start = parse(session.get("start", "07:15"), 435)
    end = parse(session.get("end", "18:40"), 1120)
    ev_start = parse(session.get("evening_start", "19:00"), 1140)
    ev_end = parse(session.get("evening_end", "23:50"), 1430)
    if start <= minutes <= end:
        return "main", "основная сессия"
    if ev_start <= minutes <= ev_end:
        if bool(session.get("allow_evening_entries", False)):
            return "evening", "вечерняя сессия"
        return "evening_closed", "вечерняя сессия — новые входы запрещены (закрытие можно)"
    return "closed", "вне торговой сессии (заявка может встать в очередь)"


def _in_session(now: datetime, cfg: dict) -> tuple[bool, str]:
    state, note = _session_state(now, cfg)
    return state in ("main", "evening"), note


def _session_end_min(cfg: dict) -> int:
    session = cfg.get("session") or {}
    try:
        hh, mm = str(session.get("end", "18:40")).split(":")
        return int(hh) * 60 + int(mm)
    except (ValueError, AttributeError):
        return 18 * 60 + 40


def late_entry_block(now: datetime, cfg: dict) -> tuple[bool, str]:
    """Запрет новых входов в последние N минут основной сессии.

    Правило владельца 29.12.2026 (идея 2): за 15 минут до закрытия
    основной сессии новые входы не открываем — не успеваем сопровождать
    позицию и получаем вход на закрытии. Закрытие позиций разрешено.
    """
    session = cfg.get("session") or {}
    try:
        tail = float(session.get("no_entry_last_min", 15) or 0)
    except (TypeError, ValueError):
        tail = 15.0
    if tail <= 0:
        return False, ""
    now_msk = now.astimezone(MSK)
    minutes = now_msk.hour * 60 + now_msk.minute
    end = _session_end_min(cfg)
    start = end - int(round(tail))
    if start <= minutes <= end:
        return True, (f"последние {tail:g} мин основной сессии "
                      f"({start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d}) — "
                      f"новые входы запрещены")
    return False, ""


def _is_futures_symbol(symbol: str) -> bool:
    return str(symbol or "").upper().endswith("@RTSX")


def _parse_order_ts(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.year < 2000:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK)


def _futures_day_guard(client: FinamClient, symbol: str, side: str, now: datetime,
                       cfg: dict) -> list[Check]:
    """Лимит входов по фьючерсу в день и пауза после стопа (правило 23.12.2026).

    Кейс BTZ6 07.12: три входа BUY за 2 часа и три стопа, −696 ₽.
    Считаем исполненные входы в ту же сторону за сегодня (MSK) и смотрим
    последний SL_EXECUTED по инструменту (время — withdraw_at/accept_at).
    """
    limits = cfg.get("futures_limits") or {}
    max_entries = int(limits.get("max_entries_per_symbol_per_day", 2))
    pause_min = float(limits.get("pause_after_stop_min", 60))
    try:
        orders = client.orders()
    except Exception as exc:  # noqa: BLE001 - нет доступа к истории заявок
        return [Check("фьючерс: лимиты", False, f"не удалось проверить ({exc})")]
    now_msk = now.astimezone(MSK)
    today = now_msk.date()
    want_side = "SIDE_BUY" if side.upper() in {"BUY", "SIDE_BUY"} else "SIDE_SELL"
    # Дочерние исполнения, порождённые SL/TP, — это выход, а не новый вход.
    sltp_children = {
        str(o.get("triggered_order_id"))
        for o in (orders or [])
        if o.get("sltp_order") and o.get("triggered_order_id")
    }
    entries = 0
    last_stop: datetime | None = None
    stop_time_unknown = False
    for order in orders or []:
        body = order.get("order") or {}
        sltp = order.get("sltp_order") or {}
        sym = body.get("symbol") or sltp.get("symbol")
        if sym != symbol:
            continue
        status = str(order.get("status") or "")
        if "SL_EXECUTED" in status:
            ts = (_parse_order_ts(order.get("withdraw_at"))
                  or _parse_order_ts(order.get("transact_at"))
                  or _parse_order_ts(order.get("accept_at")))
            if ts and ts.date() == today:
                last_stop = ts if last_stop is None or ts > last_stop else last_stop
            elif not ts:
                acc = _parse_order_ts(order.get("accept_at"))
                if acc and acc.date() == today:
                    stop_time_unknown = True
            continue
        if sltp:
            continue  # защитная заявка, не вход
        if str(order.get("order_id") or "") in sltp_children:
            continue  # исполнение по SL/TP, а не новый вход
        if (num(order.get("executed_quantity"), 0.0) or 0.0) <= 0:
            continue
        ts = (_parse_order_ts(order.get("transact_at"))
              or _parse_order_ts(order.get("withdraw_at"))
              or _parse_order_ts(order.get("accept_at")))
        if not ts or ts.date() != today:
            continue
        oside = str(body.get("side") or order.get("side") or "").upper()
        if oside == want_side or oside == want_side.replace("SIDE_", ""):
            entries += 1
    checks = [Check(
        "фьючерс: лимит входов",
        entries < max_entries,
        f"{symbol} {want_side}: входов сегодня {entries} из {max_entries}",
    )]
    pause_ok = True
    if last_stop is not None:
        elapsed = (now_msk - last_stop).total_seconds() / 60
        if elapsed < pause_min:
            pause_ok = False
            note = (f"стоп был {last_stop:%H:%M} МСК ({elapsed:.0f} мин назад), "
                    f"пауза {pause_min:.0f} мин")
        else:
            note = f"после стопа {last_stop:%H:%M} прошло {elapsed:.0f} мин ≥ {pause_min:.0f}"
    elif stop_time_unknown:
        pause_ok = False
        note = "стоп-лосс сработал сегодня (время не передано) — пауза до следующего дня"
    else:
        note = "стопов сегодня не было"
    checks.append(Check("фьючерс: пауза после стопа", pause_ok, note))
    return checks


def _quote_age_sec(quote: dict) -> float | None:
    ts = quote.get("timestamp")
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()


def _position_qty(client: FinamClient, symbol: str) -> float:
    symbol = norm_symbol(symbol)
    for p in client.positions():
        if p.get("symbol") == symbol:
            return num(p.get("quantity"), 0.0) or 0.0
    return 0.0


def _has_duplicate(client: FinamClient, symbol: str, side: str) -> str | None:
    symbol = norm_symbol(symbol)
    for order in client.active_orders():
        if order.get("status") not in {"ORDER_STATUS_NEW", "ORDER_STATUS_PARTIALLY_FILLED", "ORDER_STATUS_WATCHING"}:
            continue
        body = order.get("order") or {}
        sltp = order.get("sltp_order") or {}
        order_symbol = body.get("symbol") or sltp.get("symbol")
        order_side = body.get("side") or sltp.get("side")
        if order_symbol == symbol and order_side == side:
            return str(order.get("order_id"))
    return None


def preflight(
    client: FinamClient,
    symbol: str,
    side: str,
    quantity: int,
    limit_price: float | None = None,
    *,
    order_type: str = "ORDER_TYPE_LIMIT",
    cfg: dict | None = None,
    now: datetime | None = None,
    allow_short: bool = False,
) -> Verdict:
    cfg = cfg or load_config()
    now = now or datetime.now(MSK)
    symbol = norm_symbol(symbol)
    side = "SIDE_BUY" if side.upper() in {"BUY", "SIDE_BUY"} else "SIDE_SELL"
    checks: list[Check] = []

    # 1. Инструмент и лот
    lotsize = 1
    params: dict = {}
    try:
        params = client.asset_params(symbol)
        trade_lot = num(params.get("trade_lot_size")) or 1.0
        lotsize = int(trade_lot) or 1
        tradeable = bool(params.get("tradeable")) and bool(params.get("is_tradable", True))
        checks.append(Check("инструмент", tradeable, f"{symbol}: tradeable={tradeable}, лот {lotsize}"))
        if side == "SIDE_BUY":
            longable = (params.get("longable") or {}).get("value", "")
            checks.append(Check("покупка разрешена", longable == "AVAILABLE", f"longable={longable or '—'}"))
    except Exception as exc:  # noqa: BLE001 - API может не знать символ
        checks.append(Check("инструмент", False, f"{symbol}: {exc}"))

    checks.append(
        Check(
            "кратность лоту",
            lotsize > 0 and quantity % lotsize == 0,
            f"{quantity} шт / лот {lotsize}",
        )
    )

    # 2. Котировка и стакан
    quote: dict = {}
    book: dict = {}
    last = bid = ask = None
    try:
        quote = client.quote(symbol)
        last, bid, ask = num(quote.get("last")), num(quote.get("bid")), num(quote.get("ask"))
        age = _quote_age_sec(quote)
        fresh = age is not None and age <= float(cfg["quote_max_age_sec"])
        checks.append(Check("котировка", bool(last) and fresh, f"last={last}, возраст {age:.0f} c" if age is not None else "нет метки времени"))
        book = book_summary(client.orderbook(symbol))
        spread = book.get("spread_pct")
        spread_ok = spread is not None and spread <= float(cfg["max_spread_pct"])
        checks.append(Check("спред", spread_ok, f"{spread:.2f}%" if spread is not None else "нет стакана"))
        if cfg.get("check_depth", True):
            depth_ok = (book.get("ask_depth") or 0) >= quantity if side == "SIDE_BUY" else (book.get("bid_depth") or 0) >= quantity
            checks.append(
                Check(
                    "глубина стакана",
                    bool(depth_ok),
                    f"биды {book.get('bid_depth') or 0:.0f} / аски {book.get('ask_depth') or 0:.0f} шт, нужно {quantity}",
                )
            )
        else:
            # Сетап плотностей ставит лимит на уровне кластера, а не по
            # лучшему bid/ask: глубина топ-5 уровней к такой заявке не относится.
            checks.append(Check("глубина стакана", True, "пропущена для лимита на кластере", blocking=False))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("котировка", False, f"ошибка данных: {exc}"))

    # 3. Цена
    effective = limit_price or last or 0.0
    if order_type == "ORDER_TYPE_MARKET" or limit_price is None:
        if not cfg.get("allow_market_orders", True):
            checks.append(Check("маркет-заявка", False, "маркет-заявки запрещены конфигом"))
        elif last:
            checks.append(Check("тип заявки", True, "MARKET — исполнение по рынку, возможен проскальзывание", blocking=False))
    elif last:
        deviation = abs(limit_price / last - 1) * 100
        checks.append(
            Check(
                "отклонение цены",
                deviation <= float(cfg["max_price_deviation_pct"]),
                f"лимит {limit_price} vs last {last}: {deviation:.2f}% (макс {cfg['max_price_deviation_pct']}%)",
            )
        )

    # 4. Кэш / позиция
    have_pos = 0.0
    try:
        cash = client.cash_rub()
        if side == "SIDE_BUY":
            need = effective * quantity * (1 + float(cfg["commission_pct"]) / 100)
            allow_margin = bool(cfg.get("allow_margin", False))
            checks.append(
                Check(
                    "кэш",
                    cash >= need,
                    (f"нужно {need:,.2f} ₽, есть {cash:,.2f} ₽".replace(",", " ")
                     + (" — допускается маржа сетапа (лимит 120%)" if allow_margin and cash < need else "")),
                    blocking=not allow_margin,
                )
            )
        else:
            have = have_pos = _position_qty(client, symbol)
            if have >= quantity:
                checks.append(Check("позиция", True, f"продаём {quantity} из {have:.0f} шт"))
            elif allow_short:
                shortable = str((params.get("shortable") or {}).get("value") or "").upper()
                checks.append(
                    Check(
                        "шорт",
                        shortable in {"", "AVAILABLE"},
                        f"позиции {have:.0f} шт — шорт {quantity} шт, shortable={shortable or '—'}",
                    )
                )
            else:
                checks.append(Check("позиция", have >= quantity, f"продаём {quantity} из {have:.0f} шт"))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("счёт", False, f"не удалось получить счёт: {exc}"))
    # Для BUY короткая позиция могла быть получена только в шорте — проверяем отдельно.
    if side == "SIDE_BUY":
        try:
            have_pos = _position_qty(client, symbol)
        except Exception:  # noqa: BLE001
            pass
    is_closing = (
        (side == "SIDE_SELL" and not allow_short and have_pos >= quantity)
        or (side == "SIDE_BUY" and have_pos <= -quantity and quantity > 0)
    )

    # 5. Стоимость и доля equity
    equity = 0.0
    try:
        equity = client.equity()
    except Exception:  # noqa: BLE001
        pass
    value = effective * quantity
    checks.append(
        Check(
            "стоимость заявки",
            value <= float(cfg["max_order_value_rub"]),
            f"{value:,.2f} ₽ (макс {cfg['max_order_value_rub']:,.0f} ₽)".replace(",", " "),
        )
    )
    if equity > 0:
        share = value / equity * 100
        checks.append(
            Check(
                "доля equity",
                share <= float(cfg["max_position_share_pct"]),
                f"{share:.1f}% equity (макс {cfg['max_position_share_pct']}%)",
            )
        )

    # 6. Дубли и сессия
    try:
        dup = _has_duplicate(client, symbol, side)
        checks.append(Check("дубли", dup is None, f"уже есть активная заявка {dup}" if dup else "активных нет"))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("дубли", False, f"не удалось проверить: {exc}"))
    session_state, session_note = _session_state(now, cfg)
    session_ok = session_state in ("main", "evening")
    if session_state == "evening_closed" and is_closing:
        session_ok = True
        session_note = "вечерняя сессия — только закрытие позиции"
    if session_state == "main" and not is_closing:
        late, late_note = late_entry_block(now, cfg)
        if late:
            session_ok = False
            session_note = late_note
    checks.append(Check("сессия", session_ok, session_note))
    if _is_futures_symbol(symbol) and not is_closing:
        checks.extend(_futures_day_guard(client, symbol, side, now, cfg))

    ok = not any(not c.ok and c.blocking for c in checks)
    card = {
        "account_id": client.account_id,
        "symbol": symbol,
        "side": side,
        "type": order_type,
        "quantity": quantity,
        "lots": quantity // lotsize if lotsize else quantity,
        "limit_price": limit_price,
        "last": last,
        "bid": bid,
        "ask": ask,
        "value_rub": round(value, 2),
        "commission_rub": round(value * float(cfg["commission_pct"]) / 100, 2),
        "spread_pct": round(book["spread_pct"], 3) if book.get("spread_pct") is not None else None,
    }
    return Verdict(ok=ok, checks=checks, card=card)


def preflight_sltp(
    client: FinamClient,
    symbol: str,
    quantity: int,
    *,
    sl_price: float | None,
    tp_price: float | None,
    side: str = "SIDE_SELL",
    cfg: dict | None = None,
    now: datetime | None = None,
    allow_short: bool = False,
) -> Verdict:
    """Проверка защитной SL/TP: геометрия, позиция, дубли, спред."""
    cfg = cfg or load_config()
    symbol = norm_symbol(symbol)
    checks: list[Check] = []
    quote = client.quote(symbol)
    last = num(quote.get("last"))
    book = book_summary(client.orderbook(symbol))
    is_short = allow_short and side.upper() in {"BUY", "SIDE_BUY"}

    have = _position_qty(client, symbol)
    if is_short:
        checks.append(Check("позиция", abs(min(have, 0.0)) >= quantity,
                            f"защищаем шорт {quantity} из {abs(min(have, 0.0)):.0f} шт"))
    else:
        checks.append(Check("позиция", have >= quantity, f"защищаем {quantity} из {have:.0f} шт"))

    min_stop = float(cfg.get("sltp_min_stop_pct", 0.05))
    min_take = float(cfg.get("sltp_min_take_pct", 0.05))
    max_stop = float(cfg.get("sltp_max_stop_pct", 20.0))
    max_take = float(cfg.get("sltp_max_take_pct", 50.0))
    if last is None:
        checks.append(Check("котировка", False, "нет последней цены"))
    elif is_short:
        if sl_price is not None:
            dist = (sl_price - last) / last * 100
            ok = min_stop <= dist <= max_stop
            checks.append(Check("стоп", ok, f"SL {sl_price} = +{dist:.2f}% от last {last} (допустимо {min_stop:g}–{max_stop:g}%)"))
        if tp_price is not None:
            dist = (last - tp_price) / last * 100
            ok = min_take <= dist <= max_take
            checks.append(Check("тейк", ok, f"TP {tp_price} = −{dist:.2f}% от last {last} (допустимо {min_take:g}–{max_take:g}%)"))
        if sl_price is not None and tp_price is not None:
            checks.append(Check("геометрия", tp_price < last < sl_price, f"TP {tp_price} < last {last} < SL {sl_price}"))
    else:
        if sl_price is not None:
            dist = (last - sl_price) / last * 100
            ok = min_stop <= dist <= max_stop
            checks.append(Check("стоп", ok, f"SL {sl_price} = {dist:.2f}% от last {last} (допустимо {min_stop:g}–{max_stop:g}%)"))
        if tp_price is not None:
            dist = (tp_price - last) / last * 100
            ok = min_take <= dist <= max_take
            checks.append(Check("тейк", ok, f"TP {tp_price} = +{dist:.2f}% от last {last} (допустимо {min_take:g}–{max_take:g}%)"))
        if sl_price is not None and tp_price is not None:
            checks.append(Check("геометрия", sl_price < last < tp_price, f"SL {sl_price} < last {last} < TP {tp_price}"))

    spread = book.get("spread_pct")
    checks.append(
        Check(
            "спред",
            spread is not None and spread <= float(cfg["max_spread_pct"]),
            f"{spread:.2f}%" if spread is not None else "нет стакана",
            blocking=False,
        )
    )
    prot_side = "SIDE_BUY" if is_short else "SIDE_SELL"
    dup = _has_duplicate(client, symbol, prot_side)
    checks.append(Check("дубли", dup is None, f"уже есть {prot_side}-заявка {dup}" if dup else "нет", blocking=False))
    session_ok, session_note = _in_session(now or datetime.now(MSK), cfg)
    checks.append(Check("сессия", session_ok, session_note, blocking=False))

    ok = not any(not c.ok and c.blocking for c in checks)
    card = {
        "account_id": client.account_id,
        "symbol": symbol,
        "side": side,
        "quantity": quantity,
        "sl_price": sl_price,
        "tp_price": tp_price,
        "last": last,
        "spread_pct": round(spread, 3) if spread is not None else None,
    }
    return Verdict(ok=ok, checks=checks, card=card)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Предторговая проверка Финама")
    parser.add_argument("symbol")
    parser.add_argument("--side", default="BUY", choices=["BUY", "SELL", "SIDE_BUY", "SIDE_SELL"])
    parser.add_argument("--qty", type=int, required=True)
    parser.add_argument("--limit", type=float)
    parser.add_argument("--market", action="store_true")
    args = parser.parse_args(argv)
    client = FinamClient()
    order_type = "ORDER_TYPE_MARKET" if args.market else "ORDER_TYPE_LIMIT"
    verdict = preflight(client, args.symbol, args.side, args.qty, args.limit, order_type=order_type)
    print(verdict.render())
    return 0 if verdict.ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
