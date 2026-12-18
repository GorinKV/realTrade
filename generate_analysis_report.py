#!/usr/bin/env python3
"""Часовой анализ рынка и портфеля (realTrade).

1. Портфель Finam (счёт 950034): equity, кэш, позиции, защитные SL/TP.
2. Скринер «in play» по всему TQBR (MOEX ISS): RVOL, расширение диапазона,
   ATR, гэп, тренд — с готовым планом входа/стопа/цели.
3. Проверка финалистов по реальному стакану Finam (спред, глубина).
4. Результат: /opt/app/scripts/analysis/analysis_latest.md + лог + Telegram.

Запуск:  python generate_analysis_report.py [--no-telegram] [--top N]
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import autotrade  # noqa: E402
import screener  # noqa: E402
from finam_client import FinamClient, book_summary, num  # noqa: E402

OUT = Path("/opt/app/scripts/analysis")
TELEGRAM_CONF = Path("/opt/app/telegram.local.json")
TELEGRAM_STATE = OUT / "telegram_state.json"
MSK = ZoneInfo("Europe/Moscow")
MAX_SPREAD_PCT = 0.4
# Свежесть котировок: если самый новый тик старше, считаем рынок закрытым и в Telegram не шлём.
STALE_AFTER_SEC = 15 * 60
# Антидубль: то же самое сообщение повторно не чаще, чем раз в N секунд.
DEDUP_WINDOW_SEC = 20 * 60


MIX_CONTRACTS = ("MXZ6@RTSX", "MXH7@RTSX", "MXM7@RTSX", "MXU7@RTSX", "MXZ7@RTSX")
_MONTH_CODES = {"F": "01", "G": "02", "H": "03", "J": "04", "K": "05", "M": "06",
                "N": "07", "Q": "08", "U": "09", "V": "10", "X": "11", "Z": "12"}


def mix_label(symbol: str) -> str:
    """MXZ6@RTSX -> MIX-12.26 (месячный код MOEX + последняя цифра года)."""
    ticker = symbol.split("@")[0]
    if len(ticker) == 4 and ticker[2] in _MONTH_CODES and ticker[3].isdigit():
        return f"MIX-{_MONTH_CODES[ticker[2]]}.2{ticker[3]}"
    return "MIX"


def front_mix_contract(client: FinamClient) -> str | None:
    """Ближайший живой контракт MIX: первый со свежей котировкой (<= 3 дней)."""
    now = datetime.now(ZoneInfo("UTC"))
    for sym in MIX_CONTRACTS:
        try:
            q = client.quote(sym) or {}
        except Exception:  # noqa: BLE001 - без данных пробуем следующий контракт
            continue
        last = num(q.get("last"))
        ts = q.get("timestamp") or ""
        if last is None or len(ts) < 19:
            continue
        try:
            quoted = datetime.fromisoformat(ts[:19] + "+00:00")
        except ValueError:
            continue
        if (now - quoted).total_seconds() > 3 * 86400:
            continue
        return sym
    return None


def telegram_send(text: str) -> bool:
    try:
        conf = json.loads(TELEGRAM_CONF.read_text(encoding="utf-8"))
        token, chat = conf.get("bot_token", ""), conf.get("chat_id", "")
    except (OSError, ValueError):
        return False
    if not token or not chat:
        return False
    body = urllib.parse.urlencode(
        {"chat_id": chat, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": "true"}
    ).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001 - уведомление не должно ломать отчёт
        return False


def parse_quote_ts(raw) -> datetime | None:
    """Метка котировки Finam (ISO, обычно с Z) -> aware datetime UTC."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw)[:19] + "+00:00")
    except ValueError:
        return None


def newest_quote_age(timestamps, now: datetime | None = None) -> float | None:
    """Возраст самой свежей котировки в секундах; None — если меток нет."""
    moments = [m for m in (parse_quote_ts(t) for t in timestamps) if m is not None]
    if not moments:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0.0, (now - max(moments)).total_seconds())


def report_fingerprint(report_text: str) -> str:
    """Отпечаток отчёта без строки-заголовка со временем: он меняется при каждом прогоне."""
    body = "\n".join(report_text.splitlines()[1:])
    return hashlib.sha1(body.encode("utf-8")).hexdigest()


def telegram_decision(
    report_text: str,
    quote_age: float | None,
    state_path: Path = TELEGRAM_STATE,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Стоит ли отправлять свод в Telegram. (True, причина) — отправить."""
    now = now or datetime.now(timezone.utc)
    if quote_age is not None and quote_age > STALE_AFTER_SEC:
        return False, f"рынок закрыт, данные {int(quote_age // 60)} мин назад"
    fingerprint = report_fingerprint(report_text)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if state.get("fingerprint") == fingerprint:
        last = parse_quote_ts(state.get("sent_at"))
        if last is not None and (now - last).total_seconds() < DEDUP_WINDOW_SEC:
            return False, "такой же отчёт уже отправлен недавно"
    return True, "отправка"


def remember_telegram_send(report_text: str, state_path: Path = TELEGRAM_STATE) -> None:
    state = {"fingerprint": report_fingerprint(report_text), "sent_at": datetime.now(timezone.utc).isoformat()}
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def portfolio_block(client: FinamClient) -> tuple[list[str], dict]:
    acc = client.account()
    equity = num(acc.get("equity"), 0.0) or 0.0
    cash = client.cash_rub()
    positions = []
    for p in acc.get("positions") or []:
        qty = num(p.get("quantity"), 0.0) or 0.0
        if not qty:
            continue
        positions.append(
            {
                "symbol": p.get("symbol"),
                "qty": qty,
                "avg": num(p.get("average_price")),
                "last": num(p.get("current_price")),
                "pnl": num(p.get("unrealized_pnl"), 0.0) or 0.0,
            }
        )

    covered: dict[tuple[str, str], float] = {}
    pending: list[dict] = []
    orders_error = None
    try:
        active = client.active_orders()
    except Exception as exc:  # noqa: BLE001 - 503 на /orders не должен ломать отчёт
        active = []
        orders_error = exc
    if orders_error is not None:
        lines_orders_warning = f"⚠️ активные заявки недоступны ({orders_error}) — статус защиты не проверен"
    else:
        lines_orders_warning = None
    for order in active:
        sltp = order.get("sltp_order") or {}
        if sltp:
            symbol = sltp.get("symbol", "")
            side = sltp.get("side") or ""
            covered[(symbol, side)] = covered.get((symbol, side), 0.0) + (num(sltp.get("quantity_sl"), 0.0) or 0.0)
            pending.append(
                {
                    "order_id": order.get("order_id"),
                    "symbol": symbol,
                    "side": side,
                    "status": order.get("status"),
                    "sl": num(sltp.get("sl_price")),
                    "tp": num(sltp.get("tp_price")),
                    "qty_sl": num(sltp.get("quantity_sl")),
                    "qty_tp": num(sltp.get("quantity_tp")),
                }
            )

    lines = [
        *([lines_orders_warning] if lines_orders_warning else []),
        f"Портфель Finam {client.account_id}: equity {equity:,.2f} ₽, кэш {cash:,.2f} ₽"
        .replace(",", " ")
        .replace("₽  кэш", "₽, кэш"),
    ]
    for p in positions:
        lines.append(
            f"  {p['symbol']}: {p['qty']:.0f} шт, средняя {p['avg']}, последняя {p['last']}, PnL {p['pnl']:+.2f} ₽"
        )
    if not positions:
        lines.append("  позиций нет")
    for deal in pending:
        lines.append(
            f"  защита {deal['symbol']}: SL {deal['sl']} / TP {deal['tp']} "
            f"(SL {deal['qty_sl']:.0f} шт, TP {deal['qty_tp']:.0f} шт), статус {deal['status']}"
        )
    for p in positions:
        if orders_error is not None:
            break
        volume = abs(p["qty"])
        want = "SIDE_BUY" if (p.get("qty") or 0) < 0 else "SIDE_SELL"
        if covered.get((p["symbol"], want), 0.0) < volume:
            lines.append(
                f"  ⚠️ {p['symbol']}: без стопа {volume - covered.get((p['symbol'], want), 0.0):.0f} шт из {volume:.0f}"
            )

    # Сводка защиты: безубыток (стоп у входа) / защищённая прибыль (стоп лучше входа на ≥0.9%) / плюс без безубытка / минус
    sl_by_symbol = {(d["symbol"], d["side"]): d["sl"] for d in pending if d.get("sl")}
    stats: dict[str, object] = {
        "total": len(positions),
        "breakeven": [],
        "protected": [],
        "plus_plain": [],
        "minus": [],
        "unprotected": [],
    }
    for p in positions:
        avg, last = p.get("avg") or 0.0, p.get("last") or 0.0
        if not avg:
            continue
        sym = (p["symbol"] or "").split("@")[0]
        short = (p.get("qty") or 0) < 0
        want = "SIDE_BUY" if short else "SIDE_SELL"
        sl = sl_by_symbol.get((p["symbol"], want))
        # Для шорта прибыль защищена, когда стоп ниже входа, для лонга — выше.
        ratio = ((1.0 - sl / avg) if short else (sl / avg - 1.0)) if sl else None
        if not sl:
            stats["unprotected"].append(sym)
        if ratio is not None and ratio >= 0.009:
            stats["protected"].append(sym)
        elif ratio is not None and ratio >= -0.001:
            stats["breakeven"].append(sym)
        elif last < avg:
            stats["minus"].append(sym)
        else:
            stats["plus_plain"].append(sym)
    def _fmt(name: str, items: list[str]) -> str:
        return f"{name}: {len(items)}" + (f" — {', '.join(items)}" if items else " — нет")

    lines.append(f"  Защита портфеля: позиций {stats['total']}")
    lines.append("    " + _fmt("безубыток (стоп у входа)", stats["breakeven"]))
    lines.append("    " + _fmt("защищённая прибыль (стоп лучше входа на ≥0.9%)", stats["protected"]))
    lines.append("    " + _fmt("плюс без безубытка", stats["plus_plain"]))
    lines.append("    " + _fmt("в минусе", stats["minus"]))
    if stats["unprotected"]:
        lines.append("    " + _fmt("⚠️ без стопа", stats["unprotected"]))
    return lines, {"equity": equity, "cash": cash, "positions": positions, "protection": pending, "stats": stats}


def enrich_with_finam(client: FinamClient, candidates: list[dict]) -> list[dict]:
    """Реальные bid/ask Finam + поток T-Invest (общая логика в autotrade)."""
    return autotrade.enrich_candidates(client, candidates, MAX_SPREAD_PCT)


def render(result: dict, port_lines: list[str], portfolio: dict, trade_text: str | None = None) -> str:
    lines = [f"## {result['generated_at']}", ""]
    lines += port_lines
    if trade_text:
        lines += ["", trade_text]
    market = result["market"]
    lines += [
        "",
        f"Рынок: ширина {market['breadth']}% ({market['advancers']}↑ / {market['decliners']}↓), "
        f"+2%: {market['up2']}, −2%: {market['down2']}, оборот {market['turnover_rub'] / 1e9:.1f} млрд ₽",
        "",
    ]
    if not result["candidates"]:
        lines.append("Кандидатов (long) нет: ни одна бумага не проходит фильтры ликвидности/ATR/комиссии.")
    else:
        lines += [
            "| # | Тикер | Сетап | Цена | Δдень | RVOL | ATR% | Вход | Стоп | Цель | R:R | Лоты | Спред | Поток T |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for i, c in enumerate(result["candidates"], 1):
            p = c["plan"]
            spread = f"{c['spread_pct']:.2f}%" if c.get("spread_pct") is not None else "—"
            flow = c.get("flow")
            flow_txt = f"{flow['bias']:+.0f} ({flow['note']})" if flow else "—"
            lines.append(
                f"| {i} | {c['ticker']}{' 📌' if c.get('pinned') else ''} | {p['setup']} | {c['last']:.4g} | {c['chg']:+.2f}% | "
                f"{c['rvol']:.1f}× | {c['atr_pct']:.1f} | {p['entry']:.4g} | {p['stop']:.4g} | "
                f"{p['target']:.4g} | {p['rr']:.1f} | {p['lots']} | {spread} | {flow_txt} |"
            )
        if result.get("pin_missing"):
            lines.append("")
            lines.append("📌 не прошли фильтры: " + ", ".join(result["pin_missing"]))
    shorts = result.get("short_candidates") or []
    if shorts:
        lines += [
            "",
            "### In play short (шорт)",
            "",
            "| # | Тикер | Сетап | Цена | Δдень | RVOL | ATR% | Вход | Стоп | Цель | R:R | Лоты | Спред | Поток T |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for i, c in enumerate(shorts, 1):
            p = c["plan"]
            spread = f"{c['spread_pct']:.2f}%" if c.get("spread_pct") is not None else "—"
            flow = c.get("flow")
            flow_txt = f"{flow['bias']:+.0f} ({flow['note']})" if flow else "—"
            lines.append(
                f"| {i} | {c['ticker']} | {p['setup']} | {c['last']:.4g} | {c['chg']:+.2f}% | "
                f"{c['rvol']:.1f}× | {c['atr_pct']:.1f} | {p['entry']:.4g} | {p['stop']:.4g} | "
                f"{p['target']:.4g} | {p['rr']:.1f} | {p['lots']} | {spread} | {flow_txt} |"
            )
        lines += [
            "",
            "Шорт: вход — пробой дневного минимума −0.1 ATR (breakdown), возврат к SMA "
            "(pullback) или отбой от плотности асков (bounce); стоп +1.2 ATR сверху, цель −2.5 ATR.",
        ]
    lines += [
        "",
        "Вход (long): пробой дневного максимума +0.1 ATR (breakout) либо текущая цена (pullback / bounce — отскок от плотности). "
        "Стоп 1.2 ATR, цель 2.5 ATR. Риск 0.5% equity; лоты посчитаны от equity и кэша Finam.",
        "Данные: MOEX ISS (весь рынок) + T-Invest (стакан/лента). Исполнение и проверка перед сделкой: Финам.",
    ]
    return "\n".join(lines) + "\n"


def render_telegram(result: dict, port_lines: list[str], portfolio: dict, trade_text: str | None = None) -> str:
    market = result["market"]
    parts = [
        f"📊 <b>Анализ {result['generated_at']}</b>",
        "",
        *[html.escape(line) for line in port_lines],
        "",
        *([html.escape(trade_text), ""] if trade_text else []),
        f"Рынок: ширина {market['breadth']}% ({market['advancers']}↑/{market['decliners']}↓), "
        f"оборот {market['turnover_rub'] / 1e9:.1f} млрд ₽",
        "",
    ]
    if not result["candidates"]:
        parts.append("Кандидатов (long) нет — фильтры ликвидности/ATR не пройдены.")
    else:
        parts.append("<b>В игре (long):</b>")
        for i, c in enumerate(result["candidates"], 1):
            p = c["plan"]
            spread = f", спред {c['spread_pct']:.2f}%" if c.get("spread_pct") is not None else ""
            flow = c.get("flow")
            flow_txt = f", поток {flow['bias']:+.0f}" if flow else ""
            parts.append(
                f"{i}. <b>{c['ticker']}</b>{' 📌' if c.get('pinned') else ''} {c['last']:.4g} ({c['chg']:+.2f}%), "
                f"RVOL {c['rvol']:.1f}×, ATR {c['atr_pct']:.1f}%{spread}{flow_txt}\n"
                f"   вход {p['entry']:.4g} / стоп {p['stop']:.4g} / цель {p['target']:.4g} "
                f"(R:R {p['rr']:.1f}, {p['lots']} лот)"
            )
    shorts = result.get("short_candidates") or []
    if shorts:
        parts += ["", "<b>В игре (short):</b>"]
        for i, c in enumerate(shorts, 1):
            p = c["plan"]
            spread = f", спред {c['spread_pct']:.2f}%" if c.get("spread_pct") is not None else ""
            flow = c.get("flow")
            flow_txt = f", поток {flow['bias']:+.0f}" if flow else ""
            parts.append(
                f"{i}. <b>{c['ticker']}</b> {c['last']:.4g} ({c['chg']:+.2f}%), "
                f"RVOL {c['rvol']:.1f}×, ATR {c['atr_pct']:.1f}%{spread}{flow_txt}\n"
                f"   {p['setup']}: вход {p['entry']:.4g} / стоп {p['stop']:.4g} / цель {p['target']:.4g} "
                f"(R:R {p['rr']:.1f}, {p['lots']} лот)"
            )
    parts += ["", "<i>Риск 0.5% equity; комиссия 0,075%/сторона учтена.</i>"]
    return "\n".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Часовой анализ рынка и портфеля")
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--force", action="store_true", help="отправить в Telegram даже при закрытом рынке/дубле")
    parser.add_argument("--no-autotrade", action="store_true", help="только анализ, без сделки")
    parser.add_argument("--top", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=25.0)
    args = parser.parse_args()

    client = FinamClient(timeout=args.timeout)
    port_lines, portfolio = portfolio_block(client)
    result = screener.screen(
        equity=portfolio["equity"],
        cash=portfolio["cash"],
        top=args.top + 4,
        pin=screener.load_pins(),
    )
    result["candidates"] = enrich_with_finam(client, result["candidates"])
    result["candidates"].sort(key=lambda c: c["score"], reverse=True)
    result["short_candidates"] = enrich_with_finam(client, result.get("short_candidates") or [])
    result["short_candidates"].sort(key=lambda c: c["score"], reverse=True)
    # Пин не должен выпасть при финальном срезе top: держим его отдельно.
    head = result["candidates"][: args.top]
    head_tickers = {c["ticker"] for c in head}
    result["candidates"] = head + [
        c for c in result["candidates"] if c.get("pinned") and c["ticker"] not in head_tickers
    ]
    # Пин мог отвалиться на проверке стакана Finam (широкий спред) — покажем это явно.
    present = {c["ticker"] for c in result["candidates"]}
    result["pin_missing"] = sorted(
        set(result.get("pin_missing") or []) | (set(result.get("pinned") or []) - present)
    )

    trade_text = None
    if not args.no_autotrade:
        try:
            trade_result = autotrade.maybe_trade(client, result["candidates"])
            trade_text = autotrade.render(trade_result)
        except Exception as exc:  # noqa: BLE001 - торговля не должна ломать анализ
            trade_text = f"Автоторговля: пропуск — не удалось получить состояние счёта/заявок ({exc})"
        if autotrade.autotrade_cfg().get("allow_short"):
            try:
                short_result = autotrade.maybe_short(client, result["short_candidates"])
                short_text = autotrade.render(short_result)
                trade_text = f"{trade_text}\n{short_text}" if trade_text else short_text
            except Exception as exc:  # noqa: BLE001
                trade_text = (trade_text or "") + f"\nАвтошорт: пропуск — ошибка ({exc})"
        print(trade_text)

    report = render(result, port_lines, portfolio, trade_text)
    # Команда владельца (Telegram): фьючерсы — тикеры в формате @RTSX, без данных — выкидываем
    futures_candidates = (
        ("BRF7@RTSX", "Фьючерс: нефть Brent (BR-1.27)"),
        ("NGZ6@RTSX", "Фьючерс: природный газ (NG-12.26)"),
        ("GNZ6@RTSX", "Фьючерс: золото (GOLDM-12.26)"),
        ("SVZ6@RTSX", "Фьючерс: серебро (SI/SILV-12.26)"),
        ("SIZ6@RTSX", "Фьючерс: Si-12.26 (USD/RUB)"),
    )
    mix = front_mix_contract(client)
    if mix:
        futures_candidates += ((mix, f"Фьючерс: индекс МосБиржи ({mix_label(mix)})"),)
    futures_candidates += (("RTSI@RTSX", "Индекс РФ (RTS)"),)
    futures_lines = [
        "",
        "## Фьючерсы",
        "",
        "| Тикер | Название | Цена | Δ днём | Объём |",
        "|---|---|---|---|---|",
    ]
    quote_ts: list = []
    for sym, label in futures_candidates:
        try:
            q = client.quote(sym) or {}
            last = num(q.get("last"))
            if last is None:
                continue  # тикер не отдает котировку — выкидываем из отчёта
            quote_ts.append(q.get("timestamp"))
            chg = num(q.get("change"))
            vol = num(q.get("volume"))
            futures_lines.append(f"| {sym} | {label} | {last} | {chg} | {vol} |")
        except Exception:  # noqa: BLE001 - тикер без данных не попадает в отчёт
            continue
    report = report.rstrip("\n") + "\n" + "\n".join(futures_lines) + "\n"
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "analysis_latest.md").write_text(report, encoding="utf-8")
    with (OUT / "analysis_log.txt").open("a", encoding="utf-8") as fh:
        fh.write(report + "\n" + "-" * 40 + "\n")
    print(report)

    if not args.no_telegram:
        text = render_telegram(result, port_lines, portfolio, trade_text)
        if args.force:
            allowed, reason = True, "принудительно (--force)"
        else:
            allowed, reason = telegram_decision(text, newest_quote_age(quote_ts))
        if allowed:
            ok = telegram_send(text)
            if ok:
                remember_telegram_send(text)
            print(f"telegram: {'отправлено' if ok else 'не отправлено'}")
        else:
            print(f"telegram: пропуск ({reason})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
