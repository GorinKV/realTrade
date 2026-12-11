"""Тесты выбора фьючерса MIX для блока фьючерсов в часовом отчёте."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import generate_analysis_report as report

UTC = ZoneInfo("UTC")


def _ts(days_ago: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S") + "Z"


class FakeClient:
    def __init__(self, quotes: dict[str, dict]):
        self.quotes = quotes

    def quote(self, symbol: str) -> dict:
        if symbol not in self.quotes:
            raise RuntimeError("no data")
        return self.quotes[symbol]


def _quote(last: float, ts: str) -> dict:
    return {"last": {"value": str(last)}, "timestamp": ts}


def test_mix_label_maps_month_and_year():
    assert report.mix_label("MXZ6@RTSX") == "MIX-12.26"
    assert report.mix_label("MXH7@RTSX") == "MIX-03.27"
    assert report.mix_label("MXM7@RTSX") == "MIX-06.27"
    assert report.mix_label("MIX@RTSX") == "MIX"


def test_front_mix_takes_fresh_front_contract():
    client = FakeClient({"MXZ6@RTSX": _quote(224050.0, _ts(0))})
    assert report.front_mix_contract(client) == "MXZ6@RTSX"


def test_front_mix_rolls_to_next_when_front_is_stale():
    client = FakeClient({
        "MXZ6@RTSX": _quote(225800.0, _ts(30)),
        "MXH7@RTSX": _quote(230675.0, _ts(0)),
    })
    assert report.front_mix_contract(client) == "MXH7@RTSX"


def test_front_mix_none_without_data():
    assert report.front_mix_contract(FakeClient({})) is None
