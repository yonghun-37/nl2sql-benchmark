# 프로젝트 현황

NL2SQL 시스템을 ClickHouse 골든셋으로 평가하고 결과를 파일로 남기는 벤치마크다. 전체 파이프라인과 채점 규칙은 [설계 문서](../DESIGN.md)에 정의되어 있다.

## 구현 완료

- Python 3.12 패키지와 `nlb` 명령을 설치할 수 있다. YAML 설정 로더는 호스트별 ClickHouse 설정과 비밀값 마스킹을 지원하며, 미해결 환경변수는 해당 값을 사용할 때 오류로 보고한다.
- 골든셋 JSONL 로더는 필드 매핑, 문항 ID 자동 생성, 오류 수집, 필터, 파일 해시를 제공한다. `nlb validate`는 유효한 문항을 난이도와 호스트별로 집계하고 스키마 오류를 줄 번호로 표시한다.
- ClickHouse 실행기는 호스트별 클라이언트를 재사용하고, 단일 SELECT/WITH 쿼리를 읽기 전용으로 실행한다. 결과 비교는 컬럼 별칭과 순서를 무시하고 최상위 ORDER BY에 따라 행 순서를 비교할 수 있다. [티켓 02 구현 기록](specs/executor-compare/result.md)을 참고한다.
- 로컬 검증 명령과 구현 세부 사항은 [티켓 01 구현 기록](specs/project-skeleton/result.md)에 있다.

## 다음 작업

- [티켓 03](../tasks/03-evaluate-metrics.md)에서 평가 파이프라인과 지표를 구현하고 `validate`에 SQL 실행 검사를 추가한다.
