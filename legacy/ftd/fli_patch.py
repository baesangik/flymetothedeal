"""fli 0.9.0의 Airport enum alias 충돌을 교정한다.

배경
----
``fli/models/airport.py``는 ``Airport = Enum("Airport", AIRPORT_NAMES)``로
enum을 만든다. dict의 **값**(공항 이름)이 겹치면 Python Enum은 두 번째
멤버를 alias로 접는다. ``AIRPORT_NAMES``에 이름이 중복되는 그룹이 44개
있어서 48개 IATA 코드가 canonical 멤버를 갖지 못한다.

실측된 실패 모드 2가지 (fli 0.9.0):

1. 디코드: ``_AIRPORT_BY_CODE``는 ``{m.name: m for m in Airport}``라서
   고아 코드가 빠진다 -> ``_parse_airport`` KeyError -> ``parse_flight_row``가
   **그 행 전체를 조용히 드롭**한다(logger.debug만 남음).
   ICN↔JP 106개 노선 스윕에서 OKA 때문에 426행이 드롭됐다.

2. 요청: ``Airport.OKA``가 예외 없이 ``Airport.NAH``를 돌려준다.
   직렬화는 ``.name`` 기준이므로 와이어에 ``"NAH"``가 실린다.
   즉 오키나와 나하를 요청하면 **인도네시아 Tahuna 나하를 조회**한다.
   조용히 틀린 값이 DB에 들어가므로 1번보다 위험하다.

교정
----
고아 코드를 런타임에 계산해서(특수분기 없음) 값을 유일화한 뒤
(``"<name> (<CODE>)"``) 진짜 Airport 멤버로 등록한다. alias가 클래스
어트리뷰트로도 박혀 있어 ``_member_map_``만 고치면 ``Airport.OKA``
속성 접근이 여전히 NAH를 주므로 ``type.__setattr__``까지 덮어쓴다.

기존 7,835개 canonical 멤버의 name/value는 건드리지 않는다.
``.value``가 바뀌는 것은 새로 등록되는 48개뿐이고, 수집기 경로는
``.value``를 소비하지 않는다(``.value`` 접근은 fli의 CLI/검색 헬퍼에만 존재).

이 모듈은 **fli를 건드리는 유일한 곳**이다. 실패하면 import가 죽는다.
"""

from __future__ import annotations

import importlib.metadata as _md

#: 이 패치가 검증된 유일한 버전. 내부 자료구조에 의존하므로 핀을 고정한다.
PINNED_VERSION = "0.9.0"


class FliPatchError(RuntimeError):
    """패치 또는 자기검증 실패. 복구하지 않고 즉시 죽는다."""


def _check_version() -> str:
    try:
        found = _md.version("flights")
    except _md.PackageNotFoundError as e:  # pragma: no cover
        raise FliPatchError("flights 패키지를 찾을 수 없다") from e
    if found != PINNED_VERSION:
        raise FliPatchError(
            f"flights=={found} 이지만 이 패치는 {PINNED_VERSION} 전용이다. "
            "버전을 올렸다면 fli_patch.py의 가정을 다시 실측 검증해라."
        )
    return found


def _orphan_codes(airport_cls, names: dict[str, str]) -> list[str]:
    """canonical 멤버가 없는 코드를 런타임 계산한다. 하드코딩 없음."""
    canonical = {m.name for m in airport_cls}
    return [code for code in names if code not in canonical]


def _register(airport_cls, code: str, value: str):
    """진짜 Airport 멤버를 만들어 alias를 덮어쓴다."""
    member = object.__new__(airport_cls)
    member._name_ = code
    member._value_ = value
    airport_cls._member_map_[code] = member
    airport_cls._value2member_map_.setdefault(value, member)
    if code not in airport_cls._member_names_:
        airport_cls._member_names_.append(code)
    # alias는 클래스 어트리뷰트로도 존재한다. EnumType.__setattr__이
    # 재할당을 막으므로 type.__setattr__로 우회한다.
    type.__setattr__(airport_cls, code, member)
    return member


def _self_verify(airport_cls, names: dict[str, str], registered: list[str]) -> None:
    """패치 후 불변식 검증. 하나라도 깨지면 import를 죽인다."""
    # 1. 고아가 남지 않았다
    remaining = _orphan_codes(airport_cls, names)
    if remaining:
        raise FliPatchError(f"패치 후에도 고아 코드가 남았다: {remaining[:10]}")

    # 2. 모든 코드가 subscript / 속성 양쪽에서 자기 자신으로 해석된다
    #    (alias 치환 탐지 — hasattr()로는 못 잡는다)
    for code in names:
        by_item = airport_cls[code]
        if by_item.name != code:
            raise FliPatchError(f"Airport[{code!r}].name == {by_item.name!r} (alias 치환)")
        by_attr = getattr(airport_cls, code)
        if by_attr.name != code:
            raise FliPatchError(f"Airport.{code}.name == {by_attr.name!r} (alias 치환)")
        if by_attr is not by_item:
            raise FliPatchError(f"{code}: subscript와 속성 접근이 다른 멤버를 준다")

    # 3. 디코더 lookup이 전 코드를 덮는다
    from fli.search import _decoders as dec

    missing = sorted(set(names) - set(dec._AIRPORT_BY_CODE))
    if missing:
        raise FliPatchError(f"_AIRPORT_BY_CODE에 빠진 코드: {missing[:10]}")

    # 4. 회귀: 새로 등록한 멤버가 기존 canonical 멤버를 밀어내지 않았다
    for code in registered:
        collided = [c for c, n in names.items() if n == names[code] and c != code]
        for other in collided:
            if airport_cls[other].name != other:
                raise FliPatchError(f"{code} 등록이 {other}를 파괴했다")

    # 5. isinstance — pydantic 필드 검증이 여기 의존한다
    from fli.models import Airport as _A

    for code in registered[:5]:
        if not isinstance(airport_cls[code], _A):
            raise FliPatchError(f"{code}가 Airport 인스턴스가 아니다")


def _apply() -> dict:
    version = _check_version()

    import fli.models.airport as _ap

    airport_cls = _ap.Airport
    names = _ap.AIRPORT_NAMES

    orphans = _orphan_codes(airport_cls, names)
    for code in orphans:
        # 값 유일화: 원래 이름에 코드를 덧붙여 alias 충돌을 제거한다.
        _register(airport_cls, code, f"{names[code]} ({code})")

    # _AIRPORT_BY_CODE가 패치 전에 만들어졌을 수 있으므로 강제로 다시 채운다.
    from fli.search import _decoders as dec

    dec._AIRPORT_BY_CODE.update({m.name: m for m in airport_cls})

    _self_verify(airport_cls, names, orphans)
    return {"fli_version": version, "registered": sorted(orphans), "total": len(list(airport_cls))}


#: 패치 결과 요약. import 성공 = 패치와 자기검증 모두 통과.
PATCH_INFO = _apply()
FLI_VERSION = PATCH_INFO["fli_version"]
REGISTERED_CODES = PATCH_INFO["registered"]


def verify_codes(codes) -> None:
    """주어진 IATA 코드들이 alias 치환 없이 해석되는지 검증한다.

    PAIRS 검증용. ``hasattr(Airport, code)``는 alias도 통과시키므로
    반드시 ``.name`` 동치까지 확인해야 한다.
    """
    from fli.models import Airport

    from fli.search import _decoders as dec

    bad = []
    for code in sorted(set(codes)):
        try:
            member = Airport[code]
        except KeyError:
            bad.append(f"{code}: enum에 없음")
            continue
        if member.name != code:
            bad.append(f"{code}: alias -> {member.name}")
        if code not in dec._AIRPORT_BY_CODE:
            bad.append(f"{code}: _AIRPORT_BY_CODE에 없음 (디코드시 행 드롭)")
    if bad:
        raise FliPatchError("공항 코드 검증 실패:\n  " + "\n  ".join(bad))
