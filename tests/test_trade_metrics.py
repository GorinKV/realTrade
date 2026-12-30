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


def test_protection_counts_full_partial_and_none():
    positions = [
        {"symbol": "SBER@MISX", "quantity": "10"},   # стоп на всю позицию
        {"symbol": "GAZP@MISX", "quantity": "5"},    # стоп только на 2 из 5
        {"symbol": "LKOH@MISX", "quantity": "-2"},   # шорт, стоп на всю позицию
        {"symbol": "MTSS@MISX", "quantity": "0"},    # закрытая позиция — не считаем
    ]
    orders = [
        {"sltp_order": {"symbol": "SBER@MISX", "quantity_sl": "10"}},
        # у SLTP площадка может быть не указана: SBER и SBER@MISX — одна бумага
        {"sltp_order": {"symbol": "GAZP", "quantity_sl": "2"}},
        {"sltp_order": {"symbol": "LKOH@MISX", "quantity_sl": "2", "quantity_tp": "2"}},
        # только тейк-профит: защитой не считается
        {"sltp_order": {"symbol": "MTSS@MISX", "quantity_sl": "0", "tp_price": "300"}},
    ]
    assert trade_metrics.protection_counts(positions, orders) == {
        "protected": 2,
        "partial": 1,
        "unprotected": 1,
    }


def test_protection_counts_without_orders_marks_all_unprotected():
    positions = [{"symbol": "SBER@MISX", "quantity": "3"}]
    assert trade_metrics.protection_counts(positions, []) == {
        "protected": 0,
        "partial": 0,
        "unprotected": 1,
    }


def test_service_health_uses_heartbeat_and_report_age(monkeypatch, tmp_path):
    import os
    import time

    futures_hb = tmp_path / "control_positions_futures.heartbeat"
    stocks_hb = tmp_path / "control_positions_stocks.heartbeat"
    futures_hb.write_text("{}", encoding="utf-8")
    stocks_hb.write_text("{}", encoding="utf-8")
    density_state = tmp_path / "density_state.json"
    density_state.write_text("{}", encoding="utf-8")
    report = tmp_path / "analysis_latest.md"
    report.write_text("отчёт", encoding="utf-8")
    old = time.time() - 3 * 3600
    os.utime(report, (old, old))

    monkeypatch.setattr(trade_metrics, "CONTROL_HEARTBEAT_FUTURES", futures_hb)
    monkeypatch.setattr(trade_metrics, "CONTROL_HEARTBEAT_STOCKS", stocks_hb)
    monkeypatch.setattr(trade_metrics, "STOPS_FUTURES_MAX_AGE", 5 * 60)
    monkeypatch.setattr(trade_metrics, "STOPS_STOCKS_MAX_AGE", 45 * 60)
    monkeypatch.setattr(trade_metrics, "ANALYSIS_DIR", tmp_path)
    monkeypatch.setattr(trade_metrics, "DENSITY_STATE_FILE", density_state)

    m = trade_metrics.Metrics()
    trade_metrics.collect_service_health(m)
    text = m.text()
    assert 'trade_service_up{mythos="veles",service="trading",component="stops_futures"} 1' in text
    assert 'trade_service_up{mythos="veles",service="trading",component="stops_stocks"} 1' in text
    assert 'trade_service_up{mythos="veles",service="trading",component="analysis"} 0' in text
    assert 'trade_service_up{mythos="veles",service="trading",component="density_autotrade"} 1' in text

    # упал минутный фьючерсный cron — акционный heartbeat свежий, но
    # stops_futures обязан погаснуть, а stops_stocks остаться живым
    futures_hb.unlink()
    m = trade_metrics.Metrics()
    trade_metrics.collect_service_health(m)
    text = m.text()
    assert 'trade_service_up{mythos="veles",service="trading",component="stops_futures"} 0' in text
    assert 'trade_service_up{mythos="veles",service="trading",component="stops_stocks"} 1' in text

    # старый акционный heartbeat (старше 45 минут) — stocks гаснет
    futures_hb.write_text("{}", encoding="utf-8")
    old = time.time() - 50 * 60
    os.utime(stocks_hb, (old, old))
    m = trade_metrics.Metrics()
    trade_metrics.collect_service_health(m)
    text = m.text()
    assert 'trade_service_up{mythos="veles",service="trading",component="stops_futures"} 1' in text
    assert 'trade_service_up{mythos="veles",service="trading",component="stops_stocks"} 0' in text

    # порог: акционный heartbeat 40 минут назад ещё жив, фьючерсный 6 минут — уже нет
    fresh = time.time() - 40 * 60
    os.utime(stocks_hb, (fresh, fresh))
    late = time.time() - 6 * 60
    os.utime(futures_hb, (late, late))
    m = trade_metrics.Metrics()
    trade_metrics.collect_service_health(m)
    text = m.text()
    assert 'trade_service_up{mythos="veles",service="trading",component="stops_stocks"} 1' in text
    assert 'trade_service_up{mythos="veles",service="trading",component="stops_futures"} 0' in text

    # density_autotrade перестал обновлять состояние — компонент гаснет
    density_state.unlink()
    m = trade_metrics.Metrics()
    trade_metrics.collect_service_health(m)
    assert 'trade_service_up{mythos="veles",service="trading",component="density_autotrade"} 0' in m.text()
