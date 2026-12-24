"""철도비 요금표와 환율. 요금표는 저장소의 실제 파일을, 환율은 저장한 실응답을 쓴다."""

from datetime import date
from itertools import combinations
from pathlib import Path

import pytest

from ftd import rail

RAW = Path(__file__).parent / "fixtures" / "raw"
TABLE = rail._table()


def test_every_city_pair_has_a_plausible_fare():
    first = min(TABLE["fares"], key=lambda step: step["since"])
    pairs = {frozenset(key.split("-")) for key in first["pairs"]}
    assert pairs == {frozenset(pair) for pair in combinations(TABLE["cities"], 2)}
    assert len(pairs) == len(first["pairs"])   # 같은 짝을 방향만 바꿔 두 번 적지 않는다
    for step in TABLE["fares"]:
        for key, (yen, minutes, kind) in step["pairs"].items():
            assert frozenset(key.split("-")) in pairs
            assert 200 <= yen <= 60_000 and 10 <= minutes <= 24 * 60, key
            assert kind in rail.KINDS, key


def test_islands_are_cut_off_and_same_city_is_free():
    links = rail.links(["NRT", "HND", "KIX", "OKA", "ISG", "SHI"], date(2026, 12, 25))
    assert set(links) == {(a, b) for a in ("NRT", "HND", "KIX") for b in ("NRT", "HND", "KIX")
                          if a != b}
    assert links["NRT", "HND"] == rail.Link(0, 0, None)
    assert links["NRT", "KIX"] == links["KIX", "HND"]


def test_announced_raise_applies_from_its_day():
    """JR도카이·JR서일본이 발표한 도쿄-신오사카 노조미: 2027-07-01 구매분부터 15,420엔."""
    def fare(day):
        return rail.links(["HND", "KIX"], day)["HND", "KIX"].yen
    assert (fare(date(2027, 6, 30)), fare(date(2027, 7, 1))) == (14_720, 15_420)


def test_rate_reads_the_saved_response_and_rejects_nonsense():
    text = (RAW / "fx_jpykrw_20261224.json").read_text(encoding="utf-8")
    rate = rail.parse_rate(text)
    assert rate == rail.Rate(8.2416, "2026-12-24")
    assert rail.Link(14_720, 150, "신칸센").won(rate.krw_per_jpy) == 121_300
    for broken in (text.replace("8.2416", "824.16"), text.replace("KRW", "USD"), "{}"):
        with pytest.raises(ValueError):
            rail.parse_rate(broken)
