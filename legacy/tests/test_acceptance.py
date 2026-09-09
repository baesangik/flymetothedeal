"""수용 테스트 4개.

1. f.req에 OKA가 실린다          (요청측 alias 치환 회귀)
2. 0행이 아니다                   (라이브 — 네트워크 필요)
3. OKA가 디코드된다               (응답측 행 드롭 회귀)
4. NAH 회귀                       (교정이 기존 공항을 파괴하지 않았다)
"""

from __future__ import annotations

import glob
import os
from pathlib import Path

import pytest

from ftd import fli_patch  # noqa: F401 — import 시점에 패치 + 자기검증
from ftd import collect

FIXTURES = sorted(glob.glob(str(Path(__file__).parent / "fixtures" / "raw" / "*.txt")))


# --- 1. f.req에 OKA -------------------------------------------------------

def test_1_freq_carries_oka():
    """ICN->OKA 요청이 와이어에 OKA로 실려야 한다.

    패치 전에는 Airport.OKA가 Airport.NAH(인도네시아)로 접혀서
    "NAH"가 실렸다. 조용히 다른 공항을 조회하는 버그.
    """
    filters = collect._build_filters("ICN", "OKA", "2026-09-07", "2026-11-05")
    wire_origin, wire_dest = collect.wire_codes(filters)
    assert wire_origin == "ICN"
    assert wire_dest == "OKA", f"와이어에 {wire_dest!r}가 실렸다 (alias 치환 회귀)"

    # 인코딩된 페이로드에도 OKA가 들어있고 NAH는 없어야 한다.
    import urllib.parse

    decoded = urllib.parse.unquote(filters.encode())
    # f.req는 JSON 문자열 안에 JSON을 넣으므로 따옴표가 이스케이프된다.
    assert '\\"OKA\\"' in decoded
    assert '\\"NAH\\"' not in decoded


def test_1b_fetch_pair_rejects_wire_mismatch(monkeypatch, tmp_path):
    """wire != req면 요청을 보내기 전에 raise 해야 한다."""
    monkeypatch.setattr(collect, "wire_codes", lambda f: ("ICN", "NAH"))
    with pytest.raises(collect.WireMismatchError):
        collect.fetch_pair("ICN", "OKA", tmp_path)


# --- 2. 0행이 아니다 (라이브) ---------------------------------------------

@pytest.mark.skipif(
    os.environ.get("FTD_LIVE") != "1",
    reason="네트워크 필요. FTD_LIVE=1 로 실행.",
)
def test_2_live_not_empty(tmp_path):
    """실제 호출이 행을 돌려줘야 한다. ICN-FUK은 매일 운항하는 노선이다."""
    res = collect.fetch_pair("ICN", "FUK", tmp_path)
    assert res.status == "OK", f"status={res.status} (0행)"
    assert res.n_rows > 0
    assert res.n_priced > 0, "가격이 하나도 없다"
    assert res.n_rows <= collect.HORIZON_DAYS + 1
    # dep_date는 응답값이어야 한다 — 요청 범위 안에 들어와야 정상
    assert all(r["dep_date"] for r in res.rows)
    assert res.wire_origin == "ICN" and res.wire_dest == "FUK"


# --- 3. OKA 디코드 --------------------------------------------------------

def _fixtures_with_oka():
    return [f for f in FIXTURES if "OKA" in Path(f).read_text()]


def test_3_oka_decodes_without_drop():
    """OKA가 든 실제 응답에서 OKA leg를 가진 행이 살아남아야 한다.

    패치 전에는 _AIRPORT_BY_CODE에 OKA가 없어서 _parse_airport가
    AttributeError를 냈고, parse_flight_row가 그 행을 통째로 드롭했다.
    """
    from fli.models import Airport
    from fli.search import _decoders as dec
    from fli.search._wire import parse_first_wrb_payload

    # 전제: 디코더 lookup에 OKA가 있다
    assert "OKA" in dec._AIRPORT_BY_CODE
    assert dec._AIRPORT_BY_CODE["OKA"] is Airport["OKA"]
    assert dec._AIRPORT_BY_CODE["OKA"].name == "OKA"

    files = _fixtures_with_oka()
    assert files, "OKA가 든 fixture가 없다 — 테스트가 무의미하다"

    oka_rows = dropped = 0
    for fn in files:
        payload = parse_first_wrb_payload(Path(fn).read_text())
        if payload is None:
            continue
        try:
            raw_rows = [it for i in (2, 3) if len(payload) > i
                        and isinstance(payload[i], list) for it in payload[i][0]]
        except (IndexError, TypeError):
            continue
        for row in raw_rows:
            try:
                parsed = dec.parse_flight_row(row)
            except (AttributeError, KeyError, ValueError, TypeError):
                dropped += 1
                continue
            if parsed is None:
                continue
            codes = {leg.departure_airport.name for leg in parsed.legs} | {
                leg.arrival_airport.name for leg in parsed.legs
            }
            if "OKA" in codes:
                oka_rows += 1

    assert oka_rows > 0, f"OKA leg를 가진 행이 하나도 파싱되지 않았다 (드롭 {dropped})"


def test_3b_dropped_airport_counter_wired():
    """n_dropped_airport 카나리가 실제로 드롭을 센다."""
    from fli.search import _decoders as dec

    with collect._DroppedAirportCounter() as counter:
        with pytest.raises(AttributeError):
            dec._parse_airport("ZZZ")   # 존재하지 않는 코드
    assert counter.dropped == 1


# --- 4. NAH 회귀 ----------------------------------------------------------

def test_4_nah_regression():
    """OKA 등록이 NAH를 파괴하지 않았다.

    NAH(인도네시아 Tahuna)와 OKA(오키나와 나하)는 원래 같은 이름
    "Naha Airport"를 공유해서 충돌했다. 교정 후 둘은 별개 멤버여야 하고,
    NAH의 name/value는 원래 그대로여야 한다.
    """
    from fli.models import Airport
    from fli.models.airport import AIRPORT_NAMES
    from fli.search import _decoders as dec

    assert Airport["NAH"].name == "NAH"
    assert Airport["NAH"].value == "Naha Airport", "NAH의 원래 value가 바뀌었다"
    assert Airport.NAH.name == "NAH"

    assert Airport["OKA"] is not Airport["NAH"]
    assert Airport.OKA is not Airport.NAH
    assert Airport["OKA"].name == "OKA"

    # 양쪽 다 디코더 lookup에 있어야 한다
    assert dec._AIRPORT_BY_CODE["NAH"].name == "NAH"
    assert dec._AIRPORT_BY_CODE["OKA"].name == "OKA"

    # NAH로 요청하면 NAH가 실린다 (반대 방향 오염 없음)
    filters = collect._build_filters("ICN", "NAH", "2026-09-07", "2026-11-05")
    assert collect.wire_codes(filters)[1] == "NAH"

    # 원본 이름 데이터는 건드리지 않았다
    assert AIRPORT_NAMES["NAH"] == "Naha Airport"
    assert AIRPORT_NAMES["OKA"] == "Naha Airport"


def test_4b_all_orphans_resolve_to_themselves():
    """48개 고아 코드 전부가 자기 자신으로 해석된다."""
    from fli.models import Airport
    from fli.search import _decoders as dec

    assert len(fli_patch.REGISTERED_CODES) == 48
    for code in fli_patch.REGISTERED_CODES:
        assert Airport[code].name == code
        assert getattr(Airport, code).name == code
        assert code in dec._AIRPORT_BY_CODE


def test_4c_verify_codes_catches_alias():
    """verify_codes가 alias 치환을 잡는다 (hasattr로는 못 잡는 것)."""
    fli_patch.verify_codes(["ICN", "FUK", "OKA", "NAH"])
    with pytest.raises(fli_patch.FliPatchError):
        fli_patch.verify_codes(["ZZZZ"])
