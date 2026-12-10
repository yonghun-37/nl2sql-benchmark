# 난이도 표시 순서와 사내 실행 가이드

[티켓 07](../../../tasks/07-polish-readme.md)은 난이도별 지표를 설정과 같은 순서로 표시하고, 사내 PC에서 설치부터 결과 내보내기까지 진행하는 방법을 문서화한다.

## 구현

- `scoring.metrics.order_difficulties`를 `validate` 집계, 평가 요약, 보고서에서 사용한다. 관측된 난이도 중 `scoring.difficulty_weights`에 정의된 값은 YAML 키 순서대로, 나머지는 이름순으로 나열한다.
- `scoring.difficulty_weights`가 매핑이 아니면 설정을 읽는 단계에서 오류를 보고한다.
- `summary.json`의 `meta.difficulty_order`에 전체 설정 순서를 저장한다. 기존 실행은 설정 스냅샷에서 순서를 복원하고, 순서 정보가 없는 실행은 이름순으로 표시한다. XLSX는 실행별 순서를 사용한다. 대시보드는 입력 실행 순서대로 설정을 읽고 처음 등장한 위치를 기준으로 차트와 필터를 정렬한다.
- [사내 PC 실행 가이드](../../../README.md)에 설치, 환경변수, 첫 실행, 모델 비교, 채점 및 보안 규칙을 정리했다. `configs/local*.yaml`은 Git에서 제외했다.

## 검증

- `.venv/bin/pytest -q`에서 166개 테스트가 통과했다. `validate` 집계와 잘못된 설정의 오류 메시지, 저장된 요약의 난이도 순서, 기존 요약과 혼합한 대시보드 데이터 및 XLSX 순서를 확인했다.
- Chromium에서 숫자처럼 보이는 난이도 이름을 포함한 합성 데이터로 차트와 필터의 순서가 같은지 확인했다. `Object.hasOwn`을 제거한 환경에서도 같은 순서로 표시됐다.
- Python 3.12의 새 가상환경에서 wheelhouse만으로 설치하고 합성 골든셋 12개를 검증했다. 사내 ClickHouse, LiteLLM, OpenMetadata를 사용하는 단계는 사내 환경에서 실행한다.
