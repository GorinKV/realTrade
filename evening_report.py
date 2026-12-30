#!/usr/bin/env python3
"""Отчёт по счёту Finam (утро/вечер): открытые и закрытые позиции с числом дней.

Считает «дней в позиции» по фактическим сделкам брокера (FIFO):
  * для открытой позиции — от самой ранней ещё не закрытой сделки;
  * для закрытой — средневзвешенное число дней между открытием и закрытием.

FIFO двусторонний: BUY сначала закрывает шорты, остаток становится лонгом;
SELL сначала закрывает лонги, остаток открывает шорт. Плечи РЕПО (парные
SELL/BUY одного объёма в одну секунду без trade_id) отбрасываются: их BUY —
не покупка в позицию, а возврат займа.

Запуск: python evening_report.py [--no-telegram] [--days 365] [--mode ...]
Расписание (МСК):
  06:50 --mode morning  — утренний отчёт, итоги предыдущего дня;
  18:55 --mode interim  — промежуточный, итоги основной сессии до вечерней;
  23:55 --mode full     — полный за день, вместе с вечерней сессией.
Без --mode режим определяется по времени (до 07:00 — утренний, после 22:00 — полный).
Результат: /opt/app/scripts/analysis/evening_latest.md, evening_<режим>.md + Telegram.
"""
from __future__ import annotations

import argparse
import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from finam_client import FinamClient, norm_symbol, num
from job_retry import run_with_retries
from pretrade import load_config

OUT = Path("/opt/app/scripts/analysis")
TELEGRAM_CONF = Path("/opt/app/telegram.local.json")
MSK = ZoneInfo("Europe/Moscow")
DEFAULT_DAYS = 365
TRADES_LIMIT = 1000  # API отдаёт не больше 1000 сделок на запрос
SPLIT_FLOOR = timedelta(hours=1)  # мельче не дробим: защита от лавины запросов
FUTURES_SUFFIX = "@RTSX"


@dataclass
class Lot:
    qty: float
    price: float
    ts: datetime | None
    order_id: str | None = None
    side: str = "BUY"  # BUY — лонг, SELL — шорт


def _parse_ts(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(MSK)
    except (ValueError, AttributeError):
        return None


def _request_trades(client: FinamClient, start: datetime, end: datetime) -> list[dict]:
    query = urllib.parse.urlencode({
        "interval.startTime": start.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval.endTime": end.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": str(TRADES_LIMIT),
    })
    return client.request(
        "GET", f"/accounts/{client.account_id}/trades?{query}"
    ).get("trades") or []


def _fetch_range(client: FinamClient, start: datetime, end: datetime) -> list[dict]:
    """Забирает сделки за интервал, дробя его при упоре в лимит 1000.

    Одна крупная заявка может дать сотни частичных исполнений (AKGP: 975
    сделок в одном окне) — тогда API молча обрезает историю, FIFO теряет
    более ранние покупки и считает их по нулевой цене. Поэтому интервал
    рекурсивно делится пополам, пока ответ не станет меньше лимита.
    """
    rows = _request_trades(client, start, end)
    if len(rows) >= TRADES_LIMIT and (end - start) > SPLIT_FLOOR:
        mid = start + (end - start) / 2
        return _fetch_range(client, start, mid) + _fetch_range(client, mid, end)
    return rows


def drop_repo(rows: list[dict]) -> list[dict]:
    """Убирает плечи РЕПО из выдачи сделок.

    Finam отдаёт финансирование короткой позиции двумя сделками в одну секунду
    (15:15 МСК) без trade_id и order_id: SELL и BUY одного объёма с разницей
    в цене — ставкой РЕПО. Если их не отбросить, BUY из пары оседает в FIFO
    фантомным лонгом и через месяцы даёт фиктивную прибыль при продаже.
    Одиночные сделки без id (ручные поручения) сохраняются.
    """
    kept: list[dict] = []
    paired: dict[tuple, list[dict]] = {}
    for r in rows:
        if r.get("trade_id") or r.get("order_id"):
            kept.append(r)
            continue
        paired.setdefault((r.get("symbol"), r.get("timestamp")), []).append(r)
    for group in paired.values():
        sell = sum(num(x.get("size"), 0.0) or 0.0 for x in group if x.get("side") == "SIDE_SELL")
        buy = sum(num(x.get("size"), 0.0) or 0.0 for x in group if x.get("side") == "SIDE_BUY")
        if sell > 0 and abs(sell - buy) < 1e-9:
            continue  # РЕПО: продажа и обратный выкуп равного объёма
        kept.extend(group)
    return kept


def fetch_trades(client: FinamClient, days: int = DEFAULT_DAYS) -> list[dict]:
    """Сделки счёта за период в хронологическом порядке (API отдаёт новые первыми)."""
    now = datetime.now(MSK)
    start = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    raw = drop_repo(_fetch_range(client, start, now))

    unique: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        trade_id = item.get("trade_id")
        if trade_id:
            if trade_id in seen:
                continue
            seen.add(trade_id)
        unique.append(item)

    trades = []
    for t in unique:
        ts = _parse_ts(t.get("timestamp", ""))
        qty = num(t.get("size"))
        price = num(t.get("price"))
        if not ts or not qty or not price:
            continue
        trades.append({
            "ts": ts,
            "symbol": norm_symbol(t.get("symbol") or ""),
            "side": (t.get("side") or "").replace("SIDE_", ""),
            "qty": float(qty),
            "price": float(price),
            "order_id": t.get("order_id"),
            "comment": t.get("comment") or "",
        })
    trades.sort(key=lambda t: t["ts"])
    return trades


def _rub(change: dict) -> float:
    return float(change.get("units") or 0) + float(change.get("nanos") or 0) / 1e9


def fetch_commission(client: FinamClient, day: date) -> float | None:
    """Фактическая брокерская комиссия за день из /transactions.

    None — если эндпоинт недоступен: тогда отчёт откатывается к оценке.
    """
    start = datetime.combine(day, time.min, tzinfo=MSK)
    end = start + timedelta(days=1)
    query = urllib.parse.urlencode({
        "interval.startTime": start.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval.endTime": end.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": "1000",
    })
    try:
        rows = client.request(
            "GET", f"/accounts/{client.account_id}/transactions?{query}"
        ).get("transactions") or []
    except Exception:  # noqa: BLE001 - отчёт не должен падать из-за комиссий
        return None
    # Брокер проводит комиссию не в момент сделки, а позже (обычно на
    # следующий день). Пустой ответ вскоре после сессии — это «ещё не
    # известно», а не «комиссии не было»: иначе в отчёте 0.00 ₽.
    if not rows:
        return None
    return round(sum(-_rub(r["change"]) for r in rows if r.get("category") == "COMMISSION"), 2)



def match_fifo(trades: list[dict]) -> tuple[dict[str, list[Lot]], list[dict]]:
    """Двусторонний FIFO: остатки лотов по символам и закрытые части.

    BUY закрывает шорты (SELL-лоты), остаток открывает лонг; SELL закрывает
    лонги, остаток открывает шорт. Плечи РЕПО должны быть отброшены заранее
    (drop_repo), иначе их BUY станет фантомным лонгом.
    """
    lots: dict[str, list[Lot]] = {}
    closed: list[dict] = []

    def close(sym: str, lot: Lot, qty: float, t: dict) -> None:
        if lot.side == "BUY":  # лонг: вход — покупка, выход — продажа
            direction, entry, exit_ = "LONG", lot.price, t["price"]
            buy, sell = lot.price, t["price"]
            buy_ts, sell_ts = lot.ts, t["ts"]
            buy_oid, sell_oid = lot.order_id, t.get("order_id")
            pnl = (t["price"] - lot.price) * qty
        else:  # шорт: вход — продажа, выход — покупка
            direction, entry, exit_ = "SHORT", lot.price, t["price"]
            buy, sell = t["price"], lot.price
            buy_ts, sell_ts = t["ts"], lot.ts
            buy_oid, sell_oid = t.get("order_id"), lot.order_id
            pnl = (lot.price - t["price"]) * qty
        days = (t["ts"].date() - lot.ts.date()).days if lot.ts else None
        closed.append({
            "symbol": sym,
            "qty": qty,
            "direction": direction,
            "entry": entry,
            "exit": exit_,
            "entry_ts": lot.ts,
            "exit_ts": t["ts"],
            "buy": buy,
            "sell": sell,
            "buy_ts": buy_ts,
            "sell_ts": sell_ts,
            "buy_order_id": buy_oid,
            "sell_order_id": sell_oid,
            "pnl": pnl,
            "days": days,
        })

    for t in trades:
        sym = t["symbol"]
        side = t["side"]
        if side not in ("BUY", "SELL"):
            continue
        opposite = "SELL" if side == "BUY" else "BUY"
        queue = lots.setdefault(sym, [])
        left = t["qty"]
        while left > 1e-9:
            idx = next(
                (i for i, lot in enumerate(queue) if lot.side == opposite and lot.qty > 1e-9),
                None,
            )
            if idx is None:
                break
            lot = queue[idx]
            take = min(left, lot.qty)
            close(sym, lot, take, t)
            left -= take
            lot.qty -= take
            if lot.qty <= 1e-9:
                queue.pop(idx)
        if left > 1e-9:
            queue.append(Lot(left, t["price"], t["ts"], t.get("order_id"), side))
    return lots, closed


def _aggregate_closed(closed: list[dict], day: datetime) -> dict[str, dict]:
    """Свод закрытых за день по тикерам: количество, средние цены, PnL, дни."""
    out: dict[str, dict] = {}
    for c in closed:
        if c["exit_ts"] is None or c["exit_ts"].date() != day.date():
            continue
        d = out.setdefault(c["symbol"], {
            "symbol": c["symbol"], "qty": 0.0, "entry_sum": 0.0, "exit_sum": 0.0,
            "pnl": 0.0, "has_pnl": False, "days_sum": 0.0, "days_qty": 0.0,
            "unknown_days": False,
        })
        d["qty"] += c["qty"]
        if c["entry"] is not None:
            d["entry_sum"] += c["entry"] * c["qty"]
        d["exit_sum"] += c["exit"] * c["qty"]
        if c["pnl"] is not None:
            d["pnl"] += c["pnl"]
            d["has_pnl"] = True
        if c["days"] is None:
            d["unknown_days"] = True
        else:
            d["days_sum"] += c["days"] * c["qty"]
            d["days_qty"] += c["qty"]
    for d in out.values():
        d["avg_entry"] = d["entry_sum"] / d["qty"] if d["qty"] and d["entry_sum"] else None
        d["avg_exit"] = d["exit_sum"] / d["qty"] if d["qty"] else None
        d["avg_days"] = d["days_sum"] / d["days_qty"] if d["days_qty"] else None
    return out


# Режимы отчёта: заголовок и иконка для Markdown/Telegram.
REPORT_MODES = {
    "morning": ("Утренний отчёт", "☀️"),
    "interim": ("Промежуточный отчёт", "🌤"),
    "full": ("Полный отчёт за день", "🌙"),
}


def resolve_mode(mode: str, now: datetime) -> str:
    """Явный режим из --mode или авто по времени запуска."""
    if mode in REPORT_MODES:
        return mode
    if now.hour < 7:
        return "morning"
    if now.hour >= 22:
        return "full"
    return "interim"


def closed_day_for(now: datetime, mode: str | None = None) -> "date":
    """Утренний прогон (до 07:00) показывает закрытые сделки предыдущего дня."""
    mode = resolve_mode(mode or "auto", now)
    return (now - timedelta(days=1)).date() if mode == "morning" else now.date()


def build_report(client: FinamClient, days: int = DEFAULT_DAYS,
                 mode: str = "auto") -> dict:
    acc = client.account()
    equity = num(acc.get("equity"), 0.0) or 0.0
    cash = client.cash_rub()
    positions = []
    for p in acc.get("positions") or []:
        qty = num(p.get("quantity"), 0.0) or 0.0
        if not qty:
            continue
        positions.append({
            "symbol": norm_symbol(p.get("symbol") or ""),
            "qty": qty,
            "avg": num(p.get("average_price")),
            "last": num(p.get("current_price")),
            "pnl": num(p.get("unrealized_pnl"), 0.0) or 0.0,
            "days": None,
        })

    trades = fetch_trades(client, days=days)
    open_lots, closed = match_fifo(trades)
    now = datetime.now(MSK)
    for p in positions:
        lots = [lot for lot in open_lots.get(p["symbol"], []) if lot.qty > 1e-9 and lot.ts]
        if lots:
            first = min(lot.ts for lot in lots)
            p["days"] = (now.date() - first.date()).days

    mode = resolve_mode(mode, now)
    title, title_icon = REPORT_MODES[mode]
    closed_day = closed_day_for(now, mode)
    closed_today = _aggregate_closed(
        closed, datetime.combine(closed_day, datetime.min.time(), tzinfo=MSK)
    )
    realized = sum(d["pnl"] for d in closed_today.values() if d["has_pnl"])
    turnover = sum(d["entry_sum"] + d["exit_sum"] for d in closed_today.values())
    stock_turnover = sum(
        d["entry_sum"] + d["exit_sum"] for s, d in closed_today.items()
        if not s.endswith(FUTURES_SUFFIX)
    )
    commission_pct = float(load_config().get("commission_pct") or 0.075)
    actual_commission = fetch_commission(client, closed_day)
    if actual_commission is not None:
        commission = actual_commission
        commission_source = "факт"
    else:
        # фьючерсы считаются не по проценту от оборота, поэтому в оценку не входят
        commission = stock_turnover * commission_pct / 100.0
        commission_source = "оценка"
    unrealized = sum(p["pnl"] for p in positions)

    if closed_day == now.date():
        closed_label = "Закрытые за день"
    else:
        closed_label = f"Закрытые за {closed_day.strftime('%d.%m')}"
    return {
        "generated_at": now.strftime("%Y-%m-%d %H:%M MSK"),
        "mode": mode,
        "title": title,
        "title_icon": title_icon,
        "closed_label": closed_label,
        "cash": cash,
        "equity": equity,
        "positions": positions,
        "closed": sorted(closed_today.values(), key=lambda d: d["symbol"]),
        "realized": realized,
        "commission": commission,
        "commission_source": commission_source,
        "turnover": turnover,
        "unrealized": unrealized,
    }


def _money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ")


def _days(value: float | None) -> str:
    return "—" if value is None else str(int(round(value)))


def render_markdown(r: dict) -> str:
    lines = [
        f"## {r['title_icon']} {r['title']} {r['generated_at']}",
        "",
        f"Портфель Finam 950034: equity {_money(r['equity'])} ₽, кэш {_money(r['cash'])} ₽",
        "",
        f"### Открытые позиции ({len(r['positions'])})",
        "",
        "| Тикер | Кол-во | Вход | Цена | PnL ₽ | Дней в позиции |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for p in r["positions"]:
        lines.append(
            f"| {p['symbol']} | {p['qty']:.0f} | {p['avg'] or 0} | {p['last'] or 0} "
            f"| {p['pnl']:+.2f} | {_days(p['days'])} |"
        )
    if not r["positions"]:
        lines.append("| — | — | — | — | — | — |")

    lines += [
        "",
        f"### {r['closed_label']} ({len(r['closed'])})",
        "",
        "| Тикер | Кол-во | Вход | Выход | Результат ₽ | Дней в позиции |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for c in r["closed"]:
        buy = f"{c['avg_entry']:.2f}" if c["avg_entry"] is not None else "—"
        pnl = f"{c['pnl']:+.2f}" if c["has_pnl"] else "—"
        lines.append(
            f"| {c['symbol']} | {c['qty']:.0f} | {buy} | {c['avg_exit'] or 0:.2f} "
            f"| {pnl} | {_days(c['avg_days'])} |"
        )
    if not r["closed"]:
        lines.append("| — | — | — | — | — | — |")

    comm_label = "комиссия брокера" if r.get("commission_source") == "факт" else "комиссия ≈"
    lines += [
        "",
        f"Реализовано за день: {r['realized']:+.2f} ₽; {comm_label} {r['commission']:.2f} ₽; "
        f"нереализовано: {r['unrealized']:+.2f} ₽",
        f"Данные: Finam REST (сделки счёта, FIFO), {r['generated_at']}.",
    ]
    if any(not c["has_pnl"] for c in r["closed"]):
        lines.append("⚠️ Часть продаж без найденной покупки в истории — PnL по ним не учтён.")
    return "\n".join(lines) + "\n"


def render_telegram(r: dict) -> str:
    parts = [
        f"{r['title_icon']} <b>{r['title']} {r['generated_at'].split(' ')[0]}</b>",
        "",
        f"Портфель Finam 950034: equity <b>{_money(r['equity'])} ₽</b>, кэш <b>{_money(r['cash'])} ₽</b>",
        "",
        f"<b>Открытые позиции ({len(r['positions'])})</b>",
    ]
    for p in r["positions"]:
        parts.append(
            f"• {p['symbol'].split('@')[0]} — {p['qty']:.0f} шт · вход {p['avg'] or 0} → "
            f"{p['last'] or 0} ₽ · {p['pnl']:+.2f} ₽ · <b>{_days(p['days'])} дн.</b>"
        )
    if not r["positions"]:
        parts.append("• позиций нет")

    parts += ["", f"<b>{r['closed_label']} ({len(r['closed'])})</b>"]
    for c in r["closed"]:
        buy = f"{c['avg_entry']:.2f}" if c["avg_entry"] is not None else "?"
        pnl = f"{c['pnl']:+.2f} ₽" if c["has_pnl"] else "—"
        parts.append(
            f"• {c['symbol'].split('@')[0]} — {c['qty']:.0f} шт · {buy} → {c['avg_exit']:.2f} ₽ · "
            f"{pnl} · <b>{_days(c['avg_days'])} дн.</b>"
        )
    if not r["closed"]:
        parts.append("• закрытых сделок нет")

    comm_label = "комиссия брокера" if r.get("commission_source") == "факт" else "комиссия ≈"
    parts += [
        "",
        f"Реализовано: <b>{r['realized']:+.2f} ₽</b> · {comm_label} {r['commission']:.2f} ₽ · "
        f"нереализовано: {r['unrealized']:+.2f} ₽",
        "<i>Дни в позиции — по фактическим сделкам Finam (FIFO).</i>",
    ]
    if any(not c["has_pnl"] for c in r["closed"]):
        parts.append("⚠️ Часть продаж без найденной покупки в истории — PnL по ним не учтён.")
    return "\n".join(parts)


def telegram_send(text: str) -> bool:
    try:
        conf = json.loads(TELEGRAM_CONF.read_text(encoding="utf-8"))
        token, chat = conf.get("bot_token", ""), conf.get("chat_id", "")
    except (OSError, ValueError):
        return False
    if not token or not chat:
        return False
    body = urllib.parse.urlencode({
        "chat_id": chat, "text": text[:4000], "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001 - уведомление не должно ломать отчёт
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Вечерний отчёт: открытые и закрытые позиции")
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="глубина истории сделок")
    parser.add_argument("--timeout", type=float, default=25.0)
    parser.add_argument("--mode", choices=("auto", *REPORT_MODES), default="auto",
                        help="какой отчёт: morning/interim/full (по умолчанию по времени)")
    parser.add_argument("--attempts", type=int, default=3,
                        help="сколько раз повторить отчёт при сбое Finam API")
    parser.add_argument("--retry-delay", type=float, default=60.0,
                        help="пауза между попытками, секунд")
    args = parser.parse_args(argv)

    report = run_with_retries(
        lambda: build_report(FinamClient(timeout=args.timeout), days=args.days,
                             mode=args.mode),
        attempts=args.attempts,
        delay=args.retry_delay,
        label="evening_report",
    )
    md = render_markdown(report)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "evening_latest.md").write_text(md, encoding="utf-8")
    # отдельный файл на каждый режим: по нему метрика видит, что именно
    # пропущено — утренний, промежуточный или полный отчёт
    (OUT / f"evening_{report['mode']}.md").write_text(md, encoding="utf-8")
    print(md)
    if not args.no_telegram:
        ok = telegram_send(render_telegram(report))
        print(f"telegram: {'отправлено' if ok else 'не отправлено'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
