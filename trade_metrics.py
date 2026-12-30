#!/usr/bin/env python3
"""Метрики торгового контура для Пантеона (Prometheus textfile collector).

Пишет /srv/pantheon/metrics/trade.prom, откуда их забирает node_exporter
(veles-host) и складывает в Симаргла. Запуск по cron каждую минуту (flock
не даёт параллельным прогонам накладываться при медленном Finam API):
    * * * * * /usr/bin/flock -n /tmp/trade_metrics.lock /opt/app/venv/bin/python3 /home/kvg/realTrade/trade_metrics.py

Ничего не меняет в торговле: только читает счёт Finam, заказы, состояние
systemd-юнитов и время последнего успешного запуска cron-задач.
"""
from __future__ import annotations

import csv
import json
import os
import select
import ssl
import subprocess
import sys
import time
import urllib.error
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
    # три режима отчёта: по файлу на режим — видно, какой именно запуск пропущен
    "evening_morning": ANALYSIS_DIR / "evening_morning.md",
    "evening_interim": ANALYSIS_DIR / "evening_interim.md",
    "evening_full": ANALYSIS_DIR / "evening_full.md",
    "analysis": ANALYSIS_DIR / "analysis_latest.md",
    "trade_journal": JOURNAL_CSV,
    "trailing": BASE / "trailing.log",
    "autotrade_decisions": BASE / "trades_journal.jsonl",
}
SERVICES = ("atr-report", "universal-bot")
ATR_URL = "https://127.0.0.1:9443/docs"

# --- торговые сервисы: heartbeat-файлы и допустимое отставание ---
# Два режима control_positions.py пишут каждый свой heartbeat:
#   * --futures-only ходит каждую минуту → 5 минут без отметки = 5 пропущенных
#     прогонов; это критично, стопы фьючерсов не трейлятся;
#   * --stocks-only ходит раз в 30 минут → 45 минут = один пропуск с запасом
#     15 минут (сам прогон может идти десятки секунд).
CONTROL_HEARTBEAT_FUTURES = BASE / "control_positions_futures.heartbeat"
CONTROL_HEARTBEAT_STOCKS = BASE / "control_positions_stocks.heartbeat"
STOPS_FUTURES_MAX_AGE = 5 * 60
STOPS_STOCKS_MAX_AGE = 45 * 60
# generate_analysis_report.py (анализ + автоторговля) ходит раз в час,
# один пропуск не должен тушить плитку, поэтому 2 часа.
ANALYSIS_MAX_AGE = 2 * 3600
# density_autotrade.py ходит каждую минуту и в конце успешного прогона
# перезаписывает density_state.json. 5 минут без обновления = 5 пропусков.
DENSITY_STATE_FILE = BASE / "density_state.json"
DENSITY_AUTOTRADE_MAX_AGE = 5 * 60

# --- MCP-серверы ---
FINAM_MCP_URL = "https://ai.finam.ru/mcp"
TINVEST_MCP_BIN = Path("/home/kvg/tinvest-mcp/.venv/bin/tinvest-mcp")
TINVEST_MCP_ENV = {
    "TINVEST_MCP_CONFIG": "/home/kvg/.config/tinvest-mcp/config.toml",
    "TINVEST_MCP_ENV_FILE": "/home/kvg/.config/tinvest-mcp/.env",
    "TINVEST_MCP_STATE_DIR": "/home/kvg/.local/state/tinvest-mcp",
}


LBL = 'mythos="veles",service="trading"'


def fnum(value) -> float:
    """Finam отдаёт числа как {"value": "1.23"} или как float."""
    if isinstance(value, dict):
        value = value.get("value")
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _norm_symbol(symbol: str) -> str:
    """SBER@MISX и SBER — одна и та же бумага: суффикс площадки отбрасываем."""
    return (symbol or "").split("@", 1)[0].strip().upper()


def protection_counts(positions, orders) -> dict[str, int]:
    """Сколько открытых позиций закрыто стопом полностью, частично и никак.

    Считаем только SLTP-заявки с quantity_sl > 0: тейк-профит защитой не
    считается. Позиция с частичным покрытием попадает и в "partial", и в
    "unprotected": остаток без стопа — это риск, а не защита.
    """
    covered: dict[str, float] = {}
    for order in orders or []:
        sltp = order.get("sltp_order") or {}
        symbol = _norm_symbol(sltp.get("symbol") or "")
        qty = abs(fnum(sltp.get("quantity_sl")))
        if symbol and qty > 0:
            covered[symbol] = covered.get(symbol, 0.0) + qty

    stats = {"protected": 0, "partial": 0, "unprotected": 0}
    for position in positions or []:
        volume = abs(fnum(position.get("quantity")))
        if volume <= 0:
            continue
        have = covered.get(_norm_symbol(position.get("symbol") or ""), 0.0)
        if have >= volume:
            stats["protected"] += 1
        elif have > 0:
            stats["partial"] += 1
            stats["unprotected"] += 1
        else:
            stats["unprotected"] += 1
    return stats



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

        stats = protection_counts(positions, active)
        m.gauge(
            "trade_positions_protected",
            "Открытые позиции, полностью покрытые стоп-лоссом",
            stats["protected"],
        )
        m.gauge(
            "trade_positions_unprotected",
            "Открытые позиции без стопа или с частичным покрытием",
            stats["unprotected"],
        )
        m.gauge(
            "trade_positions_partial",
            "Открытые позиции, покрытые стопом частично",
            stats["partial"],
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


def collect_service_health(m: Metrics) -> None:
    """Живость торговых сервисов по их следам: heartbeat стопов и отчёт анализа.

    Отдельные метрики, а не trade_job_age_seconds: плитка должна показывать
    «работает / не работает» с порогом, а не сырой возраст файла.
    """
    now = time.time()
    checks = {
        # control_positions.py --futures-only: стопы, тейки и трейлинг фьючерсов
        "stops_futures": (CONTROL_HEARTBEAT_FUTURES, STOPS_FUTURES_MAX_AGE),
        # control_positions.py --stocks-only: стопы, тейки и трейлинг акций
        "stops_stocks": (CONTROL_HEARTBEAT_STOCKS, STOPS_STOCKS_MAX_AGE),
        # generate_analysis_report.py: анализ рынка + автоторговля
        "analysis": (ANALYSIS_DIR / "analysis_latest.md", ANALYSIS_MAX_AGE),
        # density_autotrade.py: минутный цикл торговли сетапом плотностей
        "density_autotrade": (DENSITY_STATE_FILE, DENSITY_AUTOTRADE_MAX_AGE),
    }
    for name, (path, max_age) in checks.items():
        try:
            age = now - path.stat().st_mtime
        except OSError:
            m.gauge(
                "trade_service_up",
                "Сервис торгового контура работает (1) или нет (0)",
                0,
                f'component="{name}"',
            )
            continue
        m.gauge(
            "trade_service_up",
            "Сервис торгового контура работает (1) или нет (0)",
            1 if age <= max_age else 0,
            f'component="{name}"',
        )
        m.gauge(
            "trade_service_age_seconds",
            "Сколько секунд назад сервис подавал признаки жизни",
            age,
            f'component="{name}"',
        )


def probe_finam_mcp(timeout: float = 8.0) -> tuple[int, float]:
    """Жив ли облачный MCP Финама: HTTPS-ответ шлюза.

    401/403 — нормальный признак жизни (сервер требует OAuth-токен),
    поэтому «нет» ставим только при сетевой ошибке или 5xx.
    """
    started = time.monotonic()
    ok = 0
    try:
        request = urllib.request.Request(
            FINAM_MCP_URL,
            headers={"User-Agent": "realTrade-monitor", "Accept": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            ok = 1 if response.status < 500 else 0
    except urllib.error.HTTPError as exc:
        ok = 1 if exc.code < 500 else 0
    except Exception:  # noqa: BLE001 — сеть, DNS, TLS: сервер недоступен
        ok = 0
    return ok, time.monotonic() - started


def probe_tinvest_mcp(timeout: float = 12.0) -> tuple[int, float]:
    """Жив ли локальный MCP Т-Банка: запуск и handshake initialize по stdio.

    Сервер запускается дочерним процессом ровно как его запускает OpenCode:
    те же конфиг, .env и каталог состояния. После ответа процесс гасим.
    """
    started = time.monotonic()
    if not TINVEST_MCP_BIN.exists():
        return 0, 0.0
    env = {**os.environ, **TINVEST_MCP_ENV}
    try:
        process = subprocess.Popen(
            [str(TINVEST_MCP_BIN)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=env,
        )
    except OSError:
        return 0, time.monotonic() - started

    ok = 0
    try:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "trade_metrics", "version": "1"},
            },
        }
        process.stdin.write(json.dumps(request) + "\n")
        process.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            ready, _, _ = select.select([process.stdout], [], [], left)
            if not ready:
                break
            line = process.stdout.readline()
            if not line:
                break
            try:
                data = json.loads(line)
            except ValueError:
                continue  # баннер/лог в stdout — не ответ JSON-RPC
            if data.get("id") == 1 and ("result" in data or "error" in data):
                ok = 1 if "result" in data else 0
                break
    except (BrokenPipeError, OSError, ValueError):
        ok = 0
    finally:
        process.terminate()
        try:
            process.wait(3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(3)
    return ok, time.monotonic() - started


def collect_mcp(m: Metrics) -> None:
    """trade_mcp_up{target="finam"|"tbank"} — доступность MCP-серверов."""
    for target, probe in (("finam", probe_finam_mcp), ("tbank", probe_tinvest_mcp)):
        ok, latency = probe()
        m.gauge(
            "trade_mcp_up",
            "MCP-сервер отвечает (1) или нет (0)",
            ok,
            f'target="{target}"',
        )
        m.gauge(
            "trade_mcp_latency_seconds",
            "Время проверки MCP-сервера, сек",
            latency,
            f'target="{target}"',
        )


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
    collect_service_health(m)
    collect_mcp(m)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OUT_FILE.with_suffix(".tmp")
    tmp.write_text(m.text(), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT_FILE)
    print(f"trade.prom: {len(m._metrics)} метрик -> {OUT_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
