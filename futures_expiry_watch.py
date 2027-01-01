#!/usr/bin/env python3
"""Напоминание об окончании фьючерсов (правило из trade_config.json:
3 дня заранее, утром и вечером — в 10:00 и 17:00 МСК).

Экспирации берутся с MOEX ISS (LASTTRADEDATE по SECID контракта); дата из
комментария в /opt/app/poll_futures.txt используется только как резерв,
если ISS недоступен. Читает наблюдаемые контракты из /opt/app/poll_futures.txt
и шлёт в Telegram, когда до экспирации ≤ 3 дней.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
POLL = Path("/opt/app/poll_futures.txt")
MOEX_FORTS_URL = (
    "https://iss.moex.com/iss/engines/futures/markets/forts/securities.json"
    "?iss.meta=off&iss.only=securities"
)


def tg_send(text: str) -> None:
    conf = json.loads(Path("/opt/app/telegram.local.json").read_text())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{conf['bot_token']}/sendMessage",
        data=urllib.parse.urlencode({"chat_id": conf["chat_id"], "text": text}).encode(),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def parse_expiry(text: str):
    for part in text.split():
        if len(part) == 10 and part[2] == "." and part[5] == ".":
            try:
                return date(int(part[6:]), int(part[3:5]), int(part[:2]))
            except ValueError:
                pass
    return None


def _parse_iso_date(value: str) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def fetch_moex_expiries(timeout: float = 15.0) -> dict[str, date]:
    """SECID -> LASTTRADEDATE с MOEX ISS (фьючерсы FORTS)."""
    req = urllib.request.Request(MOEX_FORTS_URL, headers={"User-Agent": "realTrade/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        doc = json.loads(resp.read().decode("utf-8", "replace"))
    block = doc.get("securities") or {}
    cols = block.get("columns") or []
    out: dict[str, date] = {}
    for row in block.get("data") or []:
        rec = dict(zip(cols, row))
        secid = str(rec.get("SECID") or "").upper()
        exp = _parse_iso_date(rec.get("LASTTRADEDATE") or "")
        if secid and exp:
            out[secid] = exp
    return out


def _symbol_of_line(line: str) -> str:
    return str(line.split()[0]).split("@")[0].upper()


def load_within_days(path: Path | None = None) -> int:
    """Окно напоминания из trade_config.json (по умолчанию 3 дня)."""
    cfg_path = path or Path(__file__).with_name("trade_config.json")
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        return max(0, int((cfg.get("futures_expiry_warn") or {}).get("within_days", 3)))
    except (OSError, ValueError, TypeError):
        return 3


def build_reminders(
    today: date,
    lines: list[str],
    positions: list[dict] | None = None,
    expiries: dict[str, date] | None = None,
    within_days: int = 3,
) -> list[str]:
    """Напоминания: экспирации в окне (≤within_days и не дальше дня экспирации) +
    позиции, открытые на контрактах с истекающим сроком."""
    exp_map: dict[str, date] = {}
    reminders: list[str] = []
    moex = {str(k).upper(): v for k, v in (expiries or {}).items()}
    for line in lines:
        sym = _symbol_of_line(line)
        exp = moex.get(sym) or parse_expiry(line)
        if not exp:
            continue
        days = (exp - today).days
        if days < -1 or days > within_days:
            continue
        exp_map[sym] = exp
        reminders.append(
            f"⏳ {sym} — экспирирует {exp.strftime('%d.%m.%Y')} "
            f"({'сегодня' if days <= 0 else f'через {days} дн.'})"
        )
    for p in positions or []:
        sym = (p.get("symbol") or "").upper().split("@")[0]
        exp = exp_map.get(sym) or moex.get(sym)
        if not exp:
            continue
        days = (exp - today).days
        if days < -1 or days > within_days:
            continue
        reminders.append(
            f"⚠️ Позиция {sym} открыта на контракт с истекающим сроком "
            f"{exp.strftime('%d.%m.%Y')} — требуется ролл/закрытие."
        )
    return reminders


def _fetch_positions() -> list[dict]:
    try:
        from finam_client import FinamClient, num
        client = FinamClient(timeout=15)
        out = []
        for p in client.account().get("positions") or []:
            qty = num(p.get("quantity"), 0.0) or 0.0
            if qty:
                out.append({"symbol": p.get("symbol") or "", "qty": qty})
        return out
    except Exception:  # noqa: BLE001 - напоминание не должно падать из-за позиций
        return []


def main() -> None:
    if not POLL.exists():
        print("файл не найден", POLL)
        return
    today = datetime.now(MSK).date()
    lines: list[str] = []
    for raw in POLL.read_text().splitlines():
        head = raw.split("#", 1)[0].strip()
        if head and not head.startswith("-"):
            # Оставляем строку с комментарием: дата в нём — резерв, если ISS недоступен.
            lines.append(raw.strip())
    try:
        expiries = fetch_moex_expiries()
    except Exception as exc:  # noqa: BLE001 - резерв: даты из комментариев poll_futures
        print(f"MOEX ISS недоступен ({type(exc).__name__}: {exc}), беру даты из poll_futures.txt")
        expiries = {}
    reminders = build_reminders(
        today,
        lines,
        positions=_fetch_positions(),
        expiries=expiries,
        within_days=load_within_days(),
    )
    if reminders:
        print("\n".join(reminders))
        tg_send("⚠️ Напоминание об экспирации фьючерсов:\n" + "\n".join(reminders))
    else:
        print("экспирации скоро нет")


if __name__ == "__main__":
    raise SystemExit(main())
