"""수집 대상 노선.

초안 근거
---------
이전 스윕에서 ICN발 78개 + GMP/PUS/CJU발 20개, 총 106개 노선을 실제로
호출해서 결과 행 수를 확인했다. 여기 실린 쌍은 그 실측에서 유의미한
결과가 나온 노선을 기반으로 한다. ``ICN-OKA``는 스윕 당시 0행이었는데
alias 치환 버그로 인도네시아 NAH를 조회하고 있었기 때문이고,
fli_patch 적용 후 정상 조회되므로 포함한다.

정밀화 방법
-----------
쌍마다 60일 NON_STOP 캘린더를 1회 때려서 가격이 하나라도 있으면 직항
존재로 판정하는 프로브를 쓸 수 있다. 다만 그 프로브를 전속력으로 돌리다
Google에 429로 막힌 적이 있으므로 반드시 간격을 벌려서 돌려야 한다.
당장은 운항 없는 쌍이 ``status='EMPTY'``로 기록될 뿐 수집이 깨지지
않으므로, 며칠치 EMPTY 통계를 보고 쳐내는 편이 안전하고 싸다.

편도만 수집한다. 다구간 동선을 뽑으려면 양방향이 다 필요하므로
모든 쌍을 양방향으로 등록한다.
"""

from __future__ import annotations

#: ICN은 일본 전역과 직항이 있다.
_ICN_JP = [
    "NRT", "HND", "KIX", "ITM", "NGO", "FUK", "CTS", "OKA",
    "KOJ", "KMI", "KMJ", "NGS", "OIT", "HIJ", "MYJ", "TAK", "TKS",
    "OKJ", "YGJ", "KMQ", "TOY", "FSZ", "SDJ", "AOJ", "KIJ",
    "ISG", "MMY", "HKD",
]

#: 지방 공항은 취항지가 제한적이다.
_ROUTES: dict[str, list[str]] = {
    "ICN": _ICN_JP,
    "GMP": ["HND", "KIX", "NGO", "CTS"],
    "PUS": ["NRT", "HND", "KIX", "NGO", "CTS", "FUK"],
    "CJU": ["NRT", "HND", "KIX", "NGO", "FUK"],
}


def _build() -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for kr, jps in _ROUTES.items():
        for jp in jps:
            for pair in ((kr, jp), (jp, kr)):   # 편도 양방향
                if pair not in seen:
                    seen.add(pair)
                    out.append(pair)
    return out


#: 수집 대상. (origin, dest) 편도 쌍.
PAIRS: list[tuple[str, str]] = _build()


def iata_codes() -> set[str]:
    """PAIRS에 등장하는 모든 IATA 코드. import 시점 검증에 쓴다."""
    return {c for pair in PAIRS for c in pair}
