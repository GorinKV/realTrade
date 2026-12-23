#!/usr/bin/env python3
"""Журнал сделок Finam: фактические исполнения, FIFO-пары, комиссии, статистика.

В отличие от trades_journal.jsonl (лог решений автопробы), здесь — только
состоявшиеся сделки брокера. Пары «покупка → продажа» строятся по FIFO,
поэтому журнал пригоден для анализа стратегии: результат, срок в позиции,
сетап, комиссия и net.

Запуск:
    python trade_journal.py [--days 120] [--telegram]

Результат:
    /opt/app/scripts/analysis/trade_journal.csv  — закрытые сделки
    /opt/app/scripts/analysis/trade_journal.md   — сводка
"""
from __future__ import annotations

import argparse
import csv
import json
import urllib.parse
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import evening_report as er
from finam_client import FinamClient, num
from job_retry import run_with_retries

MSK = ZoneInfo("Europe/Moscow")
UTC = ZoneInfo("UTC")
OUT = er.OUT
STRATEGY_LOG = Path(__file__).with_name("trades_journal.jsonl")
FUTURES_SUFFIX = "@RTSX"


def _rub(change: dict) -> float:
    return float(change.get("units") or 0) + float(change.get("nanos") or 0) / 1e9


def fetch_commissions(client: FinamClient, start: datetime, end: datetime) -> dict[str, float]:
    """Фактическая комиссия по дням MSK из /transactions (включая фьючерсы)."""

    def request(a: datetime, b: datetime) -> list[dict]:
        query = urllib.parse.urlencode({
            "interval.startTime": a.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "interval.endTime": b.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "limit": "1000",
        })
        return client.request(
            "GET", f"/accounts/{client.account_id}/transactions?{query}"
        ).get("transactions") or []

    def walk(a: datetime, b: datetime) -> list[dict]:
        rows = request(a, b)
        if len(rows) >= 1000 and (b - a) > timedelta(hours=1):
            mid = a + (b - a) / 2
            return walk(a, mid) + walk(mid, b)
        return rows

    out: dict[str, float] = defaultdict(float)
    for row in walk(start, end):
        if row.get("category") != "COMMISSION":
            continue
        day = datetime.fromisoformat(
            row["timestamp"].replace("Z", "+00:00")
        ).astimezone(MSK).date().isoformat()
        out[day] += -_rub(row["change"])
    return dict(out)


def load_strategies() -> dict[str, dict]:
    """order_id → сетап/скор из лога автопробы."""
    out: dict[str, dict] = {}
    if not STRATEGY_LOG.exists():
        return out
    for line in STRATEGY_LOG.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        order_id = row.get("order_id")
        if not order_id:
            continue
        plan = row.get("plan") or {}
        out[str(order_id)] = {
            "setup": plan.get("setup") or row.get("action") or "",
            "score": row.get("score"),
            "entry": plan.get("entry"),
            "stop": plan.get("stop"),
            "target": plan.get("target"),
        }
    return out


def aggregate_fills(trades: list[dict]) -> list[dict]:
    """Склеивает частичные исполнения одной заявки в одну сделку.

    Крупная заявка может дать сотни филов (AKGP: 975). Для журнала это одна
    сделка, иначе статистика превращается в шум частичных исполнений.
    """
    grouped: dict[str, dict] = {}
    for t in trades:
        key = str(t.get("order_id") or f"{t['ts']}|{t['symbol']}|{t['side']}|{t['price']}")
        cur = grouped.get(key)
        if cur is None:
            grouped[key] = dict(t)
            continue
        total = cur["qty"] + t["qty"]
        if total:
            cur["price"] = (cur["price"] * cur["qty"] + t["price"] * t["qty"]) / total
        cur["qty"] = total
        cur["ts"] = min(cur["ts"], t["ts"])
    return sorted(grouped.values(), key=lambda x: x["ts"])


def order_turnover(trades: list[dict]) -> dict[str, dict]:
    """Оборот каждой заявки (order_id) за день MSK — база для атрибуции комиссии."""
    out: dict[str, dict] = {}
    for t in trades or []:
        oid = str(t.get("order_id") or "").strip()
        if not oid:
            continue
        ts = t.get("ts")
        if not isinstance(ts, datetime):
            continue
        rec = out.setdefault(oid, {
            "day": ts.astimezone(MSK).date().isoformat(),
            "qty": 0.0,
            "value": 0.0,
        })
        qty = float(t.get("qty") or 0.0)
        rec["qty"] += qty
        rec["value"] += qty * float(t.get("price") or 0.0)
    return out


def build_deals(closed: list[dict], commissions: dict[str, float],
                strategies: dict[str, dict], trades: list[dict] | None = None) -> list[dict]:
    """Закрытые FIFO-сделки с фактической комиссией.

    Комиссия дня (включая фьючерсы) раскладывается по фактическим заявкам
    order_id пропорционально их обороту, а затем доля заявки переносится в
    сделку по количеству (при частичном закрытии — пропорционально qty).
    Так фьючерсные комиссии и мелкие/крупные заявки учитываются честнее,
    чем размазывание дневной комиссии только по акционному обороту.
    """
    deals = [c for c in closed if c["buy"] is not None]
    orders = order_turnover(trades or [])
    if orders:
        day_values: dict[str, float] = defaultdict(float)
        for rec in orders.values():
            day_values[rec["day"]] += rec["value"]
        order_comm: dict[str, float] = {}
        for oid, rec in orders.items():
            total = day_values.get(rec["day"]) or 0.0
            order_comm[oid] = commissions.get(rec["day"], 0.0) * rec["value"] / total if total > 0 else 0.0
        for d in deals:
            comm = 0.0
            matched = False
            for oid in (d.get("buy_order_id"), d.get("sell_order_id")):
                rec = orders.get(str(oid)) if oid else None
                if rec and rec["qty"] > 0:
                    comm += order_comm[str(oid)] * d["qty"] / rec["qty"]
                    matched = True
            if not matched:
                # Ручная/без order_id: fallback — по обороту сделок той же даты.
                day = d["sell_ts"].astimezone(MSK).date().isoformat()
                day_deals = [
                    x for x in deals
                    if x["sell_ts"].astimezone(MSK).date().isoformat() == day
                ]
                tot = sum((x["buy"] + x["sell"]) * x["qty"] for x in day_deals)
                comm = (commissions.get(day, 0.0)
                        * ((d["buy"] + d["sell"]) * d["qty"] / tot) if tot else 0.0)
            d["commission"] = comm
    else:
        turnover_by_day: dict[str, float] = defaultdict(float)
        for d in deals:
            day = d["sell_ts"].astimezone(MSK).date().isoformat()
            turnover_by_day[day] += (d["buy"] + d["sell"]) * d["qty"]
        for d in deals:
            day = d["sell_ts"].astimezone(MSK).date().isoformat()
            turnover = (d["buy"] + d["sell"]) * d["qty"]
            total = turnover_by_day.get(day) or 0.0
            d["commission"] = commissions.get(day, 0.0) * turnover / total if total else 0.0
    for d in deals:
        strat = strategies.get(str(d.get("buy_order_id"))) or strategies.get(
            str(d.get("sell_order_id"))
        ) or {}
        d["setup"] = strat.get("setup", "")
        d["score"] = strat.get("score")
        d["net"] = d["pnl"] - d["commission"]
    return deals


def write_csv(deals: list[dict], path: Path) -> None:
    fields = [
        "sell_date", "sell_time", "symbol", "qty", "buy_date", "buy_price",
        "sell_price", "pnl_rub", "commission_rub", "net_rub", "days",
        "setup", "score", "buy_order_id", "sell_order_id",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, delimiter=";", extrasaction="ignore")
        writer.writeheader()
        for d in sorted(deals, key=lambda x: x["sell_ts"]):
            writer.writerow({
                "sell_date": d["sell_ts"].strftime("%Y-%m-%d"),
                "sell_time": d["sell_ts"].strftime("%H:%M"),
                "symbol": d["symbol"].split("@")[0],
                "qty": f"{d['qty']:.0f}",
                "buy_date": d["buy_ts"].strftime("%Y-%m-%d") if d["buy_ts"] else "",
                "buy_price": f"{d['buy']:.4f}",
                "sell_price": f"{d['sell']:.4f}",
                "pnl_rub": f"{d['pnl']:+.2f}",
                "commission_rub": f"{d['commission']:.2f}",
                "net_rub": f"{d['net']:+.2f}",
                "days": d["days"] if d["days"] is not None else "",
                "setup": d["setup"],
                "score": f"{d['score']:.1f}" if d["score"] is not None else "",
                "buy_order_id": d.get("buy_order_id") or "",
                "sell_order_id": d.get("sell_order_id") or "",
            })


def _stats(rows: list[dict]) -> dict:
    wins = [r for r in rows if r["net"] > 0]
    gross = sum(r["pnl"] for r in rows)
    comm = sum(r["commission"] for r in rows)
    days = [r["days"] for r in rows if r["days"] is not None]
    return {
        "n": len(rows),
        "wins": len(wins),
        "gross": gross,
        "commission": comm,
        "net": gross - comm,
        "winrate": 100.0 * len(wins) / len(rows) if rows else 0.0,
        "avg_net": (gross - comm) / len(rows) if rows else 0.0,
        "avg_days": sum(days) / len(days) if days else 0.0,
    }


def write_markdown(deals: list[dict], positions: list[dict], period: str, path: Path) -> str:
    rows = deals
    total = _stats(rows)
    lines = [
        f"## 📒 Журнал сделок Finam — {period}",
        "",
        f"Закрыто сделок: **{total['n']}** · прибыльных {total['wins']} "
        f"({total['winrate']:.0f}%) · убыточных {total['n'] - total['wins']}",
        f"PnL до комиссии: **{total['gross']:+.2f} ₽** · комиссия "
        f"{total['commission']:.2f} ₽ · net **{total['net']:+.2f} ₽**",
        f"Средняя сделка: {total['avg_net']:+.2f} ₽ net · средний срок "
        f"{total['avg_days']:.1f} дн.",
        "",
        "### По тикерам",
        "",
        "| Тикер | Сделок | Win % | PnL ₽ | Комиссия ₽ | Net ₽ | Ср. дней |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    by_symbol: dict[str, list[dict]] = defaultdict(list)
    for d in rows:
        by_symbol[d["symbol"].split("@")[0]].append(d)
    for sym, group in sorted(by_symbol.items(), key=lambda kv: -sum(x["net"] for x in kv[1])):
        st = _stats(group)
        lines.append(
            f"| {sym} | {st['n']} | {st['winrate']:.0f} | {st['gross']:+.2f} "
            f"| {st['commission']:.2f} | {st['net']:+.2f} | {st['avg_days']:.1f} |"
        )

    by_setup: dict[str, list[dict]] = defaultdict(list)
    for d in rows:
        by_setup[d["setup"] or "—"].append(d)
    lines += [
        "",
        "### По сетапам",
        "",
        "| Сетап | Сделок | Win % | PnL ₽ | Net ₽ | Ср. дней |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for setup, group in sorted(by_setup.items(), key=lambda kv: -sum(x["net"] for x in kv[1])):
        st = _stats(group)
        lines.append(
            f"| {setup} | {st['n']} | {st['winrate']:.0f} | {st['gross']:+.2f} "
            f"| {st['net']:+.2f} | {st['avg_days']:.1f} |"
        )

    best = sorted(rows, key=lambda x: -x["net"])[:5]
    worst = sorted(rows, key=lambda x: x["net"])[:5]
    fmt = lambda d: (f"- {d['sell_ts'].strftime('%d.%m')} {d['symbol'].split('@')[0]} "
                     f"{d['qty']:.0f} шт · {d['net']:+.2f} ₽ · {d['days']} дн.")
    lines += ["", "### Лучшие сделки", *[fmt(d) for d in best], "", "### Худшие сделки",
              *[fmt(d) for d in worst]]

    lines += ["", f"### Открытые позиции ({len(positions)})", ""]
    if not positions:
        lines.append("• открытых позиций нет")
    for p in positions:
        lines.append(
            f"• {p['symbol'].split('@')[0]} — {p['qty']:.0f} шт · вход {p['avg']:.2f} ₽ · "
            f"цена {p['last']:.2f} ₽ · {p['pnl']:+.2f} ₽"
        )
    text = "\n".join(lines) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


def collect(days: int) -> tuple[list[dict], list[dict], datetime, datetime]:
    """Собрать сделки и открытые позиции с брокера; ни файлы, ни печать не трогает.

    При сбое Finam API бросает FinamError — main повторит вызов целиком,
    поэтому старые CSV/MD остаются нетронутыми до успешного прогона.
    """
    client = FinamClient(timeout=30)
    now = datetime.now(MSK)
    start = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    raw_trades = er.fetch_trades(client, days=days)
    trades = aggregate_fills(raw_trades)
    _, closed = er.match_fifo(trades)
    commissions = fetch_commissions(client, start, now)
    deals = build_deals(closed, commissions, load_strategies(), trades=trades)

    acc = client.account()
    positions = []
    for p in acc.get("positions") or []:
        qty = num(p.get("quantity"), 0.0) or 0.0
        if not qty:
            continue
        positions.append({
            "symbol": er.norm_symbol(p.get("symbol") or ""),
            "qty": qty,
            "avg": num(p.get("average_price")) or 0.0,
            "last": num(p.get("current_price")) or 0.0,
            "pnl": num(p.get("unrealized_pnl"), 0.0) or 0.0,
        })
    return deals, positions, now, start


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Журнал состоявшихся сделок Finam")
    parser.add_argument("--days", type=int, default=120)
    parser.add_argument("--telegram", action="store_true", help="прислать сводку в Telegram")
    parser.add_argument("--attempts", type=int, default=3,
                        help="сколько раз повторить прогон при сбое Finam API")
    parser.add_argument("--retry-delay", type=float, default=60.0,
                        help="пауза между попытками, секунд")
    args = parser.parse_args(argv)

    deals, positions, now, start = run_with_retries(
        lambda: collect(args.days),
        attempts=args.attempts,
        delay=args.retry_delay,
        label="trade_journal",
    )

    OUT.mkdir(parents=True, exist_ok=True)
    write_csv(deals, OUT / "trade_journal.csv")
    period = f"{start:%d.%m.%Y} — {now:%d.%m.%Y}"
    md = write_markdown(deals, positions, period, OUT / "trade_journal.md")
    print(md)

    if args.telegram:
        total = _stats(deals)
        text = (
            f"📒 <b>Журнал сделок {period}</b>\n"
            f"Сделок: {total['n']} · win {total['winrate']:.0f}% · "
            f"net <b>{total['net']:+.2f} ₽</b> (комиссия {total['commission']:.2f} ₽)\n"
            f"Средняя: {total['avg_net']:+.2f} ₽ · срок {total['avg_days']:.1f} дн.\n"
            f"CSV: {OUT / 'trade_journal.csv'}"
        )
        print("telegram:", "отправлено" if er.telegram_send(text) else "не отправлено")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
