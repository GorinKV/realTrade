"""Тесты предохранителя отправки часового отчёта в Telegram.

Правило: при закрытом рынке (самый свежий тик старше 15 минут) свод в Telegram
не уходит, а одинаковый отчёт не отправляется повторно в пределах 20 минут.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import generate_analysis_report as report

UTC = ZoneInfo("UTC")


def _iso(minutes_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _report(price: float = 277.99, stamp: str = "20:11") -> str:
    return f"## 2026-12-12 {stamp} MSK\n\nРынок: ширина 55.4%, SBER {price}\n"


def test_parse_quote_ts_handles_z_and_bad_values():
    parsed = report.parse_quote_ts("2026-12-12T15:59:56.874623Z")
    assert parsed is not None and parsed.year == 2026
    assert report.parse_quote_ts("") is None
    assert report.parse_quote_ts("не дата") is None


def test_newest_quote_age_uses_freshest_tick():
    age = report.newest_quote_age(
        ["2026-12-12T15:59:56Z", _iso(2), "2026-12-11T20:49:57Z"]
    )
    assert age is not None and age < 300


def test_newest_quote_age_none_without_timestamps():
    assert report.newest_quote_age([None, "", "мусор"]) is None


def test_closed_market_skips_telegram(tmp_path):
    state = tmp_path / "telegram_state.json"
    allowed, reason = report.telegram_decision(_report(), 2 * 3600, state_path=state)
    assert allowed is False
    assert "рынок закрыт" in reason


def test_fresh_market_allows_telegram(tmp_path):
    state = tmp_path / "telegram_state.json"
    allowed, _ = report.telegram_decision(_report(), 60, state_path=state)
    assert allowed is True


def test_same_report_not_sent_twice_within_window(tmp_path):
    state = tmp_path / "telegram_state.json"
    text = _report()
    report.remember_telegram_send(text, state_path=state)
    allowed, reason = report.telegram_decision(text, 60, state_path=state)
    assert allowed is False
    assert "уже отправлен" in reason


def test_changed_report_is_sent_even_within_window(tmp_path):
    state = tmp_path / "telegram_state.json"
    report.remember_telegram_send(_report(price=277.99), state_path=state)
    allowed, _ = report.telegram_decision(_report(price=278.55), 60, state_path=state)
    assert allowed is True


def test_header_time_does_not_defeat_dedup(tmp_path):
    """Заголовок со временем меняется каждый прогон и не должен ломать антидубль."""
    state = tmp_path / "telegram_state.json"
    report.remember_telegram_send(_report(stamp="19:11"), state_path=state)
    allowed, _ = report.telegram_decision(_report(stamp="20:11"), 60, state_path=state)
    assert allowed is False


def test_old_send_does_not_block_forever(tmp_path):
    state = tmp_path / "telegram_state.json"
    report.remember_telegram_send(_report(), state_path=state)
    old = {"fingerprint": report.report_fingerprint(_report()),
           "sent_at": (datetime.now(UTC) - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%S") + "Z"}
    state.write_text(json.dumps(old), encoding="utf-8")
    allowed, _ = report.telegram_decision(_report(), 60, state_path=state)
    assert allowed is True


def test_unknown_quote_age_fails_open(tmp_path):
    """Нет меток — отправляем: молчание хуже лишнего сообщения."""
    state = tmp_path / "telegram_state.json"
    allowed, _ = report.telegram_decision(_report(), None, state_path=state)
    assert allowed is True
