"""전체 어댑터 수집 진입점의 오케스트레이션만 검증한다."""

from __future__ import annotations

from ftd import collect_all
from ftd.eastarjet_adapter import EastarJetAdapter
from ftd.jejuair_adapter import JejuAirAdapter
from ftd.jinair_adapter import JinAirAdapter
from ftd.trinity_adapter import TrinityAirwaysAdapter


def test_registry_contains_current_adapters():
    assert collect_all.ADAPTERS == (
        collect_all.AdapterSpec("진에어", JinAirAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("제주항공", JejuAirAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("트리니티항공", TrinityAirwaysAdapter, "RT", "KOR"),
        collect_all.AdapterSpec("이스타항공", EastarJetAdapter, "RT", "KOR"),
    )


def test_every_adapter_reads_routes_without_starting_browser():
    expected_counts = {"LJ": 18, "7C": 27, "TW": 19, "ZE": 7}

    for adapter_type in (
        JinAirAdapter,
        JejuAirAdapter,
        TrinityAirwaysAdapter,
        EastarJetAdapter,
    ):
        adapter = adapter_type(profile_dir=None)
        routes = adapter.routes()
        assert len(routes) == expected_counts[adapter.carrier]
        assert {route.carrier for route in routes} == {adapter.carrier}

    assert all(route.origin != "CJU" for route in JejuAirAdapter(profile_dir=None).routes())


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

    def fake_collect(conn, adapter, *, trip_type, pos, spacing):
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
