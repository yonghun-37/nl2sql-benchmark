# 티켓 02 실행기와 결과 비교

[티켓 02](../../../tasks/02-executor-compare.md)에서 평가 파이프라인이 사용할 ClickHouse 실행기와 EX 비교 함수를 구현했다.

- `ClickHouseExecutor`는 사용 시점에 호스트 설정을 병합하고 세션 ID 없이 클라이언트를 공유한다. 단일 SELECT/WITH 문만 전달하며 읽기 전용, 실행 시간 및 최대 행 수를 설정한다. 조회 오류에는 원문 대신 ClickHouse 오류 코드가 있으면 기록하고, 서버와 전송 타임아웃은 `timeout`으로 분류한다. 서버 프로파일에서 수정할 수 없는 설정은 벤치마크 설정값과 일치해야 한다. [ClickHouse Connect 설정](https://clickhouse.com/docs/integrations/language-clients/python/driver-api#settings-argument)
- `has_top_level_order_by`는 ClickHouse 방언으로 파싱해 최상위 ORDER BY를 찾고, 파싱 실패 시 주석과 인용부를 구별하는 토큰으로 확인한다. UNION 등 집합 연산의 각 분기에 있는 ORDER BY는 해당 분기에 적용된다.
- `compare`는 결과값을 정규화한 뒤 컬럼값과 행의 중복 개수를 보존하여 비교한다. 컬럼이 8개 이하면 동일한 컬럼 multiset의 가능한 순열을 탐색한다. 9개 이상인 비정렬 결과는 signature가 같은 컬럼을 순서대로 매칭한다. 실수는 유효 자릿수로 반올림하므로 경곗값 양쪽의 값이 다르게 비교될 수 있다. 정수는 원래 값을 보존하므로 실수 쪽에서 반올림된 큰 수는 원래 값이 같아도 불일치할 수 있다.
- 누락된 환경변수는 설정을 읽을 때 기록하고, 데이터셋 경로·필드 매핑이나 선택한 ClickHouse 프로파일을 실제로 사용할 때 오류를 낸다. 이후 LLM과 MCP 클라이언트도 각자 사용하는 설정을 `require_resolved`로 확인할 수 있다.

실제 ClickHouse 연결을 사용하는 평가와 `nlb validate --exec`는 [티켓 03](../../../tasks/03-evaluate-metrics.md)에 정의되어 있다.

## 검증

- `.venv/bin/pytest -q`에서 단위 테스트 92개가 통과했다. ClickHouse는 테스트 대역으로 검증했다.
- 서비스 환경변수를 제거하고 `.venv/bin/nlb validate --config configs/example.yaml`을 실행해 유효 문항 12개와 오류 0개를 확인했다.
