#!/usr/bin/env python3
"""Периодические отчёты по фактическим сделкам Finam (FIFO).

Строит отчёты за неделю, месяц и год по закрытым сделкам брокера с той же
методикой, что и trade_journal.py (FIFO-пары, фактические комиссии из
/transactions, net = PnL - комиссия).

Запуск:
    python period_report.py                    # неделя + месяц + год, на сегодня
    python period_report.py --periods week,month,year --telegram
    python period_report.py --as-of 2026-12-31 --periods week,month,year

Результаты:
    /opt/app/scripts/analysis/report_week.md
    /opt/app/scripts/analysis/report_month.md
    /opt/app/scripts/analysis/report_year_2026.md
"""
from __future__ import annotations

import argparse
import time as _time
from collections import defaultdict
from datetime import date, datetime, timedelta, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import evening_report as er
import trade_journal as tj
from finam_client import FinamClient, num

MSK = ZoneInfo("Europe/Moscow")
OUT = er.OUT
FUTURES_SUFFIX = "@RTSX"


def _money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ")


def _pct(part: int, total: int) -> str:
    return f"{100.0 * part / total:.0f}%" if total else "—"


def _stats(rows: list[dict]) -> dict:
    net = [float(r.get("net") or 0.0) for r in rows]
    gross = [float(r.get("pnl") or 0.0) for r in rows]
    comm = [float(r.get("commission") or 0.0) for r in rows]
    wins = sum(1 for x in net if x > 0)
    losses = sum(1 for x in net if x < 0)
    flat = sum(1 for x in net if x == 0)
    days = [r["days"] for r in rows if r.get("days") is not None]
    turnover = sum((float(r["buy"]) + float(r["sell"])) * float(r["qty"]) for r in rows)
    return {
        "n": len(rows),
        "wins": wins,
        "losses": losses,
        "flat": flat,
        "winrate": 100.0 * wins / len(rows) if rows else 0.0,
        "gross": sum(gross),
        "commission": sum(comm),
        "net": sum(net),
        "avg_net": sum(net) / len(rows) if rows else 0.0,
        "avg_days": sum(days) / len(days) if days else 0.0,
        "turnover": turnover,
        "best": max(net) if net else 0.0,
        "worst": min(net) if net else 0.0,
    }


def _period_bounds(period: str, as_of: date) -> tuple[datetime, datetime, str]:
    end = datetime.combine(as_of, dtime(23, 59, 59), tzinfo=MSK)
    if period == "week":
        start_day = as_of - timedelta(days=6)
        start = datetime.combine(start_day, dtime.min, tzinfo=MSK)
        label = f"{start_day:%d.%m}–{as_of:%d.%m.%Y} (7 дней)"
    elif period == "month":
        start_day = as_of.replace(day=1)
        start = datetime.combine(start_day, dtime.min, tzinfo=MSK)
        label = f"{start_day:%d.%m}–{as_of:%d.%m.%Y}"
    elif period == "year":
        start_day = date(as_of.year, 1, 1)
        start = datetime.combine(start_day, dtime.min, tzinfo=MSK)
        label = f"{start_day:%d.%m.%Y}–{as_of:%d.%m.%Y}"
    else:
        raise ValueError(f"unknown period: {period}")
    return start, end, label


def _filter_deals(deals: list[dict], start: datetime, end: datetime) -> list[dict]:
    out = []
    for d in deals:
        ts = d.get("sell_ts")
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts)
        if ts is None:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=MSK)
        if start <= ts.astimezone(MSK) <= end:
            out.append(d)
    return out


def _by_key(rows: list[dict], key_fn) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        out[key_fn(r)].append(r)
    return out


def _setup_key(d: dict) -> str:
    return str(d.get("setup") or "—")


def _sym(d: dict) -> str:
    return str(d.get("symbol") or "?").split("@")[0]


def _side(d: dict) -> str:
    kind = str(d.get("direction") or "")
    if kind:
        return "шорт" if "short" in kind.lower() or kind == "-1" else "лонг"
    if str(d.get("symbol") or "").endswith(FUTURES_SUFFIX):
        return "фьючерс"
    return "акция"


def _table_setup(rows: list[dict]) -> list[str]:
    groups = _by_key(rows, _setup_key)
    lines = [
        "### По сетапам",
        "",
        "| Сетап | Сделок | Win % | PnL ₽ | Комиссия ₽ | Net ₽ | Ср. дней |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for key, group in sorted(groups.items(), key=lambda kv: -_stats(kv[1])["net"]):
        s = _stats(group)
        lines.append(
            f"| {key} | {s['n']} | {s['winrate']:.0f} | {s['gross']:+.2f} "
            f"| {s['commission']:.2f} | {s['net']:+.2f} | {s['avg_days']:.1f} |"
        )
    if not groups:
        lines.append("| — | — | — | — | — | — | — |")
    return lines


def _table_tickers(rows: list[dict], limit: int = 12) -> list[str]:
    groups = _by_key(rows, _sym)
    ordered = sorted(groups.items(), key=lambda kv: -_stats(kv[1])["net"])
    show = ordered[:limit]
    if len(ordered) > limit:
        show += [("…", [])] if False else []
    lines = [
        "### По тикерам",
        "",
        "| Тикер | Сделок | Win % | PnL ₽ | Комиссия ₽ | Net ₽ | Ср. дней |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for sym, group in show:
        s = _stats(group)
        lines.append(
            f"| {sym} | {s['n']} | {s['winrate']:.0f} | {s['gross']:+.2f} "
            f"| {s['commission']:.2f} | {s['net']:+.2f} | {s['avg_days']:.1f} |"
        )
    worst = ordered[-5:] if len(ordered) > limit else []
    if worst and worst[0][0] != "…":
        lines += ["", "Худшие тикеры:", ""]
        for sym, group in worst:
            s = _stats(group)
            lines.append(
                f"| ❌ {sym} | {s['n']} | {s['winrate']:.0f} | {s['gross']:+.2f} "
                f"| {s['commission']:.2f} | {s['net']:+.2f} | {s['avg_days']:.1f} |"
            )
    return lines


def _table_months(rows: list[dict]) -> list[str]:
    groups = _by_key(rows, lambda r: r["sell_ts"].strftime("%Y-%m"))
    lines = [
        "### По месяцам",
        "",
        "| Месяц | Сделок | Win % | PnL ₽ | Комиссия ₽ | Net ₽ |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key, group in sorted(groups.items()):
        s = _stats(group)
        lines.append(
            f"| {key} | {s['n']} | {s['winrate']:.0f} | {s['gross']:+.2f} "
            f"| {s['commission']:.2f} | {s['net']:+.2f} |"
        )
    return lines


def _table_days(rows: list[dict]) -> list[str]:
    groups = _by_key(rows, lambda r: r["sell_ts"].astimezone(MSK).date().isoformat())
    lines = [
        "### По дням",
        "",
        "| День | Сделок | Win % | PnL ₽ | Комиссия ₽ | Net ₽ |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key, group in sorted(groups.items()):
        s = _stats(group)
        lines.append(
            f"| {key} | {s['n']} | {s['winrate']:.0f} | {s['gross']:+.2f} "
            f"| {s['commission']:.2f} | {s['net']:+.2f} |"
        )
    return lines


def _best_worst(rows: list[dict], n: int = 5) -> list[str]:
    lines = ["### Лучшие и худшие сделки", ""]
    best = sorted(rows, key=lambda r: -float(r.get("net") or 0.0))[:n]
    worst = sorted(rows, key=lambda r: float(r.get("net") or 0.0))[:n]
    lines.append("Лучшие:")
    for d in best:
        ts = d["sell_ts"].astimezone(MSK)
        lines.append(
            f"- {ts:%d.%m %H:%M} {_sym(d)} {float(d.get('qty') or 0):.0f} шт · "
            f"net {float(d['net']):+.2f} ₽ · {_setup_key(d)} · {d.get('days')} дн."
        )
    lines.append("")
    lines.append("Худшие:")
    for d in worst:
        ts = d["sell_ts"].astimezone(MSK)
        lines.append(
            f"- {ts:%d.%m %H:%M} {_sym(d)} {float(d.get('qty') or 0):.0f} шт · "
            f"net {float(d['net']):+.2f} ₽ · {_setup_key(d)} · {d.get('days')} дн."
        )
    return lines


def _split_kinds(rows: list[dict]) -> list[str]:
    groups = _by_key(
        rows,
        lambda d: "фьючерсы" if str(d.get("symbol") or "").endswith(FUTURES_SUFFIX) else "акции",
    )
    lines = [
        "### Акции и фьючерсы",
        "",
        "| Класс | Сделок | Win % | PnL ₽ | Комиссия ₽ | Net ₽ |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key in ("акции", "фьючерсы"):
        group = groups.get(key) or []
        s = _stats(group)
        lines.append(
            f"| {key} | {s['n']} | {s['winrate']:.0f} | {s['gross']:+.2f} "
            f"| {s['commission']:.2f} | {s['net']:+.2f} |"
        )
    return lines


def build_period_markdown(
    period: str,
    rows: list[dict],
    as_of: date,
    *,
    equity: float,
    cash: float,
    positions: list[dict],
    shown_at: datetime,
) -> str:
    start, end, label = _period_bounds(period, as_of)
    s = _stats(rows)
    title = {"week": "Неделя", "month": "Месяц", "year": f"Год {as_of.year}"}[period]
    lines = [
        f"# 📊 {title}: {label}",
        "",
        f"Сформировано: {shown_at:%d.%m.%Y %H:%M} МСК",
        f"Счёт Finam 950034: equity **{_money(equity)} ₽**, кэш **{_money(cash)} ₽**, "
        f"открытых позиций: {len(positions)}",
        "",
        "## Итоги",
        "",
        f"- Закрыто сделок: **{s['n']}**; прибыльных {s['wins']} ({_pct(s['wins'], s['n'])}), "
        f"убыточных {s['losses']} ({_pct(s['losses'], s['n'])}), нулевых {s['flat']}",
        f"- PnL до комиссии: **{s['gross']:+.2f} ₽**",
        f"- Комиссия брокера (факт): **{s['commission']:.2f} ₽**",
        f"- Net результат: **{s['net']:+.2f} ₽** (средняя сделка {s['avg_net']:+.2f} ₽)",
        f"- Оборот сделок: {s['turnover']:.2f} ₽; лучшая {s['best']:+.2f} ₽; "
        f"худшая {s['worst']:+.2f} ₽",
        f"- Средний срок удержания: {s['avg_days']:.1f} дн.",
        "",
    ]
    if period == "week":
        lines += _table_days(rows) + [""]
    if period == "year":
        lines += _table_months(rows) + [""]
    lines += _table_setup(rows) + [""]
    lines += _table_tickers(rows) + [""]
    lines += _split_kinds(rows) + [""]
    lines += _best_worst(rows)
    lines += [
        "",
        "### Примечание",
        "",
        "Сделки закрыты по FIFO; комиссия распределена по фактическим заявкам "
        "пропорционально обороту дня (как в trade_journal.py). PnL считается "
        "по фактическим исполнениям Finam, без нереализованных позиций.",
    ]
    return "\n".join(lines) + "\n"


def render_telegram(by_period: dict[str, dict], as_of: date, equity: float, cash: float) -> str:
    lines = [
        f"📊 <b>Отчёты Finam на {as_of:%d.%m.%Y}</b>",
        f"Equity <b>{_money(equity)} ₽</b>, кэш <b>{_money(cash)} ₽</b>",
        "",
    ]
    names = {"week": "Неделя (7 дней)", "month": "Месяц", "year": f"Год {as_of.year}"}
    for period in ("week", "month", "year"):
        data = by_period.get(period)
        if not data:
            continue
        s = data["stats"]
        lines.append(
            f"<b>{names[period]}</b> ({data['label']}): сделок {s['n']}, "
            f"win {s['winrate']:.0f}%, PnL {s['gross']:+.2f} ₽, "
            f"комиссия {s['commission']:.2f} ₽, <b>net {s['net']:+.2f} ₽</b>"
        )
    lines += ["", "Полные отчёты: /opt/app/scripts/analysis/report_week.md, "
              "report_month.md, report_year_2026.md"]
    return "\n".join(lines)


def _with_retries(fn, attempts: int = 3, delay: float = 30.0, label: str = ""):
    last = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - сеть Finam иногда рвёт ответ
            last = exc
            if attempt >= attempts:
                raise
            print(f"{label}: попытка {attempt}/{attempts} не удалась ({type(exc).__name__}: {exc}); "
                  f"повтор через {delay:.0f} с", flush=True)
            _time.sleep(delay)
    raise last  # pragma: no cover


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Отчёты за неделю/месяц/год по сделкам Finam")
    parser.add_argument("--periods", default="week,month,year",
                        help="через запятую: week,month,year")
    parser.add_argument("--as-of", default="",
                        help="дата окончания YYYY-MM-DD (по умолчанию сегодня)")
    parser.add_argument("--days", type=int, default=370, help="глубина истории сделок")
    parser.add_argument("--telegram", action="store_true", help="прислать сводку в Telegram")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)

    as_of = date.fromisoformat(args.as_of) if args.as_of else datetime.now(MSK).date()
    periods = [p.strip() for p in args.periods.split(",") if p.strip()]
    for p in periods:
        if p not in ("week", "month", "year"):
            parser.error(f"неизвестный период: {p}")

    client = FinamClient(timeout=args.timeout)
    deals, positions, now, _start = _with_retries(
        lambda: tj.collect(args.days), label="period_report")
    acc = _with_retries(client.account, label="account")
    equity = num(acc.get("equity"), 0.0) or 0.0
    cash = _with_retries(client.cash_rub, label="cash")

    OUT.mkdir(parents=True, exist_ok=True)
    by_period: dict[str, dict] = {}
    for period in periods:
        start, end, label = _period_bounds(period, as_of)
        rows = _filter_deals(deals, start, end)
        stats = _stats(rows)
        by_period[period] = {"rows": rows, "stats": stats, "label": label}
        md = build_period_markdown(
            period, rows, as_of,
            equity=equity, cash=cash, positions=positions, shown_at=now,
        )
        name = f"report_{period}" + (f"_{as_of.year}" if period == "year" else "") + ".md"
        (OUT / name).write_text(md, encoding="utf-8")
        print(f"{period}: {label} — сделок {stats['n']}, net {stats['net']:+.2f} ₽ -> {OUT / name}")
        if period == "year":
            # совместимое имя без года
            (OUT / "report_year.md").write_text(md, encoding="utf-8")
    if args.telegram:
        ok = er.telegram_send(render_telegram(by_period, as_of, equity, cash))
        print("telegram:", "ok" if ok else "failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
