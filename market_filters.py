#!/usr/bin/env python3
"""Рыночные фильтры для сетапа плотностей (идея 5 владельца, 29.12.2026).

Данные берутся только для чтения из T-Invest (сделки идут через Finam):
  * сектор акции/фонда — для ограничения корреляции (не более N позиций
    в одном секторе);
  * ближайшие дивидендные даты (record_date / last_buy_date) — чтобы не
    входить прямо перед дивидендным гэпом.

Ответы кэшируются на диск (`market_filters_cache.json`): сектор — надолго,
дивиденды — на несколько часов. Если T-Invest/токен недоступен, фильтры
не блокируют торговлю: возвращается пустая мета (fail-open), причина
пишется в поле error только в кэше процесса.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CACHE_FILE = Path(__file__).with_name("market_filters_cache.json")
TINVEST_ENV = Path(__file__).with_name("tinvest.env")
TINVEST_APP_DIR = Path("/opt/app")

SECTOR_TTL_SEC = 7 * 24 * 3600
DIVIDEND_TTL_SEC = 6 * 3600
DIVIDEND_LOOKAHEAD_DAYS = 45


def _load_token() -> str:
    token = os.environ.get("TINKOFF_TOKEN") or ""
    if token:
        return token
    try:
        for line in TINVEST_ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key in ("TINKOFF_TOKEN", "TINVEST_READONLY_TOKEN", "TINVEST_TOKEN"):
                token = value.strip().strip('"').strip("'")
                if token:
                    break
    except OSError:
        token = ""
    return token


def _load_cache() -> dict:
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("tickers", {})
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"tickers": {}}


def _save_cache(cache: dict) -> None:
    tmp = CACHE_FILE.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CACHE_FILE)
    except OSError:
        pass


def _shared_services():
    token = _load_token()
    if not token:
        raise RuntimeError("нет T-Invest токена")
    os.environ["TINKOFF_TOKEN"] = token
    if str(TINVEST_APP_DIR) not in sys.path:
        sys.path.insert(0, str(TINVEST_APP_DIR))
    import tinvest_shared  # type: ignore
    return tinvest_shared.shared()


def _fetch_remote(ticker: str, now: datetime) -> dict:
    """Сектор и ближайшие дивиденды по тикеру (T-Invest, только чтение)."""
    from t_tech.invest.schemas import InstrumentIdType

    services = _shared_services()
    inst = None
    errors: list[str] = []
    for method in ("share_by", "etf_by"):
        try:
            fn = getattr(services.instruments, method)
            kwargs = {"id_type": InstrumentIdType.INSTRUMENT_ID_TYPE_TICKER,
                      "id": ticker}
            if method == "share_by":
                kwargs["class_code"] = "TQBR"
            resp = fn(**kwargs)
            inst = resp.instrument
            if inst is not None:
                break
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{method}: {type(exc).__name__}: {exc}")
    if inst is None:
        return {"sector": None, "next_dividend": None, "last_buy_date": None,
                "error": "; ".join(errors)[:300]}
    sector = str(getattr(inst, "sector", "") or "") or None
    figi = str(getattr(inst, "figi", "") or "")
    next_dividend = None
    last_buy = None
    if figi:
        try:
            start = now.astimezone(timezone.utc) - timedelta(days=1)
            end = now.astimezone(timezone.utc) + timedelta(days=DIVIDEND_LOOKAHEAD_DAYS)
            resp = services.instruments.get_dividends(
                figi=figi, from_=start, to=end,
            )
            today = now.date()
            dates: list[tuple[date, date | None]] = []
            for div in resp.dividends or []:
                rec = getattr(div, "record_date", None)
                rec_d = rec.date() if isinstance(rec, datetime) else rec
                lb = getattr(div, "last_buy_date", None)
                lb_d = lb.date() if isinstance(lb, datetime) else lb
                if rec_d and rec_d >= today:
                    dates.append((rec_d, lb_d))
            if dates:
                dates.sort(key=lambda x: x[0])
                next_dividend = dates[0][0].isoformat()
                last_buy = dates[0][1].isoformat() if dates[0][1] else None
        except Exception as exc:  # noqa: BLE001
            errors.append(f"dividends: {type(exc).__name__}: {exc}")
    out = {"sector": sector, "next_dividend": next_dividend,
           "last_buy_date": last_buy}
    if errors:
        out["error"] = "; ".join(errors)[:300]
    return out


def meta_for_tickers(tickers: list[str], now: datetime | None = None,
                     *, fetch_remote=None) -> dict[str, dict]:
    """Мета по тикерам с дисковым кэшем: {ticker: {sector, next_dividend, last_buy_date}}."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ts = now.timestamp()
    cache = _load_cache()
    rows = cache.setdefault("tickers", {})
    fetch = fetch_remote or _fetch_remote
    changed = False
    out: dict[str, dict] = {}
    for raw in tickers:
        ticker = str(raw or "").split("@")[0].upper().strip()
        if not ticker:
            continue
        entry = rows.get(ticker) if isinstance(rows.get(ticker), dict) else {}
        fetched_at = float(entry.get("fetched_at") or 0)
        age = ts - fetched_at
        sector_fresh = bool(entry.get("sector")) and age <= SECTOR_TTL_SEC
        div_fresh = age <= DIVIDEND_TTL_SEC
        if not (sector_fresh and div_fresh):
            try:
                fresh = fetch(ticker, now)
            except Exception as exc:  # noqa: BLE001 - fail-open, не блокируем входы
                fresh = {"error": f"{type(exc).__name__}: {exc}"}
                if entry:
                    # оставляем старые данные сектора/дивидендов, помечаем ошибку
                    entry = {**entry, "error": fresh["error"]}
                    rows[ticker] = entry
                    changed = True
                    out[ticker] = entry
                    continue
            merged = {**(entry if div_fresh else {}), **fresh, "fetched_at": ts}
            # если сектор не получен, сохраняем ранее известный
            if not merged.get("sector") and entry.get("sector"):
                merged["sector"] = entry["sector"]
            rows[ticker] = merged
            changed = True
            entry = merged
        out[ticker] = entry
    if changed:
        _save_cache(cache)
    return out


def dividend_gap_soon(meta: dict, now: datetime | None = None,
                      guard_days: int = 3) -> bool:
    """Есть ли дивидендная отсечка в ближайшие guard_days дней (гэп)."""
    if not meta:
        return False
    today = (now or datetime.now(timezone.utc)).date()
    for key in ("last_buy_date", "next_dividend"):
        value = meta.get(key)
        if not value:
            continue
        try:
            d = date.fromisoformat(str(value)[:10])
        except ValueError:
            continue
        if today <= d <= today + timedelta(days=max(0, guard_days)):
            return True
    return False
