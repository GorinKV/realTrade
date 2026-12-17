"""Повторы cron-задач при временных сбоях Finam API."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from finam_client import FinamError
from job_retry import run_with_retries

MSK = ZoneInfo("Europe/Moscow")


def test_run_with_retries_returns_first_success():
    calls, sleeps = [], []
    got = run_with_retries(lambda: calls.append(1) or "ok", attempts=3, delay=0,
                           sleep=sleeps.append)
    assert got == "ok"
    assert len(calls) == 1 and sleeps == []


def test_run_with_retries_retries_finam_error_with_delay():
    calls, sleeps, printed = [], [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise FinamError(503, "io exception")
        return "done"

    got = run_with_retries(flaky, attempts=3, delay=60, label="job",
                           sleep=sleeps.append)
    assert got == "done"
    assert len(calls) == 3
    assert sleeps == [60, 60]


def test_run_with_retries_raises_after_last_attempt():
    calls, sleeps = [], []

    def always_fail():
        calls.append(1)
        raise FinamError(503, "io exception")

    with pytest.raises(FinamError):
        run_with_retries(always_fail, attempts=2, delay=5, sleep=sleeps.append)
    assert len(calls) == 2 and sleeps == [5]


def test_run_with_retries_does_not_retry_other_errors():
    calls = []

    def broken():
        calls.append(1)
        raise ValueError("баг в расчёте")

    with pytest.raises(ValueError):
        run_with_retries(broken, attempts=3, delay=0, sleep=lambda s: None)
    assert len(calls) == 1


def test_trade_journal_retries_and_keeps_files_on_failure(monkeypatch, tmp_path):
    """Сбой Finam на 19:05 не должен оставлять журнал от прошлого дня."""
    import trade_journal as tj

    monkeypatch.setattr(tj, "OUT", tmp_path)
    now = datetime(2026, 12, 17, 21, 5, tzinfo=MSK)
    start = datetime(2026, 10, 1, tzinfo=MSK)
    calls: list[int] = []

    def collect(days):
        calls.append(days)
        if len(calls) == 1:
            raise FinamError(503, "io exception")
        return [], [], now, start

    monkeypatch.setattr(tj, "collect", collect)
    assert tj.main(["--attempts", "3", "--retry-delay", "0"]) == 0
    assert calls == [120, 120]
    assert (tmp_path / "trade_journal.csv").exists()
    assert (tmp_path / "trade_journal.md").exists()


def test_trade_journal_does_not_write_on_total_failure(monkeypatch, tmp_path):
    import trade_journal as tj

    monkeypatch.setattr(tj, "OUT", tmp_path)

    def collect(days):
        raise FinamError(503, "io exception")

    monkeypatch.setattr(tj, "collect", collect)
    with pytest.raises(FinamError):
        tj.main(["--attempts", "2", "--retry-delay", "0"])
    assert list(tmp_path.iterdir()) == []
