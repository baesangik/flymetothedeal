"""파서 테스트. tests/fixtures/raw/ 의 실제 응답 36개만 쓴다.

목 데이터 금지(AGENTS.md 3번): 항공편을 지어내지 않는다.
관측된 적 없는 경로는 네트워크 게이트로 남기고 fixture를 확보한 뒤 켠다.
"""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path

import pytest

from ftd import collect, fli_patch  # noqa: F401

RAW = Path(__file__).parent / "fixtures" / "raw"
FIXTURES = sorted(glob.glob(str(RAW / "*.txt")))
ONEWAY_CAL = RAW / "t2_dates_oneway_001_200.txt"
ROUNDTRIP_CAL = RAW / "t2_dates_roundtrip_002_200.txt"


def _payload(path: Path):
    from fli.search._wire import parse_first_wrb_payload

    return parse_first_wrb_payload(path.read_text())


def test_fixtures_present():
    assert len(FIXTURES) == 36, f"fixture가 {len(FIXTURES)}개다 (36개여야 함)"


def test_parse_calendar_oneway_shape():
    rows = collect.parse_calendar(_payload(ONEWAY_CAL))
    assert len(rows) == 60
    for dep_date, price, currency in rows:
        assert len(dep_date) == 10 and dep_date[4] == "-"
        assert price is None or price > 0
        assert currency == "KRW"


def test_dep_date_comes_from_response_not_request():
    """dep_date는 응답값이어야 한다.

    이 fixture의 요청 범위는 2026-09-07..2026-11-05였다. 응답에 실린
    날짜 집합이 그대로 나와야 하고, 요청 시작일 하나로 뭉개지면 안 된다.
    """
    payload = _payload(ONEWAY_CAL)
    rows = collect.parse_calendar(payload)
    from_payload = [it[0] for it in payload[-1] if isinstance(it, list) and it]
    assert [r[0] for r in rows] == from_payload
    assert len({r[0] for r in rows}) == 60, "날짜가 중복되거나 뭉개졌다"
    assert rows[0][0] == "2026-09-07"
    assert rows[-1][0] == "2026-11-05"


def test_known_price_matches_earlier_spike():
    """스파이크에서 확정한 값과 일치해야 한다 (2026-09-20 = 112,400 KRW)."""
    rows = dict((d, p) for d, p, _ in collect.parse_calendar(_payload(ONEWAY_CAL)))
    assert rows["2026-09-20"] == 112400.0
    assert rows["2026-09-16"] == 77400.0
    assert rows["2026-09-22"] == 386492.0


def test_agrees_with_fli_searchdates_on_priced_rows():
    """우리 파서가 fli SearchDates와 가격 행에서 완전히 일치해야 한다.

    우리는 가격 없는 날짜도 남기므로 상위집합이다. 교집합은 정확히 같아야 한다.
    """
    from fli.search.dates import SearchDates

    payload = _payload(ONEWAY_CAL)
    ours = {d: p for d, p, _ in collect.parse_calendar(payload) if p is not None}

    # fli의 내부 파서를 같은 payload에 직접 적용한다 (네트워크 없이).
    theirs = {}
    for item in payload[-1]:
        price = SearchDates._SearchDates__parse_price(item)
        if price:
            theirs[item[0]] = price
    assert ours == theirs
    assert len(ours) == 60


def test_roundtrip_fixture_has_second_date():
    """왕복 응답은 item[1]에 복귀일이 있다. 편도는 null.

    편도 확정의 구조적 근거이자, 우리가 편도만 저장한다는 전제의 회귀 테스트.
    """
    ow = _payload(ONEWAY_CAL)[-1]
    rt = _payload(ROUNDTRIP_CAL)[-1]
    assert all(it[1] is None for it in ow if isinstance(it, list) and len(it) > 1)
    assert all(isinstance(it[1], str) for it in rt if isinstance(it, list) and len(it) > 1)
    # 같은 출발일에 대해 왕복가 > 편도가
    ow_p = {it[0]: it[2][0][1] for it in ow}
    rt_p = {it[0]: it[2][0][1] for it in rt}
    common = set(ow_p) & set(rt_p)
    assert common
    assert all(rt_p[d] > ow_p[d] for d in common)


def test_parse_calendar_rejects_bad_shape():
    """모양이 깨지면 조용히 빈 리스트를 주지 말고 raise 해야 한다."""
    with pytest.raises(collect.ParseFailure):
        collect.parse_calendar(None)
    with pytest.raises(collect.ParseFailure):
        collect.parse_calendar([1, 2, "not a list"])


def test_parse_calendar_empty_terminal_array_is_zero_rows():
    """빈 응답은 raise가 아니라 0행이다 (-> 호출부에서 EMPTY).

    항공편을 지어내는 게 아니라 빈 배열의 처리를 확인하는 것이다.
    """
    assert collect.parse_calendar([None, []]) == []


def test_wire_codes_extraction():
    for origin, dest in [("ICN", "FUK"), ("ICN", "OKA"), ("OKA", "ICN"), ("PUS", "KIX")]:
        filters = collect._build_filters(origin, dest, "2026-09-07", "2026-11-05")
        assert collect.wire_codes(filters) == (origin, dest)


def test_horizon_is_60_days_to_avoid_chunking():
    """61일 청킹을 피해야 한다. fli는 MAX_DAYS_PER_SEARCH=61에서 쪼갠다."""
    from fli.search.dates import SearchDates

    assert collect.HORIZON_DAYS == 60
    # from_date=D+1, to_date=D+60 -> 60일치. 청킹 임계 미만.
    assert 60 <= SearchDates.MAX_DAYS_PER_SEARCH


def test_locale_is_pinned_not_default():
    assert collect.CURRENCY == "KRW"
    assert collect.POS_COUNTRY == "KR"
    assert collect.POS_LANGUAGE == "en"
    from fli.search._urls import with_locale_params
    from fli.search.dates import SearchDates

    url = with_locale_params(SearchDates.BASE_URL, collect.CURRENCY,
                             collect.POS_LANGUAGE, collect.POS_COUNTRY)
    assert "curr=KRW" in url and "gl=KR" in url and "hl=en" in url


@pytest.mark.skipif(
    os.environ.get("FTD_LIVE") != "1",
    reason="가격 없는 날짜가 든 실제 응답을 아직 확보 못 했다. "
           "얇은 노선을 호출해 fixture를 딴 뒤 켠다. 목 데이터로 대체하지 않는다.",
)
def test_null_price_path_with_real_response(tmp_path):
    """운항이 드문 노선에서 가격 없는 날짜가 NULL로 남는지 확인."""
    res = collect.fetch_pair("ICN", "TAK", tmp_path)
    assert res.n_rows > 0
    assert res.n_priced <= res.n_rows
    if res.n_priced < res.n_rows:
        nulls = [r for r in res.rows if r["price"] is None]
        assert nulls
        assert all(r["dep_date"] for r in nulls)


def test_fetch_pair_success_path_with_real_response(monkeypatch, tmp_path):
    """fetch_pair 전체 경로를 실제 응답 본문으로 태운다.

    세션만 fixture 본문을 돌려주도록 바꾼다. 응답 자체는 Google에서
    받아 저장한 진짜 바이트다 (목 데이터 아님).
    """
    body = ONEWAY_CAL.read_text()

    class FakeResponse:
        status_code = 200
        text = body

    class FakeSession:
        def post(self, url, **kw):
            FakeSession.url = url
            FakeSession.data = kw.get("data")
            return FakeResponse()

    monkeypatch.setattr(collect, "_get_session", lambda: FakeSession())
    res = collect.fetch_pair("ICN", "FUK", tmp_path)

    assert res.status == "OK"
    assert res.n_rows == 60
    assert res.n_priced == 60
    assert res.n_dropped_airport == 0
    assert res.http_status == 200
    assert res.wire_origin == "ICN" and res.wire_dest == "FUK"

    # 원본이 저장됐다
    saved = Path(res.raw_path)
    assert saved.exists() and saved.read_text() == body
    assert res.raw_bytes == len(body)

    # 로케일이 URL에 박혔다
    assert "curr=KRW" in FakeSession.url and "gl=KR" in FakeSession.url

    # 저장될 행의 모양
    r = res.rows[0]
    assert r["origin"] == "ICN" and r["dest"] == "FUK"
    assert r["currency"] == "KRW" and r["pos_country"] == "KR"
    assert r["trip_type"] == "ONE_WAY"
    assert r["dep_date"] == "2026-09-07"          # 응답값
    assert {x["dep_date"] for x in res.rows} == {d for d, _, _ in
                                                 collect.parse_calendar(_payload(ONEWAY_CAL))}


def test_fetch_pair_429_raises_and_saves_raw(monkeypatch, tmp_path):
    """429는 RateLimited로 올라오고 본문은 그대로 저장된다."""
    class FakeResponse:
        status_code = 429
        text = "<html>rate limited</html>"

    class FakeSession:
        def post(self, url, **kw):
            return FakeResponse()

    monkeypatch.setattr(collect, "_get_session", lambda: FakeSession())
    with pytest.raises(collect.RateLimited) as ei:
        collect.fetch_pair("ICN", "FUK", tmp_path)

    res = ei.value.res
    assert res is not None
    assert res.http_status == 429
    assert res.wire_origin == "ICN"
    assert Path(res.raw_path).read_text() == "<html>rate limited</html>"
