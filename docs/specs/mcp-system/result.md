# 티켓 05 구현 기록

`llm_mcp`는 OpenMetadata의 Streamable HTTP 엔드포인트를 Bearer 토큰으로 인증하고, 실행마다 초기화한 MCP 세션 하나를 동시 문항 처리에 공유한다. SDK가 요청 ID별로 응답을 전달한다. 생성 단계에는 질문, 호스트, 난이도만 전달되며 DB 접속은 채점 단계에서 이루어진다.

## 사용법

저장소 루트에서 `OM_MCP_URL`에 인증 정보가 없는 OpenMetadata의 `/mcp` 엔드포인트를, `OM_TOKEN`에 카탈로그 조회 권한이 있는 JWT 또는 봇 토큰을 설정한다. [OpenMetadata 연결 안내](https://docs.open-metadata.org/v1.12.x/how-to-guides/mcp/connect)

```bash
nlb mcp-tools --config configs/example.yaml --system gpt-x+om
nlb generate --config configs/example.yaml --system gpt-x+om --run-id sample-mcp --limit 3
```

`mcp-tools`는 필터링된 서버 도구 이름을 한 줄씩 출력한다. 생성에는 `LITELLM_BASE_URL`, `LITELLM_API_KEY`와 도구 호출을 지원하는 LiteLLM 모델 별칭도 필요하다.

- `mcp.tool_allowlist`가 설정되면 이름이 목록에 있는 도구만 후보가 된다. 빈 목록은 MCP 도구를 모두 숨긴다. 명시적 차단 목록과 도구 이름·설명의 쿼리 실행 및 변경 패턴이 우선한다. 예시 설정은 카탈로그 검색, 엔티티 상세 정보, 계보 조회를 허용한다.
- 기본 프롬프트는 `{db_host}`를 채우고 질문은 별도 사용자 메시지로 전달한다. 모델은 `submit_sql`에 비어 있지 않은 SQL을 제출하거나 도구 호출 없이 SQL 코드 블록을 반환할 수 있다. SQL이 없는 응답에는 최대 두 번 재요청하며, `max_steps`는 모델 호출 횟수를 제한한다.
- `run_meta.json`은 숨긴 도구 이름을 기록하고 이어하기에서 새로 발견한 이름을 합친다. 노출된 도구의 이름, 설명, 입력 스키마 해시는 실행 메타데이터와 채점 요약에 남는다. 이어하기는 현재 MCP 목록을 다시 조회하고 해시가 일치할 때 이어간다.
- 문항별 트레이스에는 도구 메시지와 사용량이, 예측에는 호출이 발생한 경우 도구별 횟수가 포함된다. 횟수에는 로컬 제출과 차단된 호출 시도도 포함된다. 도구 호출의 HTTP 오류는 해당 호출의 결과로 전달된다. 세션 초기화나 목록 조회 실패에는 엔드포인트와 오류 원인이 표시된다.

## 검증

가짜 LLM, 가짜 MCP 클라이언트와 SDK의 HTTP 모의 전송으로 제출, 폴백, 재요청, 단계 제한, 필터링, 트레이스와 이어하기를 검증했다. 모의 전송은 세션 초기화, 인증과 URL 검증, 동시 호출, 도구 오류 격리를 확인한다. `.venv/bin/pytest -q`에서 155개 테스트가 통과했다. 실제 OpenMetadata와 LiteLLM 연동은 검증하지 않았다.

## 티켓 15 전송 방식 및 연결 진단

- `auto`는 Streamable HTTP, 현재 URL의 SSE, `/sse`를 붙인 URL의 SSE 순서로 시도한다. 초기화에 실패한 세션은 닫고, 인증·네트워크·타임아웃·TLS 오류는 다음 시도를 중단한다. 명시한 전송 방식은 입력 URL을 사용한다.
- MCP의 두 전송 방식과 OpenAI 호환 모델 조회·생성에서 연결별 프록시 설정을 적용한다. 연결 확인은 성공한 전송 방식과 URL 또는 한국어 진단을 반환한다. `mcp-tools --url`은 설정 파일 없이 같은 점검을 제공한다. 도구 목록의 차단 항목은 `(hidden)`으로 표시한다.
- `run_meta.json`의 `mcp_servers`는 실제 생성 세션에서 연결된 전송 방식과 URL을 서버별로 저장한다. 단일 YAML MCP는 시스템 이름을 키로 사용한다. 웹에서 대기 중인 실행에는 사전 확인 결과를 기록한다.
- MCP SDK 1.30의 Streamable HTTP는 초기화 404를 세션 만료로 바꾼다. SSE는 메시지 POST 오류를 목록 조회나 도구 호출에 전달하지 않는다. HTTP 클라이언트에서 원인을 판별하고 SDK의 요청 ID로 돌려줘 공유 세션에서 오류를 격리한다.

가짜 HTTP 전송, SDK 세션, 설정 API 및 실행으로 두 SSE 주소, 401·연결 실패의 중단, 초기 응답 형식, 프록시 우회, 토큰 마스킹, 카탈로그 조회 오류 격리, 실행 메타데이터를 검증했다. [전체 검증 결과](../web-dark/result.md)
