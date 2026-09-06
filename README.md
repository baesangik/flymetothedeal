# flymetothedeal — Step 1 수집기

한일 편도 항공권 가격을 매일 수집한다. Step 2(다구간 동선)는 아직 만들지 않는다.

## 구성

| 파일 | 역할 |
|---|---|
| `ftd/fli_patch.py` | fli 0.9.0의 Airport enum alias 충돌 교정. **fli 내부를 건드리는 유일한 곳.** import 시점 자기검증, 실패시 죽는다 |
| `ftd/pairs.py` | 수집 대상 노선 (편도 양방향 86쌍) |
| `ftd/db.py` | SQLite. flock 단일 writer, 미완 capture ABANDONED 마감 |
| `ftd/collect.py` | 수집기. **fli를 호출하는 유일한 모듈** |
| `schema.sql` | DDL. `price_obs` append-only는 트리거로 강제 |
| `bin/daily.sh` | cron 진입점 |

## 실행

```bash
.venv/bin/python -m ftd.collect
```

옵션: `--spacing` 요청 간격(초, 기본 5), `--limit N` 앞 N쌍만, `-v` 디버그.

## 왜 이렇게 되어 있나

**fli의 Airport enum은 48개 코드를 잃는다.** `Enum("Airport", AIRPORT_NAMES)`는
값(공항 이름)이 겹치면 두 번째를 alias로 접는다. 한일 노선에서는 `OKA`(오키나와
나하)가 `NAH`(인도네시아 Tahuna 나하)로 접혀서 두 가지가 터진다:

1. 디코드시 `_AIRPORT_BY_CODE`에 OKA가 없어 **그 행이 조용히 드롭**된다
   (106개 노선 스윕에서 426행).
2. `Airport.OKA`가 예외 없이 `Airport.NAH`를 돌려줘서 **와이어에 `"NAH"`가
   실린다** — 오키나와를 요청하고 인도네시아를 조회한다.

2번이 더 위험하다. 그래서 `capture.req_origin`과 `capture.wire_origin`을
따로 기록하고 매 capture마다 대조한다. 다르면 죽는다.

**가격 파싱을 `SearchDates.search()`에 맡기지 않는다.** 그 함수는 가격 없는
날짜를 버린다. 우리는 NULL로 남겨야 하므로 원본 응답을 직접 디코드한다.

**horizon 60일 고정.** fli는 61일을 넘기면 요청을 병렬로 쪼개서 capture와
원본 응답이 1:1로 안 맞는다.

## Rate limit (중요)

fli 내부 리미터는 10 req/s를 허용하지만 **그 속도로 지속 호출하면 Google이
429로 막는다** (실측). 5초 간격 30회는 멀쩡했고, 전속력 550회는 차단됐다.
차단은 `Retry-After` 없이 HTML 페이지로 온다. 기본 `--spacing 5`를 낮추지 마라.
연속 429가 3회 쌓이면 그날 수집을 포기한다.

## 테스트

```bash
.venv/bin/python -m pytest tests/ -q
```

`tests/fixtures/raw/`의 실제 응답 36개만 쓴다. 목 데이터 없음.
네트워크가 필요한 테스트는 `FTD_LIVE=1`로 켠다.
