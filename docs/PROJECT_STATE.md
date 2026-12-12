# 프로젝트 현황

NL2SQL 시스템을 ClickHouse 골든셋으로 평가하고 결과를 파일로 남기는 벤치마크다. [사내 PC 실행 가이드](../README.md)와 [설계 문서](../DESIGN.md)를 참고한다.

## 구현 완료

- Python 3.12 패키지와 `nlb` 명령을 설치할 수 있다. YAML 설정 로더는 호스트별 ClickHouse 설정과 비밀값 마스킹을 지원하며, 미해결 환경변수는 해당 값을 사용할 때 오류로 보고한다.
- 골든셋 JSONL 로더는 필드 매핑, 문항 ID 자동 생성, 오류 수집, 필터, 파일 해시를 제공한다. `nlb validate`는 유효한 문항을 난이도와 호스트별로 집계하고 스키마 오류를 줄 번호로 표시한다.
- ClickHouse 실행기는 호스트별 클라이언트를 재사용하고, 단일 SELECT/WITH 쿼리를 읽기 전용으로 실행한다. 결과 비교는 컬럼 별칭과 순서를 무시하고 최상위 ORDER BY에 따라 행 순서를 비교할 수 있다. [티켓 02 구현 기록](specs/executor-compare/result.md)을 참고한다.
- `nlb evaluate`는 외부 예측 파일을 골든셋과 대조해 `results.jsonl`과 `summary.json`을 생성한다. 요약은 전체·난이도별·호스트별 지표와 재현성 메타데이터를 담는다. `nlb validate --exec`는 gold SQL 실행 실패를 문항 ID별로 표시한다. [티켓 03 구현 기록](specs/evaluate-metrics/result.md)
- `nlb generate`는 LiteLLM을 통해 `llm_only` 예측을 생성한다. 문항 필터, 동시성 제한, 타임아웃, 이어하기를 지원하며 예측, 트레이스, 실행 메타데이터를 `runs/`에 저장한다. `nlb run`은 생성한 문항 범위를 이어서 채점한다. [티켓 04 구현 기록](specs/llm-generate/result.md)
- `llm_mcp`는 OpenMetadata 세션을 실행당 하나 열고 여러 문항에서 공유한다. 필터링된 도구로 메타데이터를 조회하고 `submit_sql`로 최종 쿼리를 받는다. `nlb mcp-tools`에서 노출되는 MCP 도구를 확인할 수 있다. [티켓 05 구현 기록](specs/mcp-system/result.md)
- `nlb report`는 채점이 끝난 실행을 한국어 오프라인 HTML 대시보드로 비교한다. `nlb export`는 결과를 CSV, XLSX, JSONL로 내보낸다. [티켓 06 구현 기록](specs/report-dashboard/result.md)
- 난이도별 집계와 보고서는 설정에 지정된 순서를 따르며, `summary.json`에 해당 순서를 저장한다. [티켓 07 구현 기록](specs/report-dashboard/difficulty-order.md)
- `nlb serve`는 루프백 주소에서 평가 실행, SSE 실시간 답안지, 실행 간 비교, SQL 상세, XLSX·CSV 내보내기를 제공한다. 웹 채점은 설정된 동시성을 사용하며 취소 시 시작한 문항의 채점을 마친다. [티켓 08 백엔드 구현 기록](specs/web-backend/result.md), [티켓 09·10 화면 및 검증 기록](specs/web-ui/result.md)
- 설정 API와 `nlb run --model`은 같은 실행 사양으로 연결, 여러 MCP 서버와 허가 도구, 문항 프리셋을 조합한다. 실행 사양과 서버별 도구 카탈로그 해시는 실행 메타데이터에 저장된다. [티켓 11 구현 기록](specs/settings-backend/result.md)
- 웹 설정에서 모델 연결과 MCP 서버를 관리하고 연결을 확인한다. 새 평가는 모델·프롬프트, MCP 허가, 문항, 확인의 네 단계로 진행한다. 실행 기록에서 저장된 사양을 불러오거나 비교 답안지에서 고른 문항으로 새 평가를 시작할 수 있다. [티켓 12 구현 기록 및 화면](specs/web-settings/result.md)
- 고정된 ClickHouse 데이터의 정답 결과를 스냅샷으로 저장하고 채점에 재사용할 수 있다. CLI와 웹 설정에서 생성·검증 상태를 확인하며, 두 작업 모두 채점과 같은 행 순서 및 부동소수점 허용 오차를 적용한다. 웹 문항 상세는 정답·예측 결과의 미리보기를 표시하며, 내보내기에는 명시적으로 선택한 경우에만 미리보기가 포함된다. [티켓 13·14 구현 기록](specs/gold-snapshot/result.md)
- MCP 연결 확인은 Streamable HTTP와 SSE, 연결별 프록시 설정, 한국어 오류 진단을 지원한다. `nlb mcp-tools --url`로 설정 파일 없이 점검할 수 있고, 실행 메타데이터는 서버별로 연결된 전송 방식과 URL을 기록한다. 웹의 시스템·라이트·다크 선택은 브라우저에 저장되고 오프라인 대시보드는 운영체제 테마를 따른다. [연결 구현 기록](specs/mcp-system/result.md), [테마 검증 및 화면](specs/web-dark/result.md)
- API 키와 MCP 토큰은 저장·로드·전송 단계에서 복사 과정의 공백과 따옴표를 정리한다. MCP 연결 확인은 원문을 숨긴 채 JWT 형식과 만료를 표시한다. `nlb mcp-import-opencode`로 원격 서버를 추가할 수 있다. [인증 정보 정리 기록](specs/mcp-system/result.md#티켓-16-인증-정보-정리)
- 평가는 R-VES와 도구 사용 효율을 집계하고 실행별 HTML·Markdown 보고서와 원장을 생성한다. `nlb report-run`은 보고서를 재생성하고 `nlb ledger`와 웹 기록 탭은 최신 실행별 점수를 표시한다. [티켓 17 구현 기록 및 화면](specs/rves-report/result.md)
- ClickHouse의 접속 설정은 웹에서 기본·호스트별로 관리할 수 있다. CLI와 웹의 연결 점검은 정답 SQL을 표본 실행하며, 답안지는 정답·예측 오류를 분류해 표시한다. 읽기 전용 계정이 쿼리 설정을 거부하면 확인 후 설정 없이 재시도한다. [티켓 19 구현 기록](specs/clickhouse-diagnostics/result.md)
- 프롬프트 라이브러리는 버전별 원문, 유출 검사, 기준일, 보관을 지원한다. 각 실행은 사용한 템플릿을 보존하며 웹 답안지, 보고서, 비교 화면에서 버전과 원문을 조회할 수 있다. [티켓 20 구현 기록 및 화면](specs/prompts/result.md)
- 웹 골든셋 편집기는 설정된 JSONL을 검색하고 한 문항씩 편집한다. 읽기 전용 SQL 미리보기, 세션 백업, 편집 기록, 변경 문항만의 스냅샷 갱신을 제공한다. 비교와 기록은 현재 골든셋과 해시가 다른 실행을 표시한다. [티켓 18 구현 기록 및 화면](specs/golden-editor/result.md)
- 웹 설정에서 골든셋 경로와 필드 매핑을 확인하고 저장할 수 있다. 웹과 CLI가 같은 우선순위를 적용해 작업마다 파일을 다시 읽는다. `nlb dataset show`로 유효한 파일을 확인하고 웹이나 `nlb dataset pin-ids`로 줄 번호 기반 ID를 고정할 수 있다. `nlb serve`는 빈 설정으로 시작해 미설정 항목을 안내한다. [티켓 23 구현 기록](specs/golden-path-setting/result.md), [티켓 24 구현 기록](specs/paired-compare/result.md)
- 웹과 `nlb compare`는 공통 채점 문항의 EX 차이, McNemar p값, 부트스트랩 95% 구간을 계산한다. 평가 뒤 저장된 도구 응답에서 골든셋 정답 SQL을 검사하며 웹 답안지와 실행 보고서에 결과를 표시한다. [티켓 24 구현 기록](specs/paired-compare/result.md)
- 공식 평가는 실행 미허용 트랙이 기본이다. 웹에서 실행 허용을 선택하면 LLM 단독 및 MCP 풀이가 별도의 ClickHouse 계정으로 제한된 `run_sql`을 사용할 수 있다. 도구 응답도 유출 검사에 포함하며, 트랙과 호출 지표를 기록하고 혼합 트랙 비교에 경고를 표시한다. [티켓 25 구현 기록 및 화면](specs/exec-track/result.md)
- 선택적 LLM 판정은 내부 게이트웨이 모델로 정상 실행 결과가 다른 문항을 검토한다. 판정 및 사람 검토 EX, 일치율과 비용을 보조 지표로 기록한다. 공식 점수와 순위는 실행 비교에 따른다. [티켓 26 구현 기록 및 화면](specs/llm-judge/result.md)
- 실행 화면에서 단일 실행을 삭제하거나 사이드바에서 여러 실행을 선택해 삭제할 수 있다. 대기·진행 중인 작업은 삭제 대상에서 제외한다. 삭제한 폴더는 `runs/.trash/`에 보관하며 원래 위치로 옮겨 복원할 수 있다. 웹 기록은 실행 폴더가 있는 항목을 표시한다. [티켓 21·22 구현 기록](specs/delete-runs/result.md)
- 로컬 검증 명령과 구현 세부 사항은 [티켓 01 구현 기록](specs/project-skeleton/result.md)에 있다.
