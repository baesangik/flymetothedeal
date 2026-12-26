"""등록된 항공사 어댑터를 한 번에 실행하는 수집 진입점."""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from ftd import db, runner
from ftd.adapter import CarrierAdapter
from ftd.aerok_adapter import AeroKAdapter
from ftd.airbusan_adapter import AirBusanAdapter
from ftd.eastarjet_adapter import EastarJetAdapter
from ftd.jejuair_adapter import JejuAirAdapter
from ftd.jinair_adapter import JinAirAdapter
from ftd.peach_adapter import PeachAdapter
from ftd.trinity_adapter import TrinityAirwaysAdapter
from ftd.zipair_adapter import ZipairAdapter

log = logging.getLogger("ftd.collect_all")


@dataclass(frozen=True)
class AdapterSpec:
    """어댑터 생성법과 그 어댑터가 지원하는 요청 축."""

    name: str
    factory: Callable[[], CarrierAdapter]
    trip_type: str
    pos: str


# 새 항공사 어댑터가 생기면 이 목록에 실행 설정 한 줄만 추가한다.
ADAPTERS = (
    AdapterSpec("진에어", JinAirAdapter, "RT", "KOR"),
    AdapterSpec("제주항공", JejuAirAdapter, "RT", "KOR"),
    AdapterSpec("트리니티항공", TrinityAirwaysAdapter, "RT", "KOR"),
    AdapterSpec("이스타항공", EastarJetAdapter, "RT", "KOR"),
    AdapterSpec("피치항공", PeachAdapter, "RT", "KOR"),
    AdapterSpec("에어부산", AirBusanAdapter, "RT", "KOR"),
    AdapterSpec("집에어", ZipairAdapter, "RT", "KOR"),
    AdapterSpec("에어로케이", AeroKAdapter, "RT", "KOR"),
)


def run_all(
    *,
    db_path: Path | str = db.DEFAULT_DB,
    lock_path: Path | str = db.DEFAULT_LOCK,
    spacing: float = runner.REQUEST_SPACING_S,
    specs: tuple[AdapterSpec, ...] = ADAPTERS,
    skip_observed_since: str | None = None,
) -> tuple[list[tuple[str, dict]], list[tuple[str, str]]]:
    """등록된 어댑터를 모두 실행한다.

    한 항공사의 fail-closed 오류는 기록한 뒤 다음 항공사로 넘어간다. 전체 실행은
    하나의 writer lock 안에 두고, 하나라도 실패하면 호출자가 비정상 종료하도록
    실패 목록을 돌려준다.
    """
    successes: list[tuple[str, dict]] = []
    failures: list[tuple[str, str]] = []
    with db.SingleWriterLock(Path(lock_path)):
        conn = db.connect(db_path)
        try:
            for spec in specs:
                log.info("[%s] 수집 시작", spec.name)
                try:
                    with spec.factory() as adapter:
                        summary = runner.collect(
                            conn,
                            adapter,
                            trip_type=spec.trip_type,
                            pos=spec.pos,
                            spacing=spacing,
                            skip_observed_since=skip_observed_since,
                        )
                except Exception as exc:
                    log.exception("[%s] 수집 실패", spec.name)
                    failures.append((spec.name, f"{type(exc).__name__}: {exc}"))
                    continue
                successes.append((spec.name, summary))
                log.info("[%s] 수집 완료: %s", spec.name, summary)
        finally:
            conn.close()
    return successes, failures


def kst_midnight_utc(now: datetime | None = None) -> str:
    """오늘(KST) 0시를 ``route_snapshot.observed_at``과 같은 UTC 형식으로."""
    kst = ZoneInfo("Asia/Seoul")
    today = (now or datetime.now(timezone.utc)).astimezone(kst).date()
    midnight = datetime.combine(today, time(0, 0), tzinfo=kst)
    return midnight.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="등록된 항공사 어댑터 전체 수집")
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB)
    parser.add_argument("--lock", type=Path, default=db.DEFAULT_LOCK)
    parser.add_argument("--spacing", type=float, default=runner.REQUEST_SPACING_S)
    parser.add_argument(
        "--carrier", action="append", choices=[spec.name for spec in ADAPTERS],
        help="이 항공사만 수집한다(여러 번 줄 수 있다). 없으면 전체.",
    )
    parser.add_argument(
        "--catch-up", action="store_true",
        help="보강 수집: 노선 조사는 새로 하고, 오늘(KST) 관측이 없는 노선만 수집한다.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    since = kst_midnight_utc() if args.catch_up else None
    successes, failures = run_all(
        db_path=args.db,
        lock_path=args.lock,
        spacing=args.spacing,
        specs=tuple(s for s in ADAPTERS if not args.carrier or s.name in args.carrier),
        skip_observed_since=since,
    )
    print(f"수집 성공 {len(successes)}개 / 실패 {len(failures)}개")
    for name, summary in successes:
        print(f"  OK   {name}: {summary}")
    for name, error in failures:
        print(f"  FAIL {name}: {error}")
    # 노선 하나의 실패는 항공사 전체를 죽이지 않지만(runner.collect가 노선
    # 단위로 잡아서 넘어간다), 조용히 묻히면 안 된다. exit code에도 반영한다.
    partial = [(name, s) for name, s in successes if s.get("failed")]
    for name, s in partial:
        print(f"  일부 실패 {name}: {s['failed']}개 노선 - {s['failed_routes']}")
    for name, s in successes:
        if s.get("routes_added"):
            print(f"  새 노선 {name}: {', '.join(s['routes_added'])}")
        if s.get("routes_removed"):
            print(f"  사라진 노선 {name}: {', '.join(s['routes_removed'])}")
    return 1 if failures or partial else 0


if __name__ == "__main__":
    raise SystemExit(main())
