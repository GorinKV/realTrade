#!/usr/bin/env python3
"""Метрики торгового контура для Пантеона (Prometheus textfile collector).

Пишет /srv/pantheon/metrics/trade.prom, откуда их забирает node_exporter
(veles-host) и складывает в Симаргла. Запуск по cron каждые 5 минут:
    */5 * * * * /opt/app/venv/bin/python3 /home/kvg/realTrade/trade_metrics.py

Ничего не меняет в торговле: только читает счёт Finam, заказы, состояние
systemd-юнитов и время последнего успешного запуска cron-задач.
"""
from __future__ import annotations

import csv
import os
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT_DIR = Path(os.environ.get("TRADE_METRICS_DIR", "/srv/pantheon/metrics"))
OUT_FILE = OUT_DIR / "trade.prom"
JOURNAL_CSV = Path(
    os.environ.get("TRADE_JOURNAL_CSV", "/opt/app/scripts/analysis/trade_journal.csv")
)
ANALYSIS_DIR = Path("/opt/app/scripts/analysis")

# job -> файл, который обновляется при успешном запуске
JOBS = {
    "evening_report": ANALYSIS_DIR / "evening_latest.md",
    "analysis": ANALYSIS_DIR / "analysis_latest.md",
    "trade_journal": JOURNAL_CSV,
    "trailing": BASE / "trailing.log",
    "autotrade_decisions": BASE / "trades_journal.jsonl",
}
SERVICES = ("atr-report", "universal-bot")
ATR_URL = "https://127.0.0.1:9443/docs"

LBL = 'mythos="veles",service="trading"'


def fnum(value) -> float:
    """Finam отдаёт числа как {"value": "1.23"} или как float."""
    if isinstance(value, dict):
        value = value.get("value")
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


class Metrics:
    def __init__(self) -> None:
        self._metrics: dict[str, dict] = {}

    def add(self, name: str, kind: str, help_text: str, samples: list[str]) -> None:
        if not samples:
            return
        item = self._metrics.setdefault(name, {"kind": kind, "help": help_text, "samples": []})
        item["samples"].extend(samples)

    def gauge(self, name: str, help_text: str, value: float, labels: str = "") -> None:
        lbl = f"{{{LBL}{',' + labels if labels else ''}}}"
        self.add(name, "gauge", help_text, [f"{name}{lbl} {value:.10g}"])

    def vector(self, name: str, help_text: str, rows: dict[str, float], label: str) -> None:
        samples = [
            f'{name}{{{LBL},{label}="{key}"}} {value:.10g}'
            for key, value in rows.items()
        ]
        self.add(name, "gauge", help_text, samples)

    def text(self) -> str:
        lines: list[str] = []
        for name, item in self._metrics.items():
            lines.append(f"# HELP {name} {item['help']}")
            lines.append(f"# TYPE {name} {item['kind']}")
            lines.extend(item["samples"])
        return "\n".join(lines) + "\n"


def collect_finam(m: Metrics) -> None:
    started = time.monotonic()
    try:
        sys.path.insert(0, str(BASE))
        from finam_client import FinamClient

        client = FinamClient(timeout=15)
        account = client.account()
        latency = time.monotonic() - started

        positions = [p for p in account.get("positions") or [] if fnum(p.get("quantity"))]
        cash = 0.0
        for row in account.get("cash") or []:
            if row.get("currency_code") == "RUB":
                cash += fnum(row.get("units")) + fnum(row.get("nanos")) / 1e9

        equity = fnum(account.get("equity"))
        unrealized = fnum(account.get("unrealized_pnl"))
        if not unrealized:
            unrealized = sum(fnum(p.get("unrealized_pnl")) for p in positions)
        notional = sum(
            abs(fnum(p.get("quantity")) * fnum(p.get("current_price"))) for p in positions
        )

        active = client.active_orders()

        m.gauge("trade_api_up", "Finam REST API доступен (1) или нет (0)", 1)
        m.gauge("trade_api_latency_seconds", "Время ответа Finam REST API, сек", latency)
        m.gauge("trade_equity_rub", "Стоимость портфеля Finam, ₽", equity)
        m.gauge("trade_cash_rub", "Свободные рубли на счёте", cash)
        m.gauge("trade_unrealized_pnl_rub", "Нереализованный PnL открытых позиций, ₽", unrealized)
        m.gauge("trade_position_notional_rub", "Суммарный номинал открытых позиций, ₽", notional)
        m.gauge("trade_positions_open", "Число открытых позиций", len(positions))
        m.gauge("trade_orders_active", "Число активных заявок", len(active))
        m.vector(
            "trade_position_value_rub",
            "Стоимость позиции по текущей цене, ₽",
            {p.get("symbol", "?"): fnum(p.get("quantity")) * fnum(p.get("current_price")) for p in positions},
            "symbol",
        )
        m.vector(
            "trade_position_pnl_rub",
            "Нереализованный PnL позиции, ₽",
            {p.get("symbol", "?"): fnum(p.get("unrealized_pnl")) for p in positions},
            "symbol",
        )
    except Exception as exc:  # noqa: BLE001 — экспортёр не должен падать
        m.gauge("trade_api_up", "Finam REST API доступен (1) или нет (0)", 0)
        print(f"finam: {exc}", file=sys.stderr)


def collect_jobs(m: Metrics) -> None:
    now = time.time()
    stamps: dict[str, float] = {}
    ages: dict[str, float] = {}
    for job, path in JOBS.items():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        stamps[job] = mtime
        ages[job] = now - mtime
    m.vector(
        "trade_job_last_success_timestamp_seconds",
        "Время последнего обновления результата задачи, unix time",
        stamps,
        "task",
    )
    m.vector("trade_job_age_seconds", "Сколько секунд назад задача обновляла результат", ages, "task")


def collect_journal(m: Metrics) -> None:
    if not JOURNAL_CSV.exists():
        return
    try:
        with JOURNAL_CSV.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh, delimiter=";"))
    except OSError as exc:
        print(f"journal: {exc}", file=sys.stderr)
        return
    if not rows:
        return

    def num(value: str) -> float:
        try:
            return float(value.replace("+", "").replace(",", "."))
        except (TypeError, ValueError, AttributeError):
            return 0.0

    last_day = max(r.get("sell_date") or "" for r in rows)
    day_rows = [r for r in rows if (r.get("sell_date") or "") == last_day]
    m.gauge("trade_journal_deals_total", "Сделок в журнале (FIFO-пары)", len(rows))
    m.gauge("trade_journal_net_total_rub", "Итог журнала за всё время, ₽", sum(num(r.get("net_rub")) for r in rows))
    m.gauge(
        "trade_journal_commission_total_rub",
        "Комиссия по сделкам журнала за всё время, ₽",
        sum(num(r.get("commission_rub")) for r in rows),
    )
    m.gauge("trade_journal_last_day_net_rub", "Итог последнего дня в журнале, ₽", sum(num(r.get("net_rub")) for r in day_rows))


def collect_services(m: Metrics) -> None:
    for unit in SERVICES:
        active = subprocess.run(
            ["systemctl", "is-active", unit], capture_output=True, text=True, check=False
        ).stdout.strip()
        m.gauge("trade_systemd_up", "systemd-юнит активен (1) или нет (0)", 1 if active == "active" else 0, f'unit="{unit}"')
        restarts = subprocess.run(
            ["systemctl", "show", "-p", "NRestarts", "--value", unit],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        try:
            m.gauge("trade_systemd_restarts_total", "Перезапусков юнита с загрузки", int(restarts), f'unit="{unit}"')
        except ValueError:
            pass

    timeout = 5.0
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    started = time.monotonic()
    try:
        with urllib.request.urlopen(ATR_URL, timeout=timeout, context=ctx) as resp:
            ok = 1 if resp.status < 400 else 0
    except Exception:  # noqa: BLE001
        ok = 0
    m.gauge("trade_http_up", "HTTP-сервис отвечает (1) или нет (0)", ok, 'target="atr-report"')
    m.gauge("trade_http_latency_seconds", "Время ответа HTTP-сервиса, сек", time.monotonic() - started, 'target="atr-report"')


def main() -> int:
    m = Metrics()
    m.gauge("trade_exporter_last_run_timestamp_seconds", "Время последнего запуска экспортёра", time.time())
    collect_finam(m)
    collect_jobs(m)
    collect_journal(m)
    collect_services(m)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUT_FILE.with_suffix(".tmp")
    tmp.write_text(m.text(), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT_FILE)
    print(f"trade.prom: {len(m._metrics)} метрик -> {OUT_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
