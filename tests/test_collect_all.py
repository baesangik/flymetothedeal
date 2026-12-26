"""전체 어댑터 수집 진입점의 오케스트레이션만 검증한다."""

from __future__ import annotations

from datetime import datetime, timezone

from ftd import collect_all
from ftd.aerok_adapter import AeroKAdapter
from ftd.airbusan_adapter import AirBusanAdapter
from ftd.eastarjet_adapter import EastarJetAdapter
from ftd.jejuair_adapter import JejuAirAdapter
from ftd.jinair_adapter import JinAirAdapter
from ftd.peach_adapter import PeachAdapter
from ftd.trinity_adapter import TrinityAirwaysAdapter
from ftd.zipair_adapter import ZipairAdapter


def test_registry_contains_current_adapters():
    assert collect_all.ADAPTERS == (
        collect_all.AdapterSpec("진에어", JinAirAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("제주항공", JejuAirAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("트리니티항공", TrinityAirwaysAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("이스타항공", EastarJetAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("피치항공", PeachAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("에어부산", AirBusanAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("집에어", ZipairAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("에어로케이", AeroKAdapter, "RT", "KOR"),
    )


def test_run_all_continues_after_adapter_failure(tmp_path, monkeypatch):
    events = []

    class TestAdapter:
        carrier = "TEST"
        parser_version = "test-1"

        def __init__(self, name):
            self.name = name

        def __enter__(self):
            events.append(("enter", self.name))
            return self

        def __exit__(self, *exc):
            events.append(("exit", self.name))
            return False

    def fake_collect(conn, adapter, *, trip_type, pos, spacing, skip_observed_since):
        events.append(("collect", adapter.name, trip_type, pos, spacing))
        if adapter.name == "broken":
            raise RuntimeError("수집 실패")
        return {"rows": 7}

    monkeypatch.setattr(collect_all.runner, "collect", fake_collect)
    specs = (
        collect_all.AdapterSpec("고장", lambda: TestAdapter("broken"), "RT", "KOR"),
        collect_all.AdapterSpec("정상", lambda: TestAdapter("working"), "OW", "JPN"),
    )

    successes, failures = collect_all.run_all(
        db_path=tmp_path / "ftd.db",
        lock_path=tmp_path / "collect.lock",
        spacing=0,
        specs=specs,
    )

    assert successes == [("정상", {"rows": 7})]
    assert failures == [("고장", "RuntimeError: 수집 실패")]
    assert ("collect", "working", "OW", "JPN", 0) in events
    assert events.count(("exit", "broken")) == 1
    assert events.count(("exit", "working")) == 1


def test_carrier_option_limits_run_to_named_adapters(monkeypatch):
    seen = {}

    def fake_run_all(**kwargs):
        seen["names"] = [spec.name for spec in kwargs["specs"]]
        return [], []

    monkeypatch.setattr(collect_all, "run_all", fake_run_all)
    assert collect_all.main(["--carrier", "이스타항공"]) == 0
    assert seen["names"] == ["이스타항공"]


def test_catch_up_option_skips_routes_observed_since_kst_midnight(monkeypatch):
    seen = {}

    def fake_run_all(**kwargs):
        seen["since"] = kwargs["skip_observed_since"]
        return [], []

    monkeypatch.setattr(collect_all, "run_all", fake_run_all)
    monkeypatch.setattr(collect_all, "kst_midnight_utc", lambda: "2026-12-21T15:00:00Z")
    assert collect_all.main(["--catch-up"]) == 0
    assert seen["since"] == "2026-12-21T15:00:00Z"
    assert collect_all.main([]) == 0
    assert seen["since"] is None


def test_kst_midnight_utc_uses_the_korean_date():
    # 2026-12-21 19:06Z는 KST 12-22 04:06이다. 오늘 0시(KST)는 12-21 15:00Z.
    now = datetime(2026, 12, 21, 19, 6, tzinfo=timezone.utc)
    assert collect_all.kst_midnight_utc(now) == "2026-12-21T15:00:00Z"
