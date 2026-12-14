"""Тесты экспортёра метрик Пантеона (без сети)."""
from __future__ import annotations

import trade_metrics


def test_fnum_understands_finam_wrappers():
    assert trade_metrics.fnum({"value": "12.5"}) == 12.5
    assert trade_metrics.fnum("3") == 3.0
    assert trade_metrics.fnum(None) == 0.0
    assert trade_metrics.fnum("bad") == 0.0


def test_text_has_one_help_and_type_per_metric():
    m = trade_metrics.Metrics()
    m.gauge("demo_metric", "демо", 1)
    m.gauge("demo_metric", "демо", 2, 'unit="atr"')
    text = m.text()
    assert text.count("# HELP demo_metric") == 1
    assert text.count("# TYPE demo_metric") == 1
    assert text.count("demo_metric{") == 2


def test_vectors_keep_labels():
    m = trade_metrics.Metrics()
    m.vector("demo_ages", "возраст", {"evening_report": 10, "journal": 20}, "task")
    text = m.text()
    assert 'task="evening_report"' in text
    assert 'task="journal"' in text
