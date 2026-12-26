"""어댑터 경계 계약 테스트. 응답 본문이 필요 없는 것만 여기 있다."""

from __future__ import annotations

import pytest

from ftd.adapter import (
    NoFareError,
    NonIntegerAmountError,
    NoServiceError,
    ParseError,
    PriceObs,
    RawCapture,
    Route,
    RouteConfigError,
    ZeroAmountError,
    load_route_policy,
)


def _obs(**over) -> PriceObs:
    base = dict(carrier="LJ", origin="ICN", destination="KIX", travel_date="2026-10-01",
                trip_type="OW", point_of_sale="KOR", currency="KRW",
                price_kind="calendar", amount=76500)
    base.update(over)
    return PriceObs(**base)


# --- amount ------------------------------------------------------------------


def test_amount_must_be_integer():
    """통화 최소 단위 정수만 받는다. 소수부가 있으면 파싱 실패로 본다."""
    with pytest.raises(NonIntegerAmountError):
        _obs(amount=76500.5)


def test_integral_float_is_folded_to_int():
    """JSON에서 76500.0으로 들어와도 int로 접는다. float로 남기지 않는다."""
    row = _obs(amount=76500.0)
    assert row.amount == 76500 and isinstance(row.amount, int)


def test_zero_amount_raises():
    """amount=0은 파싱 실패다. 미판매는 None."""
    with pytest.raises(ZeroAmountError):
        _obs(amount=0)


def test_negative_amount_raises():
    with pytest.raises(ParseError):
        _obs(amount=-1)


def test_none_amount_is_fine():
    assert _obs(amount=None).amount is None


# --- 도메인 ------------------------------------------------------------------


@pytest.mark.parametrize("field,value", [
    ("trip_type", "RT"),          # 요청 종류지 행 종류가 아니다
    ("price_kind", "guess"),
    ("currency", "KRWX"),
])
def test_rejects_out_of_domain_values(field, value):
    with pytest.raises(ValueError):
        _obs(**{field: value})


def test_round_trip_availability_rows_need_pair_date():
    with pytest.raises(ValueError):
        _obs(trip_type="RT_OUT", price_kind="availability", amount=111900)


def test_round_trip_calendar_component_does_not_need_pair_date():
    row = _obs(trip_type="RT_OUT", amount=111900)
    assert row.pair_date is None and row.itinerary_key is None


def test_oneway_rows_reject_pair_date():
    with pytest.raises(ValueError):
        _obs(pair_date="2026-10-08")


def test_capture_needs_status_or_transport_error():
    with pytest.raises(ValueError):
        RawCapture(carrier="LJ", endpoint="fare_calendar",
                   captured_at="2026-09-09T00:00:00Z",
                   request_url="https://example.invalid", req_origin="ICN",
                   req_destination="KIX", req_trip_type="OW", req_pos="KOR",
                   req_currency="KRW", req_date_from="2026-10-01",
                   req_date_to="2026-11-01", parser_version="v1")


# --- 중앙 노선 문서 ----------------------------------------------------------


def test_repository_policy_excludes_jeju_departures_for_jeju_air():
    policy = load_route_policy("7C")

    assert policy.excludes(Route("7C", "CJU", "KIX"))
    assert not policy.excludes(Route("7C", "ICN", "KIX"))


@pytest.mark.parametrize("carrier", ["LJ", "7C", "TW", "ZE", "MM", "BX", "ZG", "RF"])
def test_repository_policy_has_every_collected_carrier(carrier):
    assert load_route_policy(carrier).carrier == carrier


def test_policy_apply_keeps_offered_order_and_drops_excluded(tmp_path):
    path = tmp_path / "routes.toml"
    path.write_text(
        'version = 2\n[carriers."7C"]\nexclude = ["ICN-NRT"]\nexclude_origins = ["CJU"]\n',
        encoding="utf-8",
    )
    offered = [Route("7C", o, d) for o, d in
               [("ICN", "KIX"), ("CJU", "KIX"), ("ICN", "NRT"), ("PUS", "FUK")]]

    kept = load_route_policy("7C", path).apply(offered)

    assert [(r.origin, r.destination) for r in kept] == [("ICN", "KIX"), ("PUS", "FUK")]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('version = 1\n[carriers.LJ]\n', "version"),
        ('version = 2\n[carriers.LJ]\nroutes = ["ICN-KIX"]\n', "만 쓸 수 있다"),
        ('version = 2\n[carriers.LJ]\nexclude = ["ICN-KIX", "ICN-KIX"]\n', "중복"),
        ('version = 2\n[carriers.LJ]\nexclude = ["ICNKIX"]\n', "IATA-IATA"),
        ('version = 2\n[carriers.LJ]\nexclude_origins = ["cju"]\n', "IATA 3자리"),
        ('version = 2\n[carriers.LJ]\n[carriers."7C"]\nexclude = [1]\n', "문자열 배열"),
    ],
)
def test_route_policy_is_fully_validated(tmp_path, body, message):
    path = tmp_path / "routes.toml"
    path.write_text(body, encoding="utf-8")

    with pytest.raises(RouteConfigError, match=message):
        load_route_policy("LJ", path)


def test_missing_carrier_policy_fails_closed(tmp_path):
    path = tmp_path / "routes.toml"
    path.write_text('version = 2\n[carriers.LJ]\n', encoding="utf-8")

    with pytest.raises(RouteConfigError, match="carriers.7C"):
        load_route_policy("7C", path)


# --- 0건의 세 가지 뜻 ---------------------------------------------------------


def test_no_service_is_not_a_parse_error_subclass():
    """섞이면 안 된다. NoService는 정상 관측, ParseError는 fail-closed."""
    assert not issubclass(NoServiceError, ParseError)
    assert not issubclass(ParseError, NoServiceError)


def test_no_fare_is_neither_no_service_nor_parse_error():
    assert not issubclass(NoFareError, NoServiceError)
    assert not issubclass(NoFareError, ParseError)
