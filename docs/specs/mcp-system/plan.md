# OpenMetadata MCP 시스템 구현 계획

[티켓 05](../../../tasks/05-mcp-system.md)와 [설계 문서](../../../DESIGN.md#5-평가-대상-시스템-generate)를 기준으로, LiteLLM이 카탈로그 메타데이터를 조회해 ClickHouse SQL을 작성하도록 한다.

- `mcp_client.py`에서 Bearer 인증과 SDK의 Streamable HTTP 세션 수명, 목록 페이지 조회, 결과 텍스트 변환을 관리한다. 가짜 HTTP 전송으로 초기화, 페이지 조회, 동시 호출, 인증 실패와 세션 정리를 검증한다.
- MCP 도구 목록에 설정과 내장 차단 규칙을 적용하고 `submit_sql` 이름을 예약한다. 생성 시스템은 노출된 도구만 호출한다. `nlb mcp-tools`에서도 같은 필터를 사용한다.
- `LLMMCPSystem`은 기존 메시지 타입, SQL 추출기, 사용량 기록을 사용한다. 가짜 LLM과 MCP 클라이언트로 SQL 제출, 코드 블록, 재요청, 단계 제한, 도구 오류, 미노출 도구와 트레이스를 검증한다.
- 생성 파이프라인이 숨긴 도구와 도구별 호출 횟수를 기록하도록 연결한다. CLI 테스트로 실제 시스템 구성과 실행 기록을 확인하고, `.venv/bin/pytest -q`로 전체 회귀 테스트를 실행한다.
