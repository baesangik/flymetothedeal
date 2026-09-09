# legacy — 구 fli/Google Flights 수집기

이 디렉터리는 항공사 직접 수집으로 전환하기 전에 쓰던 fli(`flights==0.9.0`,
Google Flights) 기반 수집기와 그 테스트·픽스처를 그대로 보관한 것이다.

**유지보수하지 않는다.** 참고용으로만 둔다.

- `pytest` 수집 대상이 아니다(`pyproject.toml`의 `testpaths` / `norecursedirs`).
- `flights` 패키지가 더 이상 의존성에 없고(`pyproject.toml`), 여기 코드는
  `from ftd import collect` 등 이동 전 경로를 그대로 참조하므로 현재 트리에서는
  그대로 실행되지 않는다.
- 현재 수집기는 `ftd/adapter.py`, `ftd/jinair_adapter.py`, `ftd/runner.py`다.

## 내용물

| 경로 | 역할(당시) |
|---|---|
| `ftd/collect.py` | fli를 직접 호출하던 유일한 수집 모듈 |
| `ftd/fli_patch.py` | fli 0.9.0 Airport enum alias 충돌 교정. import 시점 자기검증 |
| `ftd/pairs.py` | 수집 대상 노선(편도 양방향 86쌍) |
| `bin/daily.sh` | cron 진입점 |
| `tests/test_acceptance.py` | fli 인수 테스트 |
| `tests/test_parser.py` | fli 응답 파서 테스트 |
| `tests/test_run.py` | 수집 러너 테스트 |
| `tests/fixtures/raw/*.txt` | 당시 캡처한 Google Flights 실응답 36개 |
