# 평가 파이프라인 구현 기록

## 사용법

```bash
.venv/bin/nlb evaluate --config configs/example.yaml --run runs/<id>
.venv/bin/nlb validate --config configs/example.yaml --exec
```

`evaluate`는 지정한 디렉터리의 `predictions.jsonl`을 골든셋과 ID로 결합한다. 스레드 풀은 같은 호스트와 SQL의 gold 결과를 한 실행 안에서 공유한다. `results.jsonl`은 골든셋 순서대로 저장하며, 예측 누락은 `no_sql`, gold 실행 실패는 `gold_error`로 기록한다. `validate --exec`는 스키마를 통과한 골든 문항마다 SQL을 실행하고 실패한 문항 ID를 표시한다. 스키마 또는 실행 실패가 있으면 종료 코드 1을 반환한다.

## 결과 파일

- `summary.json`의 `meta`는 실행 ID, 시스템과 모델, 마스킹된 설정, UTC 시각, SHA-256 해시, 패키지 버전, 확인 가능한 Git 커밋을 담는다. 예측의 `run_id`가 없으면 실행 디렉터리 이름을 쓴다. 프롬프트는 예측 레코드 또는 그 안의 `meta`에 기록된 `prompt_hash`를 우선 사용한다. `prompt_path`만 있으면 실행 디렉터리 또는 현재 작업 디렉터리에서 파일을 찾아 해시를 계산한다.
- `metrics`의 `overall`, `by_difficulty`, `by_db_host`는 동일한 지표를 제공한다. EX는 gold 실행이 성공한 문항을 분모로 사용하며 Wilson 95% 신뢰구간을 포함한다. Valid SQL과 EM_norm은 그룹의 모든 문항을 분모로 사용한다. 토큰 및 호출 평균은 문항당 값이며, 지연시간 p50과 p90은 관측값에서 선형 보간한다. Benchmark Index는 채점 가능한 문항이 있는 난이도의 EX를 가중 평균해 100점 척도로 환산한다. 미정의 난이도의 가중치는 1이다.
- SQL 정규화는 ClickHouse 방언을 사용해 바깥쪽 출력 별칭 및 테이블 별칭을 처리한다. 파싱을 지원하지 않는 SQL은 토큰을 비교한다. 결과값 비교는 정수 값을 그대로 보존하며, 해시 비교에 실패하면 실수에 상대·절대 허용오차를 적용한다. 비정렬 결과의 허용오차 비교는 정확히 비교할 수 있는 컬럼을 먼저 정렬한다. 여러 실수 컬럼에서 허용오차 구간이 겹치면 정렬 기반 매칭 결과는 행 배치에 따라 달라질 수 있다.

## 검증

- `.venv/bin/pytest -q`에서 131개 테스트가 통과했다. 같은 테스트를 선언된 최소 버전인 SQLGlot 26.0.0으로도 실행해 131개가 통과했다.
- 테스트 대역과 합성 예측으로 CLI, 지표의 수치, 호스트별 gold 캐시, 설정 마스킹 및 요약 저장 실패 시 기존 결과 복구를 검증했다. 실제 ClickHouse 접속 검증은 수행하지 않았다.
