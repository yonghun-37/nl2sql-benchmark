# 평가 파이프라인 구현 계획

[티켓 03](../../../tasks/03-evaluate-metrics.md)과 [설계 문서](../../../DESIGN.md)를 따른다. Python 3.12와 기존 의존성을 사용하고 ClickHouse 실행은 `Executor` 테스트 대역으로 검증한다.

- [x] `scoring/normalize.py`와 `scoring/compare.py`에서 정수 값을 정확히 보존하고 해시 비교에 실패할 때 실수 허용오차를 적용한다. 큰 정수, 반올림 경계, 0 근처 값과 정렬·컬럼 순열을 회귀 테스트한다.
- [x] `scoring/sql_norm.py`와 `scoring/metrics.py`에 정규화된 SQL 일치 여부와 문항 집계를 추가한다. SQL 문자열 리터럴, 빈 집계, EX 분모, Wilson 구간, 난이도별 가중치를 고정된 예상값으로 확인한다.
- [x] `pipeline/evaluate.py`에서 JSONL을 문항 ID로 결합하고 스레드 풀에서 기존 `Executor`로 실행한다. 동일 호스트와 SQL의 gold 실행 결과를 공유하고 입력 순서대로 `results.jsonl`과 재현성 메타데이터가 포함된 `summary.json`을 저장한다. 누락된 예측, gold 실패, 캐시 범위, 마스킹을 테스트한다.
- [x] `cli.py`에 `evaluate`와 `validate --exec`를 연결해 실제 CLI 진입점에서 테스트한다. 구현 기록과 프로젝트 현황을 갱신하고 `.venv/bin/pytest -q`로 전체 테스트를 실행한다.
