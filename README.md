# flymetothedeal

한일 항공권 가격을 매일 수집해서 쌓고, 쌓인 관측으로 다구간 최저가 동선을
조합한다. 수집은 항공사 사이트에서 직접 한다
(현재 진에어/제주항공/트리니티항공/이스타항공/피치항공/에어부산/집에어/에어로케이).

## 3층 구조

| 층 | 테이블 | 뜻 |
|---|---|---|
| 1 | `raw_capture` | 항공사 응답 **원본**(gzip BLOB) + 요청 URL/본문 + HTTP 상태 + 캡처 시각 + `parser_version` |
| 2 | `price_obs` | 정규화된 가격 행. append-only. `capture_id`로 원본 역참조 |
| 3 | `airport` / `route_snapshot` / `route_offer` / `fare_override` | 공항 마스터 / 운항 노선 관측 / 항공사 노선표 조사 / 뉴스레터 특가 수동 입력(soft delete) |

원본을 통째로 남기는 이유는 하나다. **파서를 고쳐도 재수집 없이 전체 재파싱할
수 있어야 한다.** 그래서 `raw_capture`는 불변이고, 재파싱은 원본을 고치는 게
아니라 `price_obs`에 새 `parser_version`으로 다시 쌓는 것이다.

## 파일

| 파일 | 역할 |
|---|---|
| `schema.sql` | DDL. append-only/불변을 트리거로, `amount>0`을 CHECK로 강제 |
| `routes.toml` | 수집 제외 정책(뺄 노선·출발지) |
| `ftd/db.py` | SQLite 접근. flock 단일 writer, 원본 gzip 저장/복원 |
| `ftd/adapter.py` | 제외 정책 로딩과 어댑터 경계 |
| `ftd/browser.py` | 어댑터 공용 실제(화면 표시) Chrome 세션, 봇 차단 감지, 페이지 안 요청 |
| `ftd/jinair_adapter.py` | 진에어 한국발 일본 왕복 달력 수집 |
| `ftd/jejuair_adapter.py` | 제주항공 메인 예약 UI의 왕복 달력 수집 |
| `ftd/trinity_adapter.py` | 트리니티항공 한국발 일본 왕복 달력 수집 |
| `ftd/eastarjet_adapter.py` | 이스타항공 예약 API의 왕복 달력 수집 |
| `ftd/runner.py` | 노선 조사·변화 기록, 노선 순회 수집·재파싱, 카나리아 |
| `ftd/itinerary.py` | 다구간·레전드 동선 조합. 순수함수 `search`와 DB 로더 `load_fares` |
| `ftd/trip.py` / `ftd/trip.toml` | 갈 곳을 고르면 드나들 공항과 순서까지 묶어 추천(시제품) |
| `ftd/flightcheck.py` | 추천한 여정의 편명·시각·가격을 구글에서 확인(fli) |
| `ftd/rail.py` / `ftd/rail.toml` | 다구간의 도시 사이 철도비 추정(정가표)과 엔 환율 |
| `ftd/collect_all.py` | 등록된 모든 항공사 어댑터를 순차 실행하는 진입점 |
| `ftd/web.py` / `ftd/web.html` | 저장된 최신 가격과 여정 조합을 읽기 전용으로 조회하는 FastAPI/화면 |
| `systemd/` | 매일 새벽 자동 수집 사용자 타이머, 수집 뒤 DB 전송 유닛 |
| `oracle/` | 공개 웹(fly.kyabe.me)의 오라클 유닛과 배포 스크립트 |

DB 파일은 `data/ftd.db`다.

`legacy/` 는 구 fli/Google Flights 수집기와 그 테스트·픽스처다. 참고용으로만
두고 유지보수하지 않으며, `pytest` 수집 대상이 아니다.

## 수집 대상 노선

수집할 때마다 각 항공사 예약 화면/API에서 지금 파는 한국→일본 왕복 노선을
읽는다(노선 조사). 수집 대상은 그 노선표에서 `routes.toml`의 제외 정책을 뺀
것이다. 새 취항지는 다음 실행부터 자동으로 수집되고, 사라진 노선은 빠진다.

| 항공사 | 노선 조사 출처 |
|---|---|
| 진에어 | 왕복 예약 카드 공항 레이어. 한국 출발지를 하나씩 고르고 도착 레이어의 일본 구획을 읽는다 |
| 제주항공 | 메인 예약 카드 공항 선택창. 출발지별 일본 탭의 활성·왕복 가능 도착지 |
| 트리니티 | 메인 화면 `AirportLayerUtil.init` 응답. 홈페이지 판매(HP)·경유 아님 노선 |
| 이스타 | 예약 API `departureRoute` / `arrivalRoute/{출발지}` |
| 피치 | 예약 첫 화면 `__PEACH_DATA__`의 `selectableAirports` |
| 에어부산 | 예약 API `bookingCity`의 `intBlockCity` |
| 집에어 | 예약 API `/v2/flights/routes`의 직항(한 구간) 노선 |
| 에어로케이 | 예약 API `/api/getalloanddpairs`의 양방향이 다 있는 노선 |

`routes.toml`(version 2)에는 뺄 것만 적는다.

```toml
[carriers."7C"]
exclude_origins = ["CJU"]     # 이 출발지 노선 전부 제외
exclude = ["ICN-KIX"]         # 노선 하나 제외
```

제주항공 CJU 출발 노선은 예약 UI에 보이지만 경유편이고 서울 직항보다 비싸
제외한다(2026-09-11 확인). 문서가 없거나 형식이 틀리면 fail-closed로 중단한다.

조사 결과는 실행마다 `route_offer` 테이블에 쌓인다(같은 `run_id`가 그날의
노선표, 제외한 노선은 `excluded=1`). 직전 조사와 비교한 새 노선·사라진 노선은
수집 summary의 `routes_added`/`routes_removed`와 실행 출력에 나온다. 조사에
실패하면 그 항공사는 중단하고 과거 조사로 폴백하지 않는다. 노선 수가 직전의
절반 밑으로 떨어지면 화면 구조 변화로 보고 `RouteOfferCanary`로 중단한다. 공항
이름과 국가는 같은 조사 응답에서만 채운다.

## 자연키

`price_obs`의 자연키는 8개다. 하나라도 빼면 서로 다른 가격이 같은 행으로
뭉개진다.

```
carrier, origin, destination, travel_date,
trip_type, point_of_sale, currency, price_kind
```

실측 근거:

* `KIX→ICN / RT / KOR` = 111,900원, `KIX→ICN / OW / JPN` = 149,200원
  → `trip_type`, `point_of_sale`이 없으면 뭉개진다
* 달력 표시 78,000원 vs 실제 조회 76,500원
  → `price_kind`(`calendar` / `availability`)가 없으면 뭉개진다

자연키는 UNIQUE가 아니다. 같은 키를 매일 관측해 쌓는 게 목적이다. 최신 값만
보려면 `price_obs_latest` 뷰를 쓴다. 화면과 여정 조합은 거기서 지금 안 파는 노선과
수집에서 뺀 노선을 거른 `price_obs_on_sale`을 읽는다.

`trip_type`은 `OW` / `RT_OUT` / `RT_IN` 3값이다. 진에어 왕복 달력은
방향별 구성가격을 독립된 약 180일 배열로 준다. 따라서 calendar
`RT_OUT`/`RT_IN`은 `pair_date` 없이 저장하고, 귀국일이 출국일보다
늦다는 조건으로 모든 왕복 조합을 만들 수 있다. 실제 여정에 종속되는
`availability`만 `itinerary_key`/`pair_date`로 묶는다.

## 진에어 왕복 어댑터

`JinAirAdapter` 의 현재 범위는 한국 POS/KRW의 한국→일본 왕복이다.
편도는 후순위로 둡다.

* 화면을 표시하는 시스템 Chrome과 `data/jinair-browser/` 지속 프로필만
  쓴다. 일반 Chrome을 먼저 시작하고 Playwright가 CDP로 연결한다. 헤드리스
  옵션은 없다(`ftd/browser.py`).
* 가격 JSON도 **그 페이지 안에서** `fetch`로 받는다. Playwright의
  `context.request`는 드라이버(Node)가 보내는 별개의 HTTP라서 쿠키만 같고
  TLS/헤더 지문은 Chrome이 아니다 — 정상 Chrome을 띄운 의미가 정작 가격
  요청에서 사라지므로 쓰지 않는다.
* CAPTCHA/Cloudflare 확인 화면이나 HTTP 403/429를 보면 우회·자동
  재시도 없이 `BotChallengeError`로 중단한다.
* 수집 노선은 공항 선택 레이어 조사에서 정한다. 같은 응답에서 공항 이름·국가도
  채운다.
* 노선 1개당 가격 요청은 두 번이다. 진에어 화면도 목적지를 선택하는 순간
  출국일 클릭 전에 두 응답을 모두 미리 받는다.

```text
{O}{D}/RT/KOR/KRW/totalamounts.json  -> RT_OUT 약 180일
{D}{O}/RT/KOR/KRW/totalamounts.json  -> RT_IN  약 180일
```

응답은 파는 날짜만 담는다(180일 창에 176~178개). 빠진 날은 버리지 않고
`amount=NULL` + `extras.absent_from_calendar=true` 행으로 남겨서 "그날은 안
판다"와 "우리가 못 받았다"를 구분한다. 요청 창은 하한이라 달력이 하루 더 멀리
오면(귀국 달력 실측) 그 날짜도 그대로 남긴다.

달력 월 이동이나 날짜 버튼 클릭에는 추가 가격 요청이 없다. 브라우저
브라우저 세션은 어댑터 인스턴스 하나를 닫지 않고 재사용해야 한다.
두 번째 `{D}{O}` URL은 별도의 역방향 왕복 검색이 아니다. 원래 `O→D` 왕복
예약에서 출국일을 고른 다음 귀국일 달력을 표시하는 데 쓰이는 응답이며,
화면은 미리 받은 배열을 재사용한다. 저장할 때만 실제 귀국 구간 방향인
`D→O / RT_IN`으로 정규화한다.
약 180일의 출국일×귀국일 조합을 미리 만들지도 않는다. 방향별 배열 두 개만
저장하므로 노선당 저장량은 제곱이 아니라 날짜 수에 비례하고, 실제 조합은
필요할 때 `오는 날 > 가는 날` 조건으로 만들 수 있다.

## 제주항공 왕복 어댑터

`JejuAirAdapter`도 한국 POS/KRW의 한국→일본 왕복 달력을 수집한다. 기본값은
화면 표시 시스템 Chrome과 `data/jejuair-browser/` 지속 프로필이다. 메인 왕복
예약 카드에서 출발지와 도착지를 실제로 클릭하고, 화면이 보낸
`searchlowestFareCalendar.json` 응답을 그대로 캡처한다. 브라우저 밖 요청은
사용하지 않는다.

가격 수집 대상은 예약 카드의 공항 선택창 조사에서 정하고 CJU 출발은 제외 정책으로
뺀다. 편도 전용(`onlyOneWay`) 도착지는 조사에서 제외한다.

달력 POST 한 번에는 O→D와 D→O가 함께 들어간다. 응답도 두 방향 행이 섞여
있으므로 각 행의 origin/destination으로 `RT_OUT`/`RT_IN`을 가른다. 표시 총액은
`fareAmount + taxesAndFeesAmount`이고, `lowestFareAmount`가 없으면서
`noFlights=false`면 마감, `noFlights=true`면 명시적 미운항이다.

요청 본문의 `searchStartDate`는 달력이 보여주는 첫 달의 1일이고, 응답은 그
달과 다음 달을 함께 준다(2026-09-10 ICN→KIX 실측: `2026-09-01` → 09-08..10-31,
`2026-11-01` → 11-01..12-31, `2027-01-01` → 01-01..02-28). 응답 범위와 관계없이
달력의 "다음 달" 버튼을 한 번씩 눌러 한 달 간격으로 요청한다. 각 요청은
응답 도착 후 사이트가 가격을 렌더링하고 `.lowfare-loading-overlay`를
제거할 때까지 다 기다린다.

capture의 `req_date_from`/`req_date_to`는 루프가 정한 값이 아니라 실제 POST
본문의 `searchStartDate`에서 만든다. 파서가 그 창을 응답과 대조하므로 fetch가
창을 잘못 상상해도 raw에 거짓 창이 박히지 않는다. 응답이 창 앞에 며칠 더
붙여 주면(실측: `2027-01-01` 응답에 `2026-12-31`) 앞 capture가 이미 덮은
날짜이므로 버린다.

사이트는 응답을 60분간 localStorage에 캐시하고 캐시가 있으면 요청 자체를
보내지 않는다. 프로필이 지속되므로 매 요청 전에 `lowfareCalendar_*` 키를 지운다.
`code:"0000"`인데 `data:{}`인 응답은 사이트 자체 주석대로 "조회 결과 없음"의
명시이므로 raw로 저장한 뒤 `NoServiceError`로 남긴다.

왕복 방향별 가격의 다구간 재사용도 실제 화면에서 확인했다. 같은 날짜/항공편의
부산→오사카 117,300원과 오사카→인천 355,200원이 왕복 구성가격과 다구간
구간가격에서 각각 같았고, 다구간 총액도 합계 472,500원이었다. 달력가는 후보
간선으로 보존하되 실제 구매가는 availability로 다시 확인한다.

## 이스타항공 왕복 어댑터

`EastarJetAdapter`는 화면 표시 Chrome 안에서 새 예약 사이트의 공식 API를
호출한다. 수집 대상은 출발/도착 공항 API 응답의 한국→일본 노선이다. 이름을 주지 않는 공항 응답에는 이름을 지어 넣지 않는다. 사이트가
"모든 공항"으로 취급하는 `SEL` 같은 광역 코드는 실제 공항 노선에서 제외한다.

달력 `POST /availability/v1/lowFareCalendar` 한 번은 O→D `OUT`과 D→O `IN`을
함께 준다. 화면은 `productClass` 끝 글자 `E`/`D`/`R`을 각각 특가/할인/일반
운임으로 표시한다(실제 국제선 응답의 IE/ID/IR). 날짜별 최저 등급 하나와
유류할증료·공항시설사용료를 포함한 1인 예상 총액이므로, 금액은 기존 calendar
행에 넣고 등급은 `extras.productClass`/`extras.fareCategory`에 보존한다.

가격이 없는 날짜는 응답 배열에서 빠져 `amount=NULL`로 채운다. 종료일을 월
중간으로 요청해도 서버가 같은 달 판매 종료일까지 더 주는 실측 사례가 있어,
요청 범위는 raw에 그대로 남기면서 실제로 받은 뒤쪽 날짜도 보존한다. 빈
`data=[]`만으로는 비운항과 매진을 구분할 수 없다. 이 경우 `NoFareError`로
분리해 원본만 보존하고 `price_obs`와 `route_snapshot`에는 아무것도 쓰지 않은 채
다음 수집을 계속한다.

## 피치항공 왕복 어댑터

`PeachAdapter`는 `GET /kr/flight_search/lowest_prices`를 방향별로 한 달씩
부른다. 응답에는 날짜, 운임, 잔여석만 있고 통화와 세금이 없다. 같은 URL도
한국발로 검색한 세션이면 원화, 일본발이면 엔화가 온다(2026-12-24 확인).
그래서 노선마다 한국발 왕복을 한 번 검색해 다음을 재고, 어긋나면 그 노선을
중단한다.

| 재는 것 | 기준 |
|---|---|
| 통화 | 세션의 `mainCurrencyCode`를 관측 통화로 쓴다. 검색한 날의 운임과 달력 운임이 2배 넘게 다르면 중단 |
| 세금 | 한국 출발은 원화 고정액, 일본 출발은 엔화 고정액. 원화는 항목마다 `엔 × 환율`을 100원 단위로 올린 값이어야 한다 |
| 발권 수수료 | Minimum 7,000원, 나머지 운임 0원 |

`amount`는 `운임 + 세금 + 발권 수수료`이고 셋을 `extras`의
`fareAmount`/`taxAmount`/`ticketingFee`에 남긴다. 달력은 그날 최저가의 운임
종류를 알려 주지 않는다. Minimum이 매진된 날은 수수료가 없는 Standard 운임이
오므로 `amount`가 실제보다 7,000원 높다. 표본 값은 전송되지 않는 `request_url`의
`#` 뒤에 남겨 재파싱에 쓴다. 새 일본 공항이 생기면 세금표에 없어서 그 노선만
실패하므로, 표본에 찍힌 항목을 `JPY_TAXES`에 엔화로 추가한다.

`isFullSeat: true`는 매진, 미운항, 판매 전을 구분하지 않는다. 한 달이 전부
그러면 `NoFareError`로 원본만 남긴다.

## 에어부산 왕복 어댑터

`AirBusanAdapter`는 예약 화면의 `POST /web/bookingApi/flightsAvail`을 당일 왕복으로
여행일마다 한 번 부른다(한 응답에 양방향). 국제선은 한 달치 최저가를 주는 API가
없다. 요청할 날은 `bookingCity`의 운항일 비트맵으로 줄이고, 마지막 운항일(2026-12-26
기준 2027-03-27)에서 끝낸다. 전체 16개 노선에 약 1,000건이 필요하다.

한 번 접속해 200번 부르면 그 뒤로는 빈 응답만 온다(2026-12-26 세 번 실행에서 확인).
그래서 한 실행은 198번에서 정상 종료하고, 하루 다섯 번(04시 정기, 06시 보강,
10·14·18시 `flymetothedeal-airbusan.timer`) 돌며 그날 아직 못 본 여행일만 잇는다.
하루에 다 못 채우면 오래 못 본 노선을 다음 날 먼저 묻는다. 남긴 노선 수는 실행 요약의
`deferred`이고 실패로 치지 않는다. 횟수가 남았는데 빈 응답이 오면 실패다.

```bash
cp systemd/flymetothedeal-airbusan.* ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now flymetothedeal-airbusan.timer
```

방향별 운임은 상대편 날짜나 편도 여부와 무관하게 같아서 `calendar` 행으로 남긴다.
`amount`는 `운임 + 세금 + 유류할증료`이고 `extras`의 `fareAmount`/`taxAmount`/
`fuelAmount`에 나눠 남긴다. 응답은 세금과 유류를 왕복 합계로만 주고 한쪽이 매진이면
0으로 준다. 그래서 노선마다 편도를 한 번 조회해 방향별로 가르고, 표본을 전송되지
않는 `request_url`의 `#` 뒤에 남긴다. 양방향이 다 팔리는 날의 합계가 표본과 다르면
그 노선을 중단한다. 최저가에는 위탁수하물이 없는 특가(`cls` A/F)도 들어간다.

## 집에어 왕복 어댑터

`ZipairAdapter`는 예약 화면의 `GET /v1/flights/calendar`를 방향마다 한 번 부른다
(180일치). 금액은 세금 포함 일반석 최저가이고 위탁수하물은 별도다. `"0"`은 매진이라
`NULL`로 남긴다. 일본발 원화는 엔화 운임을 환산한 값이라 환율에 따라 움직인다.

응답 시각은 UTC다. 나리타 08:55 출발은 전날 `23:55Z`로 오므로 `airport_time`으로 출발
공항 현지 날짜를 만든다. 날짜가 밀리면 전 행이 틀리므로 다음 중 하나라도 어긋나면 중단한다.

- 수집 전에 운항 정보 API에 현지 날짜로 물어, 받은 시각을 바꾼 날짜가 같은지 본다.
- 그날 첫 편과 마지막 편이 바꾼 뒤에도 같은 날이고, 출발이 새벽 0~5시가 아니어야 한다.

서버는 기간을 UTC 날짜로 자른다. 예약 화면은 월별로 물어서 나리타발 매월 1일 가격이
틀리게 나온다(2027-01-01: 화면은 매진, 실제 08:55편 230,129원). 어댑터는 하루 앞부터 한
번에 받으므로 이 날짜들은 화면과 다를 수 있다.

## 에어로케이 왕복 어댑터

`AeroKAdapter`는 예약 화면의 `POST /api/getbestfareinfo`를 노선마다 세 번 부른다. 한 번에
기준일 앞뒤 30일(61일치)씩 두 방향이 같이 온다. 금액은 세금과 유류할증료를 포함한 총액이다.
조회에는 사이트가 `/common/jwt_create`로 주는 비회원 토큰이 필요하고, 저장하는 원본에는 남기지 않는다.

- `-1.0`(운항 없음)과 `-2.0`(매진)은 `NULL`로 두고 `extras.noPrice`에 구분을 남긴다. 뜻은
  요일 패턴으로 추정한 것이다. 다른 음수가 오면 중단한다.
- 기간 안에 편이 없으면 HTTP 400 `Flight not found`가 온다. 잘못된 요청도 같은 응답이라
  `NoFareError`로 원본만 남긴다. 한 노선의 세 기간이 모두 이러면 요청이 깨진 것으로 보고 중단한다.
- 30일보다 길게 물으면 말없이 잘리므로 `WINDOW_DAYS`를 늘리지 않는다.

## amount는 정수

`amount`는 통화의 최소 단위 **정수**다(KRW/JPY는 원/엔 그대로). 부동소수점으로
두면 경로를 합산할 때 76500.00000001 같은 값이 생겨서 최저가 비교와
`GROUP BY amount`가 조용히 어긋난다. 소수부가 있는 값이 들어오면
`NonIntegerAmountError`다. 미판매는 `NULL`, 0은 파싱 실패다.

## 공항 마스터

`airport`는 **항공사 공항 목록 응답으로만 채운다**(`db.upsert_airports`).
공항 목록을 코드에 손으로 적지 않는다 — 일본만 공항이 97개고, 우리가 아는
만큼만 적으면 나머지는 `price_obs`의 FK에서 통째로 터진다. 응답에 없는
필드(`name`/`country`/`tz`)는 지어내지 않고 NULL로 둔다.

## 0건의 세 가지 뜻

행이 0건일 때 이유를 반드시 갈라야 한다. 섞으면 응답 구조가 바뀌었을 때
전 노선이 "운항 안 함"으로 조용히 기록되고 아무 에러도 안 난다 — fail-closed로
막으려던 바로 그 실패다.

| 상황 | 어댑터가 던지는 것 | 러너 |
|---|---|---|
| 항공사가 미운항을 **명시** | `NoServiceError` | `route_snapshot.is_operating=0`으로 기록하고 계속 |
| 판매 운임 없음만 확인되고 운항 여부는 불명 | `NoFareError` | raw를 보존하고, 전에 가격이 있던 날만 가격 없음으로 덮고 계속 |
| 그 외 전부(구조를 못 찾음 포함) | `ParseError` | 중단 |

정상 빈 응답이라는 근거도 없으면 `ParseError`다. 추가로 한 실행에서 미운항 판정 비율이
`MAX_NO_SERVICE_RATIO`(기본 20%, 최소 표본 5노선)를 넘으면 러너가
`NoServiceCanary`로 중단한다.

## 어댑터 경계

항공사별 테이블을 만들지 않는다. 항공사 고유 필드(fare basis, 기종, 세금 코드별
내역)는 `PriceObs.extras` JSON이나 원본 재조회로 해결한다.

```python
class CarrierAdapter(Protocol):
    carrier: str
    parser_version: str
    def routes(self) -> list[Route]: ...
    def fetch(self, o, d, trip_type, pos) -> list[RawCapture]: ...
    def parse(self, cap: RawCapture) -> list[PriceObs]: ...
```

`parse`는 **순수함수**다. 네트워크 접근 금지. `RawCapture.body`만 받아 행을
뱉는다. 그래서 저장된 실응답이 그대로 테스트 픽스처가 된다.

## 러너 순서

```
fetch  ->  raw 커밋  ->  parse  ->  rows 커밋
```

raw를 먼저 커밋해야 파서가 터져도 응답이 남는다. 남아 있으면
`runner.reparse()`로 재수집 없이 다시 파싱한다.

`adapter.offered_routes()`는 항공사 화면/API에서 노선표를 읽고,
`adapter.routes()`는 거기서 제외 정책을 뺀다. 조사·설정 오류는 그대로 중단하며
과거 capture로 폴백하지 않는다. 정상 전체 수집 summary에는
`routes_from: "discovered"`와 `offered`(조사한 노선 수)가 남고, 호출자가 노선을
직접 넘긴 테스트·수동 실행은 `routes_from: "caller"`로 구분된다.

## 하드 룰

* `price_obs`, `raw_capture`에 UPDATE/DELETE 금지 (트리거가 막는다)
* `parse` 결과 0건 → `NoServiceError`, `NoFareError`, `ParseError` 중 하나. 빈 리스트 반환 금지
* `amount`는 정수. `0` → 파싱 실패로 보고 예외. 미판매는 `NULL`
* 공항 목록을 하드코딩하지 않는다
* 테스트에 목 데이터 금지. 저장된 실응답만 쓴다
* 응답 구조를 추측하지 않는다. 모르면 캡처해서 확인한다

## 테스트

```bash
.venv/bin/python -m pytest tests/ -q
```

## 전체 수집 런처

`flymetothedeal.desktop`을 더블클릭하면 `ftd.collect_all`에 등록된 모든 항공사
어댑터를 차례로 실행한다. 현재 등록 항목은 진에어, 제주항공, 트리니티항공,
이스타항공, 피치항공, 에어부산, 집에어, 에어로케이다. 실행 로그는
`data/logs/collect_YYYYMM.log`에 누적되고, 결과를 확인할 수 있도록 터미널은
Enter를 누를 때까지 열린다. 터미널에서는 아래처럼 같은 작업을 실행할 수 있다.

```bash
.venv/bin/python -m ftd.collect_all
```

## 공개 웹 (fly.kyabe.me)

2026-12-24부터 오라클에서 돈다. 수집은 홈서버가 하고, 웹은 DB 사본만 읽는다.

- 웹 코드(`ftd/web.py`, `ftd/fly.html` 등)를 고친 뒤: `oracle/deploy.sh`
- DB 전송: `bin/collect-all`이 끝날 때마다 `flymetothedeal-publish.service`가
  `bin/publish-db`를 돌린다. 손으로 보내려면 `systemctl --user start flymetothedeal-publish`.
  실패하면 5분마다 다시 시도한다.
- 오라클 유닛은 `ftd-web`(127.0.0.1:8077)과 `ftd-web-tunnel`, DB 사본은 `/var/lib/ftd/ftd.db`.
- 홈서버로 되돌리려면 `systemctl --user enable --now ftd-web ftd-web-tunnel`로 켠 뒤
  오라클에서 `sudo systemctl disable --now ftd-web-tunnel`.

```bash
cp systemd/flymetothedeal-publish.service ~/.config/systemd/user/ && systemctl --user daemon-reload
```

## 매일 자동 수집

`systemd/flymetothedeal-collect.timer`가 매일 04:00(최대 10분 지연)에 같은
`bin/collect-all`을 돌린다. `bin/collect-all`은 수집용 Chrome을 모니터가 아니라
전용 가상 화면(`kwin_wayland --virtual`, 1920x1080)에 띄운다. headless가 아니라
창을 가진 일반 Chrome이다. 2026-12-21 04:00 실행이 모니터 연결이 끊긴 사이
Chrome을 못 띄워 전 항공사가 실패한 뒤로 이렇게 바꿨다. 실제 화면에서 보려면
`FTD_REAL_SCREEN=1 bin/collect-all`, 한 항공사만 돌리려면
`bin/collect-all --carrier 이스타항공`. 실패하거나 일부 노선이 실패하면 데스크톱 알림을 띄운다.
노선 조사에서 새로 생기거나 사라진 노선이 있으면(`bin/collect-all`이 출력의
`새 노선`/`사라진 노선` 줄을 보고) 따로 알림을 띄운다. 수집 대상에는 이미 반영된
뒤다. 수집 중 Chrome이나 Playwright 드라이버가 죽으면(`BrowserGoneError`) 그
항공사의 남은 노선은 건너뛰고 다음 항공사로 넘어간다. 그래도 멈추면 2시간
`TimeoutStartSec`이 끊는다.

```bash
cp systemd/flymetothedeal-collect.* ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now flymetothedeal-collect.timer
```

상태와 로그는 `systemctl --user list-timers flymetothedeal-collect.timer`,
`journalctl --user -u flymetothedeal-collect`로 본다.

### 실패했을 때 자동 수리

06:00 보강 수집까지 실패하면 `flymetothedeal-repair.service`가 `bin/self-repair`를
돌린다. Claude Code를 하루 한 번 불러 원인을 고치고 커밋하게 한 뒤(push는 안 함),
스크립트가 보강 수집을 다시 돌려 그 결과로 성공을 정한다. 커밋되지 않은 변경이
있으면 진단만 한다. 보고는 `data/logs/repair_YYYYMMDD.log`에 남는다.

API 키가 아니라 구독을 쓴다. `claude auth login`은 써도 연장되지 않고 약 4주면 끝나므로,
`claude setup-token`으로 만든 1년 토큰을 `~/.config/flymetothedeal/claude.token`(600)에 둔다.
이 파일이 있으면 로그인보다 먼저 쓴다.
같은 날 다시 시키려면 그날 보고 파일을 옮긴 뒤 `systemctl --user start flymetothedeal-repair`.
끄려면 `~/.config/systemd/user/flymetothedeal-repair.service`를 지우고 `systemctl --user daemon-reload`.

```bash
cp systemd/flymetothedeal-repair.service ~/.config/systemd/user/ && systemctl --user daemon-reload
```

진에어 파서는 저장된 실제 왕복 달력 응답 fixture로 검증한다. 테스트 실행 중에는
라이브 항공사 호출이나 `data/` 아래 실제 DB 적재를 하지 않는다.

## 다구간 여정 조합

`ftd/itinerary.py`는 수집하지 않는다. `price_obs_on_sale`과
`fare_override_live`에 이미 쌓인 관측만 읽어 여정을 조합한다. 규칙은 두 개다.

1. **다음 구간은 앞 구간보다 먼저 출발할 수 없다.** 지금 가진 축은 날짜뿐이므로
   (편명·출발/도착 시각은 수집하지 않는다) `다음 구간 출발일 >= 앞 구간 출발일`로
   본다. 0일 = 같은 날 환승 허용이며, `min_nights`/`max_nights`로 체류일 하한과
   상한을 준다.
2. **한 여정은 한 항공사로만 만든다.** 편도(`OW`) 관측이 아직 없어서 구간 가격이
   전부 왕복 달력의 방향별 구성가격(`RT_OUT`/`RT_IN`)이고, 그 값은 같은 항공사
   왕복 세트 안에서만 유효하다. 실제 데이터에는 항공사를 섞으면 더 싼 조합이
   있지만(실측 창 2026-10-21~11-19: 섞으면 222,100원, 한 항공사로는 238,930원)
   근거가 없으므로 만들지 않는다. 편도를 수집하면 이 제약을 푼다.

그래서 총액은 **추정**이다. 실제 결제가는 `availability`로 다시 확인해야 하며,
구간마다 근거 `obs_id`(수동 입력은 `override_id`)를 함께 돌려준다.

조합은 항공사별로 따로 푼다. 뒤에서부터 "이 구간을 이 날짜에 타면 남은 구간 합이
최소 얼마"(`best`)를 채운 뒤, 그 값을 하한으로 쓰는 최선 우선 탐색으로 상위 N개를
꺼낸다. 하한이 정확한 최소 합이라서 꺼낸 순서가 곧 총액 순서다. 후보 날짜를 전부
곱하지 않으므로 4구간·89일 창(조합 379,716개)도 한 번에 수십 ms로 끝난다.

```python
from ftd import db, itinerary

conn = db.connect()          # 조회만 한다
query = itinerary.JourneyQuery.from_stops(
    ["ICN", "KIX", "PUS", "FUK", "ICN"],
    date_from="2026-10-01", date_to="2026-12-31",
    min_nights=1, max_nights=14, limit=5,
)
result = itinerary.search_db(conn, query)
result.cheapest.total_amount     # 구간 가격의 합(정수)
result.cheapest.nights           # 경유지별 체류일
result.price_calendar            # 첫 구간 출발일별 최저 총액
result.cheapest_by_carrier       # 항공사별 최저 1개
result.n_combinations            # 제약을 만족하는 조합의 총 개수
result.unavailable               # 조합이 안 된 이유(항공사·구간별)
```

구간마다 다른 날짜 창이 필요하면 `LegQuery`를 직접 만들어 `JourneyQuery(legs=...)`에
넣는다. 조합이 0건인 것은 오류가 아니라 관측 결과이므로 예외를 던지지 않고
`unavailable`에 이유를 남긴다. 질의 자체가 성립하지 않을 때만(구간이 이어지지
않음, 3자리 IATA가 아님, `max_nights < min_nights` 등) `QueryError`다.

### 웹 API

`GET /api/itinerary`

| 파라미터 | 뜻 |
|---|---|
| `stops` | 경유 순서대로 쉼표로 구분한 IATA 코드. 예: `ICN,KIX,ICN` |
| `date_from` / `date_to` | 출발일 창(모든 구간에 적용) |
| `min_nights` / `max_nights` | 구간 사이 최소·최대 체류일 |
| `carriers` | 쉼표로 구분한 항공사 코드. 비우면 항공사별로 각각 조합 |
| `price_kinds` | `availability` / `calendar` / `manual` 중 쉼표로 구분 |
| `max_total` | 총액 상한 |
| `sort` | `price`(기본) / `depart_date` / `duration`. 총액 상위 `limit`개 안에서 재정렬 |
| `limit` | 결과 개수(1..200) |

응답에는 여정 목록, 최저 여정, 항공사별 최저, 출발일별 최저 총액(가격 달력),
조합 총 개수, 조합이 안 된 구간, 조합에 쓰인 가장 최근 관측 시각, 그리고 위 두
규칙과 "총액은 추정"을 명시한 `rules`가 들어간다. 웹 화면에서는 같은 기능을
직접 순서를 지정하는 기존 API로 계속 쓸 수 있다.

### 레전드 동선

웹 화면의 레전드 동선은 `GET /api/legend-itinerary`를 쓴다. 출발 공항과 도착
공항을 각각 여러 개 고르고, 반드시 모두 들를 선택 제약 `required`와 들를 곳을
고르는 `candidates`를 나눠 준다. `required`는 비워도 된다. 후보지는
`max_visits`가 허용하는 부분집합을 만들고, 필수 방문지와 합친 뒤 가능한 순서를
모두 탐색한다. 필수가 비었을 때는 후보를 최소 한 곳 고른다.

- 방문지는 중복하지 않는다. 단, 첫 방문지를 마지막에 한 번 더 두고 같은
  관문으로 출국하는 닫힌 동선만 허용한다.
- 출발 공항에서 첫 방문지, 마지막 방문지에서 도착 공항은 항상 항공 구간이다.
- 방문지 사이에서 국가가 같으면 아직 철도·배·버스 데이터가 없으므로 비용과
  시간이 없는 `ground` 가상 이동으로 잇는다. 국가가 바뀌면 항공 구간이다.
- `max_visits`는 닫힌 동선의 마지막 재방문을 제외한 고유 방문지 수다. 필수
  방문지 수도 이 상한에 포함한다.
- 순열 폭발을 막기 위해 고유 방문지는 최대 8곳, 구체 동선은 최대 10,000개다.

항공 구간만 관측 운임의 합계와 날짜 제약에 참여한다. 가상 국내 이동은 가능한
동선을 임시로 표현할 뿐 실제 교통편, 비용, 소요 시간을 주장하지 않는다. 기존
데이터 규칙 때문에 항공 구간이 여러 개여도 한 여정은 한 항공사로만 조합한다.

### 최저가탐색 화면의 다구간

`/`의 「다구간」은 한 도시로 들어가 다른 도시에서 돌아오는 여정이다
(`GET /api/lowest?multi=true`, `itinerary.lowest_open_jaw`). 두 항공 구간은 같은
항공사이고, 도시 사이는 철도 정가(`ftd/rail.toml`)로 어림한다. 항공권만의 총액은
`total_amount`, 철도비는 `rail`, 둘을 더한 예상가는 `estimate_amount`이며 화면의
순서와 달력(`trips`)은 예상가를 따른다. `include`는 그 도시로 들어가거나 나오는 짝만 남긴다. 도시 짝마다
`OPEN_JAW_PER_ROUTE`건(기본은 싼 순, `soon=true`면 빠른 순)만 싣고, 나머지 날짜는
달력에서 날을 고르면(`touch`) 준다. 한국을 다시 거치는 4구간 이상은 `/classic`이나
`/api/itinerary`를 쓴다.

왕복 구성가격이 다구간에서도 같다는 것은 트리니티항공 화면에서만 확인했다. 다른
항공사는 미확인이므로 총액은 추정이다.

철도비(`ftd/rail.py`)는 수집 관측이 아니라 손으로 관리하는 참고표다.

- 중심역 사이 편도, 평상시 지정석 정가다. 공항에서 시내까지는 넣지 않는다.
- 오키나와·이시가키·미야코처럼 철도가 없는 곳은 다구간에서 빠지고 화면에 적힌다.
  새 취항지가 생기면 `rail.toml`에 도시와 요금을 넣기 전까지 똑같이 빠진다.
- 요금이 오르면 `[[fares]]`를 시행일과 함께 덧붙인다. 그날부터 자동으로 바뀐다.
  인상을 자동으로 찾아내지는 못하므로 가끔 뉴스를 확인한다.
- 엔 환율은 frankfurter.dev(유럽중앙은행 고시)에서 하루 한 번 받는다. 실패하면
  마지막 값을, 한 번도 못 받았으면 `fallback_rate`를 쓴다. 원화는 100원 단위다.

### 여행 동선 추천 (`/route`, 시제품)

`/route`에서 갈 곳을 최대 6곳 고르면 여정을 제일 싼, 제일 편한, 덤 도시, 괴랄한
것으로 나눠 최대 4개 추천한다(`GET /api/trip`). 드나드는 공항이 갈 곳 목록에 없으면 그
도시가 덤이다. 같은 날짜에 한 도시 왕복으로 도는 것과 돈·이동 시간을 비교해 보인다.

- 항공권은 같은 항공사 왕복 달력가의 합(추정), 현지 이동비는 `ftd/trip.toml`의 어림값이다.
  도는 순서는 요금 + 1분당 40엔이 가장 작은 것이다. 공항에서 시내까지와 숙박비는 넣지 않는다.
- 추천이 나오면 화면이 하나씩 구글에서 편명·시각·가격을 확인한다(`GET /api/trip/check`).
  전철이 끊긴 한밤 도착처럼 시각이 나쁘고 바꿔 탈 편이 없으면 같은 동선의 다음 날짜로 바꾸고,
  그래도 없으면 맨 뒤로 보낸다. 구글이 1만 원 넘게 비싸면 카드에 적는다.
- 확인 결과는 서버 메모리에만 한 시간 두고, 요청은 1초 간격에 하루 300번까지다.
  `flights`(fli)가 없는 서버에서는 "확인 못 함"과 구글 링크만 보인다. 오라클에서는 구글이
  결과를 주지 않아(2026-12-27 시험) 넣지 않았으므로 fly.kyabe.me가 그렇다. 확인은 홈서버의 `bin/web`에서만 된다.

## 가격 조회 웹

수집된 `data/ftd.db`를 변경하지 않고 읽기 전용으로 조회한다. 출발 공항과 도착
공항, 선택적인 여행일 범위를 입력하면 가는 편과 반대 방향의 오는 편을 함께
보여준다. 가격 행의 판매 국가·통화·가격 종류뿐 아니라 원본 capture의 엔드포인트,
HTTP 상태, 파서 버전과 관측 시각도 상세 보기에서 확인할 수 있다.

```bash
.venv/bin/python -m ftd.web
# 또는
bin/web
```

브라우저에서 `http://127.0.0.1:8000`을 연다. 현재 수집 스키마에는 편명과 실제
출발·도착 시각이 없으므로 웹에서도 이를 추측해서 표시하지 않는다.
