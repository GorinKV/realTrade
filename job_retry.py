#!/usr/bin/env python3
"""Повтор cron-задачи при временном сбое Finam API.

Вечерние отчёты (19:00) и журнал сделок (19:05) идут в одно время с часовым
анализом и прогоном стопов: при 503/таймауте Finam разовый запуск падал, cron
выбрасывал stderr («No MTA installed»), а CSV/отчёт оставались от прошлого дня
и срабатывал алерт TradeJournalStale. Здесь задача целиком повторяется после
паузы: файлы результатов пишутся только при успехе.
"""
from __future__ import annotations

import sys
import time
from collections.abc import Callable
from typing import TypeVar

from finam_client import FinamError

T = TypeVar("T")


def run_with_retries(
    fn: Callable[[], T],
    *,
    attempts: int = 3,
    delay: float = 60.0,
    label: str = "",
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Выполнить fn; при FinamError — пауза delay и повтор, всего attempts попыток."""
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except FinamError as exc:
            if attempt >= attempts:
                raise
            prefix = f"{label}: " if label else ""
            print(
                f"{prefix}попытка {attempt}/{attempts} не удалась ({exc}); "
                f"повтор через {delay:.0f} с",
                file=sys.stderr,
                flush=True,
            )
            sleep(delay)
    raise AssertionError("недостижимо")  # pragma: no cover
