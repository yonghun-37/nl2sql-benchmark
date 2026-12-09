# NL2SQL Benchmark — 설계 문서

## 1. 목표
- 사내 골든 데이터셋(JSONL)으로 여러 NL2SQL 시스템(LLM 단독, LLM + MCP(OpenMetadata) 등)을 평가하고 점수화한다.
- 결과는 **파일 기반**으로 남긴다 (DB 구축 없음): 문항별 raw 데이터(JSONL/CSV/XLSX) + 오프라인 HTML 대시보드.
- Python 3.12, 대상 DB는 ClickHouse.

## 2. 파이프라인

```
golden.jsonl ──► [generate] ──► runs/<run_id>/predictions.jsonl (+ traces/)
                                     │
ClickHouse (readonly) ◄── [evaluate] ┘──► runs/<run_id>/results.jsonl, summary.json
                                     │
                         [report]  ──► reports/dashboard.html (전체 run 비교)
                         [export]  ──► reports/*.csv / *.xlsx
```

- `generate`와 `evaluate`는 분리한다. 외부에서 만든 predictions.jsonl도 evaluate 가능해야 한다.
- 하나의 run = (system 설정 1개) × (골든셋 전체 또는 필터된 부분집합).

## 3. 데이터 스키마

### 3.1 골든셋 입력
필드명은 회사 파일에 맞춰 config로 매핑한다 (`dataset.field_map`).

| 내부 필드 | 의미 | 필수 |
|---|---|---|
| `id` | 문항 ID (없으면 줄 번호 기반 `q0001` 생성) | N |
| `question` | 자연어 질문 | Y |
| `gold_sql` | 정답 쿼리 | Y |
| `db_host` | DB IP (문항별로 다를 수 있음) | Y |
| `difficulty` | 난이도 (문자열 그대로 사용, 예: easy/medium/hard 또는 상/중/하) | Y |
| `extra` | 매핑 외 나머지 필드는 전부 보존 | - |

DB 접속정보(포트, 계정, 비밀번호, database)는 골든셋이 아니라 config/환경변수에서 가져온다. `db_host` → 접속 프로파일 매핑을 지원한다 (호스트별 기본 database가 다를 수 있으므로).

### 3.2 predictions.jsonl (1줄 = 1문항)
```json
{"id": "q0001", "run_id": "...", "system": "gpt-x+openmetadata",
 "pred_sql": "SELECT ...", "status": "ok|no_sql|error|timeout",
 "error": null, "latency_ms": 5321, "llm_calls": 4, "tool_calls": 3,
 "input_tokens": 12000, "output_tokens": 800, "trace_path": "traces/q0001.json"}
```

### 3.3 results.jsonl (predictions + 채점 결과)
```json
{"id": "...", "difficulty": "hard", "db_host": "...", "question": "...",
 "gold_sql": "...", "pred_sql": "...",
 "gold_exec": {"ok": true, "rows": 12, "ms": 40, "error": null},
 "pred_exec": {"ok": true, "rows": 12, "ms": 55, "error": null},
 "ex": true, "valid_sql": true, "em_norm": false,
 "mismatch_reason": null, "latency_ms": 5321, "...": "..."}
```
`mismatch_reason`: `pred_error | gold_error | row_count | values | column_count | order | timeout | no_sql`

### 3.4 summary.json
run 메타(시스템 설정, 모델, 시작/종료 시각, git commit, 골든셋 해시) + 지표(전체/난이도별).

## 4. 채점 규칙

### 4.1 실행 (ClickHouse)
- `clickhouse-connect` 사용. 세션 설정: `readonly=1`, `max_execution_time`(기본 30s), `max_result_rows`(기본 100000, `result_overflow_mode='break'` 금지 → 초과 시 에러로 기록).
- 실행 전 가드: 단일 statement만 허용, `SELECT`/`WITH`로 시작하지 않으면 실행하지 않고 `pred_error`.
- gold와 pred는 **같은 evaluate 실행 안에서** 실행한다 (데이터 변동 영향 최소화). gold 결과는 run 내에서만 캐시.
- gold 실행 실패 문항은 채점 대상에서 제외하고 `gold_error`로 별도 집계 (골든셋 품질 점검용).

### 4.2 결과 비교 (EX)
1. 값 정규화: `None`→NULL 센티넬, `Decimal`/`float`→ 상대오차 `1e-6` 기준 비교 가능한 형태(반올림 키), `datetime/date`→ISO 문자열, `UUID`/`IPv4`→str, 배열/튜플은 재귀 정규화, `bytes`→hex.
2. 컬럼 수가 다르면 불일치(`column_count`).
3. 컬럼 순서·별칭 무시: gold 컬럼과 pred 컬럼을 **각 컬럼 값의 multiset**으로 매칭하는 permutation을 찾는다 (컬럼 수 ≤ 8이면 완전탐색, 그 이상은 signature 기반 greedy).
4. 행 순서: gold SQL의 최상위에 `ORDER BY`가 있으면 순서 비교, 없으면 행 multiset 비교.
5. 옵션(`scoring.strict_order`, `scoring.float_tol`)으로 조정 가능.

### 4.3 지표
| 지표 | 정의 |
|---|---|
| **EX** (Execution Accuracy) | 채점 대상 중 결과 일치 비율 — **메인 지표** |
| Valid SQL rate | pred가 에러 없이 실행된 비율 |
| EM_norm | 공백/대소문자/별칭/세미콜론 정규화 후 문자열 일치 (참고용) |
| Latency | p50 / p90 / mean (ms) |
| Cost | 입력·출력 토큰 합, 문항당 평균 / LLM·tool 호출 수 |
| **Benchmark Index** | 난이도 가중 EX × 100. `Σ w_d·EX_d / Σ w_d` (가중치는 config, 기본 easy=1, medium=2, hard=3; 미정의 난이도는 1) |

모든 지표는 전체 + 난이도별 + (`db_host`별)로 산출. EX에는 Wilson 95% 신뢰구간을 같이 표기.

## 5. 평가 대상 시스템 (generate)

### 5.1 인터페이스
```python
class NL2SQLSystem(Protocol):
    name: str
    async def generate(self, item: GoldenItem) -> Prediction: ...
```
시스템은 config(`systems:` 목록)로 정의하고, `--system <name>`으로 선택.

### 5.2 구현체
- `llm_only`: 질문(+ 선택적으로 정적 스키마 텍스트)만으로 SQL 생성. 베이스라인.
- `llm_mcp`: LLM + MCP 툴 루프.
  - MCP 클라이언트: 공식 `mcp` Python SDK, OpenMetadata MCP 서버(streamable HTTP, Bearer JWT)에 연결. `list_tools()` 결과를 LLM tool 스키마로 변환.
  - 루프: LLM → tool_call → MCP 실행 → 결과 반환, 최대 `max_steps`(기본 15)회. 종료는 LLM이 내장 툴 `submit_sql(sql)`을 호출할 때. 마지막 응답에 ```sql 블록만 있으면 그것도 추출.
  - **풀이 시스템에는 DB 실행 권한을 주지 않는다.** `run_sql` 같은 실행 툴은 만들지 않으며, ClickHouse 접속정보는 generate 단계 코드에 전달하지 않는다 (executor는 evaluate 단계 전용). MCP 툴 중 쿼리 실행 계열이 있으면 `mcp.tool_denylist`로 차단하고, 허용 툴은 `mcp.tool_allowlist`로 지정 가능.
- LLM 어댑터: 사내 **LiteLLM 프록시**(OpenAI 호환 API) 경유. `openai_compat` 어댑터 하나로 모든 모델을 호출하고, 모델 구분은 LiteLLM의 model alias로 한다. 응답의 `usage`로 토큰 집계.
- 시스템 프롬프트는 `prompts/*.md` 파일로 관리하고, 파일 해시를 summary에 기록 (프롬프트 변경 추적).

### 5.3 평가 단위와 프롬프트
- 평가 대상 = **시스템** = (모델, 시스템 프롬프트, 툴 구성, 파라미터) 묶음. 프롬프트는 시스템의 일부로 함께 평가된다.
- 모델 간 비교 시에는 프롬프트·툴·파라미터를 고정하고 모델만 바꾼다. 프롬프트 비교 시에는 반대로 모델을 고정한다.
- 프롬프트/설정이 바뀌면 다른 시스템 버전으로 취급 (summary에 프롬프트 해시, config 스냅샷 기록 → 대시보드에 표시).
- 프롬프트에 골든셋 문항·정답을 few-shot으로 넣지 않는다. 프롬프트 튜닝은 골든셋의 dev 분할(`dataset.split`)에서만 하고, 최종 점수는 test 분할로 보고한다.

### 5.4 실행 관리
- `asyncio` + 동시성 제한(`concurrency`, 기본 4), 재시도(지수 백오프, 429/5xx만).
- **이어하기**: predictions.jsonl에 이미 있는 id는 건너뜀 (`--resume`).
- traces/<id>.json: 전체 메시지/툴 호출/툴 결과(길면 잘라서) 저장 → 실패 분석용.
- `--limit N`, `--difficulty hard`, `--ids q1,q2` 필터.

## 6. 리포트

### 6.1 export
`nlb export --runs ... --format csv|xlsx|jsonl` → 문항별 raw (results 평탄화) + run 요약 시트.

### 6.2 대시보드
- **단일 HTML 파일**, 외부 CDN 없음 (사내망 오프라인 대응). 데이터는 JSON으로 인라인 삽입, 차트는 인라인 JS/SVG.
- 화면:
  1. 리더보드: run(시스템)별 Benchmark Index, EX(±CI), Valid SQL, p50 latency, 평균 토큰
  2. 난이도별 EX 막대(시스템 비교)
  3. 문항 매트릭스: 문항 × 시스템 정답/오답 (모두 틀린 문항, 특정 시스템만 맞힌 문항 필터)
  4. 문항 상세: 질문, gold_sql, pred_sql(diff), mismatch_reason, 에러, trace 요약
  5. 오류 유형 분포 (mismatch_reason)
- 필터: 난이도, db_host, 시스템, 정답/오답.

## 7. CLI
```
nlb validate   --config cfg.yaml                    # 골든셋 스키마 검사 + gold SQL 실행 가능 여부 점검
nlb generate   --config cfg.yaml --system NAME [--run-id ID] [--resume] [--limit N]
nlb evaluate   --config cfg.yaml --run runs/<id>
nlb run        --config cfg.yaml --system NAME      # generate + evaluate
nlb report     --runs runs/* --out reports/dashboard.html
nlb export     --runs runs/* --format xlsx --out reports/raw.xlsx
```

## 8. 설정 예시 (`configs/example.yaml`)
```yaml
dataset:
  path: data/sample_golden.jsonl
  field_map: {question: question, gold_sql: query, db_host: db_ip, difficulty: level}
clickhouse:
  default: {port: 8123, username: ${CH_USER}, password: ${CH_PASSWORD}, database: default, secure: false}
  hosts:                       # db_host별 override (선택)
    "10.0.0.5": {database: sales}
  max_execution_time: 30
  max_result_rows: 100000
scoring:
  float_tol: 1.0e-6
  strict_order: auto           # auto | always | never
  difficulty_weights: {easy: 1, medium: 2, hard: 3}
systems:
  - name: gpt-x+om
    type: llm_mcp
    llm: {provider: openai_compat, base_url: ${LITELLM_BASE_URL}, api_key: ${LITELLM_API_KEY}, model: gpt-x, temperature: 0}
    mcp: {url: ${OM_MCP_URL}, token: ${OM_TOKEN}}
    prompt: prompts/llm_mcp.md
    max_steps: 15
    # mcp.tool_allowlist / mcp.tool_denylist 로 노출 툴 제한
  - name: gpt-x-only
    type: llm_only
    llm: {provider: openai_compat, base_url: ${LITELLM_BASE_URL}, api_key: ${LITELLM_API_KEY}, model: gpt-x}
    prompt: prompts/llm_only.md
concurrency: 4
```
`${VAR}`는 환경변수 치환. 비밀값은 `.env`(git 제외)로.

## 9. 디렉터리 구조
```
nl2sql_bench/
  cli.py  config.py  dataset.py  types.py
  executor/clickhouse.py
  scoring/normalize.py  scoring/compare.py  scoring/sql_norm.py  scoring/metrics.py
  systems/base.py  systems/llm_only.py  systems/llm_mcp.py
  llm/base.py  llm/openai_compat.py  llm/anthropic.py
  mcp_client.py
  pipeline/generate.py  pipeline/evaluate.py
  report/export.py  report/dashboard.py  report/template.html
configs/example.yaml   prompts/   data/sample_golden.jsonl (가짜 데이터)
runs/  reports/  tests/
```

## 10. 보안·운영 원칙
- 실제 골든셋/결과/트레이스는 개발 PC와 저장소에 올리지 않는다. `data/`(sample 제외), `runs/`, `reports/`, `.env`는 `.gitignore`.
- 개발은 가짜 샘플(`data/sample_golden.jsonl`) + 로컬 ClickHouse(docker, 선택)로 하고, 실행은 회사 PC에서.
- 쿼리 실행은 항상 readonly + 타임아웃.
- 재현성: summary.json에 config 스냅샷(비밀값 마스킹), 프롬프트 해시, 골든셋 해시, 패키지 버전 기록.

## 11. 작업 순서 (tasks/)
| # | 티켓 | 의존 |
|---|---|---|
| 01 | 프로젝트 골격, config, 골든셋 로더, `validate` 일부 | - |
| 02 | ClickHouse executor + 결과 정규화/비교 + 단위테스트 | 01 |
| 03 | evaluate 파이프라인 + 지표 + summary | 02 |
| 04 | LLM 어댑터 + llm_only + generate 파이프라인(동시성/이어하기/trace) | 01 |
| 05 | MCP 클라이언트 + llm_mcp 시스템 | 04 |
| 06 | export(CSV/XLSX) + HTML 대시보드 | 03 |
