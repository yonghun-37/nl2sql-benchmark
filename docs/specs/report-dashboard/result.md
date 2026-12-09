# 내보내기 및 오프라인 대시보드 구현 기록

## 사용법

```bash
.venv/bin/nlb report --runs runs/* --out reports/dashboard.html
.venv/bin/nlb export --runs runs/* --format csv --out reports/raw
.venv/bin/nlb export --runs runs/* --format xlsx --out reports/raw.xlsx
.venv/bin/nlb export --runs runs/* --format jsonl --out reports/raw.jsonl
```

각 입력 디렉터리에는 `results.jsonl`과 `summary.json`이 필요하다. `run_meta.json`이 있으면 요약에서 빠진 실행 메타데이터와 시스템 설정을 보완한다. 생성된 HTML은 브라우저에서 파일로 바로 열 수 있다.

## 보고서 동작

- 리더보드와 SVG 차트는 각 실행의 저장된 전체 지표를 사용한다. 시스템 설정이 있으면 마스킹된 스냅샷을 펼쳐 볼 수 있다.
- 문항 매트릭스는 같은 시스템으로 실행한 경우에도 실행별로 열을 둔다. 문항 ID, 질문, DB 호스트가 모두 같을 때 같은 문항으로 묶는다. 난이도, 호스트, 시스템, 정답 여부로 범위를 좁힐 수 있다. 전체 오답과 한 실행만 정답 필터는 표시하는 모든 실행에 채점 결과가 있는 문항을 대상으로 한다.
- 문항 상세는 SQL의 변경 줄, 생성 및 실행 오류, 호출 횟수와 기록된 도구별 횟수를 보여 준다. 트레이스 원문은 기존 실행 디렉터리의 상대 경로로 표시한다. SQL 비교 범위가 큰 경우 공통 앞부분과 끝부분 사이의 줄을 강조한다.

## 내보내기 형식

- CSV는 지정한 이름을 접두사로 사용해 `_results.csv`와 `_summary.csv`를 쓴다. 접미사가 `.csv`이면 접두사에서 제거한다. 두 번째 파일 교체가 실패하면 기존 결과 파일을 복원한다.
- 중첩 객체는 점으로 열 경로를 만든다. 원래 키에 포함된 점과 역슬래시는 역슬래시로 이스케이프한다. CSV와 XLSX에서는 배열을 JSON 텍스트로 저장하고 수식으로 해석될 수 있는 문자열 앞에 작은따옴표를 붙인다.
- XLSX의 `summary`, `by_difficulty`, `results`, `wide` 시트 중 `wide`는 결과 없음과 채점 제외를 빈 셀로 표시한다. 셀 길이 제한을 넘는 SQL은 같은 행의 이어지는 열에 저장한다. Excel XML이 허용하지 않는 제어 문자는 유니코드 이스케이프로 표시한다.

## 검증

- `.venv/bin/pytest -q`에서 164개 테스트가 통과했다. 세 내보내기 형식, 스프레드시트 수식 이스케이프, Excel 셀 길이를 넘는 SQL, 개행 보존, HTML 스크립트 데이터 이스케이프를 검증했다.
- 오프라인 Chromium에서 합성 문항 2,000개와 실행 10개로 리더보드, 차트, 문항 필터, 페이지 이동, 상세 창, 375px 너비를 확인했다. 외부 요청과 페이지 오류는 발생하지 않았다.
- 빌드한 wheel의 CLI로 HTML을 생성해 패키지에 템플릿이 포함됨을 확인했다.
