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
- 채점을 완료하면 실행 폴더에 `report.html`과 `report.md`를 생성하고, 실행 폴더들의 상위 디렉터리에 `ledger.jsonl`을 추가 기록한다 (§6.3).

## 3. 데이터 스키마

### 3.1 골든셋 입력
파일 경로와 필드명은 웹 설정 또는 YAML의 `dataset`에서 지정한다 (§13.2).

| 내부 필드 | 의미 | 필수 |
|---|---|---|
| `id` | 문항 ID (없으면 줄 번호 기반 `q0001` 생성) | N |
| `question` | 자연어 질문 | Y |
| `gold_sql` | 정답 쿼리 | Y |
| `db_host` | DB IP (문항별로 다를 수 있음) | Y |
| `difficulty` | 난이도 (문자열 그대로 사용, 예: easy/medium/hard 또는 상/중/하) | Y |
| `extra` | 매핑 외 나머지 필드는 전부 보존 | - |

골든셋의 `db_host`로 접속 프로필을 고른다. 포트, 계정, 비밀번호, 기본 데이터베이스는 설정 저장소와 YAML에서 읽고 환경변수 참조를 해석한다. 필드별 우선순위는 웹 설정 호스트 → 웹 설정 기본 → YAML 호스트 → YAML 기본 → 내장 기본값이다.

### 3.2 predictions.jsonl (1줄 = 1문항)
```json
{"id": "q0001", "run_id": "...", "system": "gpt-x+openmetadata",
 "pred_sql": "SELECT ...", "status": "ok|no_sql|error|timeout",
 "error": null, "latency_ms": 5321, "llm_calls": 4, "tool_calls": 3,
 "input_tokens": 12000, "output_tokens": 800, "trace_path": "traces/q0001.json",
 "stop_reason": "submitted|max_steps|no_sql|error", "tool_calls_by_name": {"search_metadata": 3}}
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

실행 실패 시 해당 `gold_exec` 또는 `pred_exec`에 `error_type`, `error_category`, `error_code`, `error_name`을 저장한다. `error`에는 분류와 마스킹한 서버 메시지를 합쳐 최대 500자로 기록한다. 드라이버가 서버 코드나 이름을 제공하지 않으면 해당 값은 null일 수 있다.

R-VES 측정 시 `ves`에 `{gold_ms, pred_ms, ratio, reward, clock}`를 저장한다. 측정에 사용한 시계는 `ves_clock`에도 기록한다. 실행 실패에는 `ves.reason`을 추가한다.

### 3.4 summary.json
run 메타(시스템 설정, 모델, 시작/종료 시각, git commit, 골든셋 해시) + 지표(전체/난이도별).

`error_breakdown`의 `gold`, `pred`에 실행 오류 분류별 문항 수를 기록한다. `run_meta.json`의 `clickhouse_settings_modes`에는 호스트별 유효 모드(`send` 또는 `none`)를 저장한다. 웹 답안지에서 오류 분류를 선택하면 해당 정답·예측 실행 실패 문항만 표시한다. 문항 상세에는 코드, 오류 이름과 메시지를 표시한다.

`leakage`에 `checked_traces`, `hits`, `truncated_traces`를 기록한다. `leakage.json`은 트레이스 문항 ID, 골든셋 문항 ID, 도구 이름, 160자 이내의 일치 구간을 저장한다. 평가가 끝나면 저장된 도구 응답을 전체 골든셋의 정답 SQL과 대조한다. `llm_only` 실행에 저장된 `run_sql` 응답도 대조 대상이다. 소문자 변환, 주석 및 식별자 인용부호 제거, 공백 축약을 적용한 뒤 40자 이상인 정답 SQL이 나타나는지 검사한다. 잘린 응답은 파일에 남은 범위를 검사한다.

## 4. 채점 규칙

### 4.1 실행 (ClickHouse)
- `clickhouse-connect`의 HTTP 인터페이스를 사용한다. `clickhouse.settings_mode`와 호스트별 `settings_mode`는 `auto`(기본), `send`, `none`을 지원한다. `send`는 `readonly=1`, `max_execution_time`(기본 30초), `max_result_rows`(기본 100000), `timeout_overflow_mode=throw`, `result_overflow_mode=throw`, `wait_end_of_query=1`을 적용한다.
- `none`은 쿼리 실행 전 `SELECT getSetting('readonly')`가 1 이상인지 확인한다. 드라이버의 자동 설정을 포함한 쿼리별 설정은 전송하지 않으며 `send_receive_timeout`을 적용한다. 스트리밍 결과는 최대 행 수보다 한 행 더 읽어 초과를 오류로 기록한다. `auto`는 `send`로 시작하고, 쿼리 설정이 읽기 전용 오류로 거부되면 같은 호스트의 계정을 확인한다. 읽기 전용인 경우에만 `none`으로 전환하고 원래 쿼리를 한 번 다시 실행한다. `readonly=2` 계정에서는 서버의 `readonly` 값을 유지하고 다른 실행 설정은 전송한다.
- 정답과 예측 모두 실행 전에 단일 읽기 전용 SELECT/WITH 쿼리인지 확인한다. 가드 실패는 `guard`로 분류한다.
- `clickhouse.use_env_proxy`(기본 true)와 호스트별 덮어쓰기를 지원한다. false는 드라이버에 직접 연결 풀을 전달한다. 기본 모드는 드라이버가 HTTP/HTTPS 프록시와 `NO_PROXY`를 해석한다.
- gold와 pred는 **같은 evaluate 실행 안에서** 실행한다 (데이터 변동 영향 최소화). gold 결과는 run 내에서만 캐시.
- 정답 실행 실패는 `gold_error`로 기록하고 EX 분모에서 제외한다. 요약·보고서에 채점 불가 문항 수를 별도로 집계한다.
- `nlb ch-check`와 웹의 **ClickHouse 점검**은 호스트별 접속 프로필, 프록시 사용 여부, 서버 식별 정보와 읽기 전용 값, 설정 전송 결과, 앞 N개 정답 SQL의 결과와 한국어 안내를 보여준다.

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
| **R-VES** | 채점 대상 전체의 문항별 효율 보상 평균 × 100 (0–125점) |
| 도구 사용 효율 | 도구 및 LLM 호출 수의 평균·p50·p90, 도구별 총 호출 및 사용 문항 비율, 최대 단계 도달률, 호출 횟수별 EX |

지표는 전체·난이도별·`db_host`별로 산출한다. EX에는 Wilson 95% 신뢰구간을 표시한다. Benchmark Index의 근사 95% 신뢰구간에는 난이도 가중치에 따른 Kish 유효 표본 크기를 적용한다.

- **R-VES**는 EX 정답 문항에서만 정답 SQL과 예측 SQL을 교대로 실행한다. 기본값은 각각 3회이며 `scoring.ves.repeats`로 1–10회 범위에서 설정한다. 두 SQL의 중앙값 모두에 서버 응답의 `elapsed_ns`를 사용할 수 있으면 서버 시간을 쓰고, 하나라도 없으면 모든 표본의 클라이언트 시간을 사용한다. 같은 평가 워커 안에서 순서대로 실행하며 읽기 전용 가드, 실행 시간·행수 제한을 적용한다. 서버가 `use_query_cache=0`을 거부하면 해당 설정 없이 재시도한다. 스냅샷으로 정답 여부를 채점한 경우에도 시간은 ClickHouse에서 측정한다.
- 정답/예측 중앙값 비율이 2, 1, 0.5, 0.25 이상이면 각각 1.25, 1.0, 0.75, 0.5를 부여하며 0.25 미만은 0.25를 부여한다. 예측 중앙값이 0 이하면 비율 2로 기록한다. 오답, 미제출, 오류, 시간 측정 실패는 보상 0이며 정답 오류·스냅샷 정답 누락은 분모에서도 제외한다. Benchmark Index는 난이도 가중 EX로 산출한다.
- **도구 사용 효율**은 기록된 호출을 집계한다. 최대 단계 도달률은 종료 사유가 있는 예측을 분모로 삼는다. 호출 구간별 EX는 0, 1–2, 3–5, 6+ 호출로 나눈다. 공식 트랙의 LLM 단독 실행은 도구 지표에 ‘–’를 표시하고 LLM 호출을 집계한다. 실행 허용 트랙에서는 문항당 평균 `run_sql` 호출 수와 정책 차단 수를 추가로 집계한다. 종료 사유가 없는 이전 실행은 최대 단계 도달률에 ‘–’를 표시한다.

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
  - MCP 클라이언트: 공식 `mcp` Python SDK로 OpenMetadata MCP 서버에 연결한다. Streamable HTTP와 SSE를 지원하고 Bearer JWT를 사용한다 (§13.3). `list_tools()` 결과를 LLM tool 스키마로 변환한다.
  - 루프: LLM → tool_call → MCP 실행 → 결과 반환, 최대 `max_steps`(기본 15)회. 종료는 LLM이 내장 툴 `submit_sql(sql)`을 호출할 때. 마지막 응답에 ```sql 블록만 있으면 그것도 추출.
  - MCP의 쿼리 실행 및 변경 계열 도구는 기본 차단 규칙을 적용한다. `mcp.tool_denylist`로 추가 차단하고 `mcp.tool_allowlist`로 허용 목록을 지정할 수 있다.
- LLM 어댑터: 사내 **LiteLLM 프록시**(OpenAI 호환 API) 경유. `openai_compat` 어댑터 하나로 모든 모델을 호출하고, 모델 구분은 LiteLLM의 model alias로 한다. 응답의 `usage`로 토큰 집계.
- 기본 시스템 프롬프트는 `prompts/*.md`의 읽기 전용 항목으로 제공한다. 사용자 프롬프트는 웹 라이브러리에서 새로 만들거나 기본 항목을 복제해 관리한다.

- 기본이자 공식 벤치마크인 `no_exec` 트랙에서는 모델에 DB 실행 도구를 제공하지 않는다. 선택적 `exec` 트랙에서는 `llm_only`와 `llm_mcp`가 공통 도구 루프에서 `run_sql(sql, db_host?)`을 사용한다. 풀이용 계정으로 해당 문항의 호스트에만 연결한다. 채점에는 기존 채점용 계정과 EX를 적용한다.
- SQL 정책은 단일 문장 가드와 ClickHouse 구문 트리를 사용한다. SELECT와 읽기 전용 EXPLAIN, DESCRIBE, SHOW TABLES, SHOW CREATE TABLE을 허용한다. 변경 문장과 `SETTINGS`, `INTO OUTFILE` 및 `numbers`, `values` 이외의 테이블 함수를 차단한다. 도구가 결과 형식을 정하므로 쿼리에 명시한 `FORMAT` 절도 차단한다.
- 기본 제한은 문항당 실행 5회, 미리보기 20행, 실행 10초, 결과 10,000행이다. 응답은 컬럼과 타입, 길이를 제한한 값, 전체 행 수를 4,000자 이내로 반환한다. 정책 차단은 실행 예산을 소비하지 않으며 모든 요청은 단계 제한에 포함된다. 쿼리별 설정을 보낼 때 읽기 행 및 바이트 상한을 추가할 수 있다. 적용 모드가 `none`이면 서버 계정의 실행 제한을 사용하며, 클라이언트는 실행 제한에 5초를 더한 타임아웃과 결과 행 제한을 적용한다.
- `run_meta.json`과 `summary.json`에 `track`과 `exec_limits`를 보존하고 실제 쿼리 설정 모드를 호스트별로 기록한다. 기존 실행은 `no_exec`으로 읽는다. 트레이스에는 다른 도구와 같은 방식으로 SQL 인자와 응답을 저장하며 실행 상태, 행 수와 소요 시간을 추가한다.

### 5.3 평가 단위와 프롬프트
- 평가 대상 = **시스템** = (모델, 시스템 프롬프트, 툴 구성, 파라미터) 묶음. 프롬프트는 시스템의 일부로 함께 평가된다.
- 모델 간 비교 시에는 프롬프트·툴·파라미터를 고정하고 모델만 바꾼다. 프롬프트 비교 시에는 반대로 모델을 고정한다.
- 프롬프트/설정이 바뀌면 다른 시스템 버전으로 취급 (summary에 프롬프트 해시, config 스냅샷 기록 → 대시보드에 표시).
- 프롬프트에 골든셋 문항·정답을 few-shot으로 넣지 않는다. 프롬프트 튜닝은 골든셋의 dev 분할(`dataset.split`)에서만 하고, 최종 점수는 test 분할로 보고한다.

- 참조는 `prompts/llm_only.md` 같은 파일 경로, `user:<id>@<version>`, `user:<id>`를 지원한다. 마지막 형식은 실행 준비 시 최신 버전으로 고정한다. 실행별 `prompt.md`에 실제 사용한 UTF-8 템플릿 원문을 보존한다. `run_meta.json`에는 `prompt: {ref, resolved_version, sha256, name}`, 같은 값의 `prompt_hash`, 적용한 `reference_date`를 저장한다. 이어하기는 저장된 원문과 기준일을 사용한다.
- 템플릿의 `{db_host}`, `{reference_date}`는 한 번에 치환한다. 기준일이 비어 있으면 해당 변수는 그대로 두고 경고한다. LLM 단독 템플릿의 기존 `{question}`, `{schema}` 구문을 지원한다. 사용자 템플릿에 이 구문이 없으면 질문과 설정된 스키마가 생성 요청에 별도로 포함된다. 다른 중괄호는 보존한다.
- 저장 시 정답, 난이도 등 보호된 변수는 오류로 처리한다. 알 수 없는 변수, 빈 템플릿, 20,000자 초과, SQL 반환 방식 또는 `submit_sql` 지시 누락은 경고한다. 실행 지시는 정보로 표시한다. 저장할 때와 실행을 시작할 때 설정된 골든셋을 대조해 그대로 포함된 질문, 공백과 대소문자를 정규화한 정답 SQL, 40자 이상 일치하는 정규화된 구간을 검사한다. 유출이 의심되면 버전에 표시하고 해당 실행 메타데이터, 원장, 리더보드에도 기록한다.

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

웹의 **짝 비교**는 ID, 질문, 호스트가 같고 두 실행에서 모두 채점된 문항을 사용한다. A만, B만, 둘 다 정답, 둘 다 오답의 수와 A−B의 EX 차이, exact McNemar p값, 10,000회 짝지은 부트스트랩의 95% 구간을 표시한다. 실행을 세 개 이상 선택하면 처음 선택한 실행을 기준으로 삼는다. 답안지에서 A 또는 B만 맞힌 문항을 좁힐 수 있으며 Markdown 내보내기에 짝 비교가 포함된다. ID가 같고 질문이나 호스트가 바뀐 문항은 문항 세트 경고에 집계한다.

### 6.3 단일 실행 보고서와 원장
- CLI와 웹은 평가 완료 후 `runs/<id>/report.html`과 `report.md`를 생성한다. HTML은 오프라인 대시보드의 스타일과 운영체제 테마를 사용한다. 두 보고서에 시스템과 재현성 정보, 정확도와 효율 지표, 난이도·호스트별 집계, 오류 유형, 도구별 사용량과 호출 구간별 EX를 표시한다. HTML에는 오답·오류 문항의 질문, 정답 SQL, 예측 SQL과 사유를 추가한다. Markdown은 집계만 담는다.
- 저장된 도구 응답에서 정답 SQL을 발견하면 웹 답안지와 두 보고서에 해당 트레이스의 문항 수를 표시한다. 웹에서는 일치한 문항과 도구 및 SQL을 펼쳐 볼 수 있다. 트레이스 잘림은 검사 결과에 함께 표시한다.
- 실행 목록, 실행 상세, 보고서와 원장은 실행 허용 트랙에 배지를 표시한다. 트랙이 다른 실행의 비교에는 순위 비교 경고를 표시하며 짝 비교 통계도 제공한다.
- 같은 상위 경로의 `ledger.jsonl`에 파일 잠금을 사용해 완료 시각, 실행·데이터 식별 정보, 주요 지표를 추가한다. 재채점 항목은 `reeval: true`를 기록한다. 조회는 실행 ID마다 마지막 항목을 선택하고 완료 시각 내림차순으로 정렬한다.
- 보고서 및 원장 저장 실패는 평가 결과를 보존하고 로그와 웹에 경고를 남긴다. `nlb report-run <run_dir>`로 이전 실행의 보고서를 다시 생성할 수 있다. 원장은 평가 완료 때 기록한다.

## 7. CLI
```
nlb validate   --config cfg.yaml                    # 골든셋 스키마 검사 + gold SQL 실행 가능 여부 점검
nlb generate   --config cfg.yaml --system NAME [--run-id ID] [--resume] [--limit N]
nlb evaluate   --config cfg.yaml --run runs/<id>
nlb run        --config cfg.yaml --system NAME      # generate + evaluate
nlb ch-check   --config cfg.yaml [--host HOST] [--sample N]
nlb dataset show [--config cfg.yaml] [--settings PATH]
nlb dataset pin-ids [--config cfg.yaml] [--settings PATH]
nlb serve      [--config cfg.yaml] [--settings PATH]
nlb compare    RUN_A RUN_B [--seed N] [--json]
nlb leak-scan  RUN_DIR [--config cfg.yaml] [--settings PATH]
nlb report     --runs runs/* --out reports/dashboard.html
nlb report-run runs/<id>
nlb judge RUN_DIR [--model ID] [--limit N]
nlb ledger     [--runs-dir runs] [--csv reports/ledger.csv]
nlb prompts    list | show REF | export REF -o FILE | import FILE --name NAME --kind KIND | lint REF_OR_FILE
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
  settings_mode: auto          # auto | send | none
  use_env_proxy: true
scoring:
  float_tol: 1.0e-6
  strict_order: auto           # auto | always | never
  difficulty_weights: {easy: 1, medium: 2, hard: 3}
  ves: {enabled: true, repeats: 3}
systems:
  - name: gpt-x+om
    type: llm_mcp
    llm: {provider: openai_compat, base_url: ${LITELLM_BASE_URL}, api_key: ${LITELLM_API_KEY}, model: gpt-x, temperature: 0}
    mcp: {url: ${OM_MCP_URL}, token: ${OM_TOKEN}, transport: auto, use_env_proxy: true}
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

## 12. 웹 UI (`nlb serve`)

### 12.1 범위
- 혼자 쓰는 로컬 앱. `127.0.0.1`에만 바인딩, 로그인 없음.
- 기능: 웹 평가와 실시간 진행 확인, 결과 조회·비교, 설정된 골든셋 열람·편집. 사람 재채점과 파일 업로드는 범위 밖.
- 스택: FastAPI + uvicorn, 프런트는 빌드 없는 vanilla JS/CSS 정적 파일. 외부 CDN 없음 (폰트도 로컬 번들).
- 원천 데이터는 계속 `runs/` 파일. 웹은 별도 DB 없이 파일을 읽고, 실행 중 상태만 메모리에 둔다.

### 12.2 백엔드
- `nl2sql_bench/web/app.py` (`create_app(config_path, runs_dir)`), `web/jobs.py` (작업 실행기), `web/static/` (프런트).
- 작업 실행기: 한 번에 1개 작업만 실행하고 나머지는 대기열. 작업 = generate → evaluate (`nlb run`과 동일 경로 재사용). evaluate는 스레드로 실행.
- 진행 이벤트: `generate`/`evaluate`에 선택적 `on_progress` 콜백 추가 (문항 1개 끝날 때마다 `{phase, id, status, ex?, done, total}`). 웹은 이를 SSE로 흘린다.
- 취소: 생성 단계는 asyncio 취소 → 이미 기록된 predictions는 남고 `--resume`으로 이어갈 수 있음. 평가 단계는 `concurrency`까지 문항을 병렬 채점하며, 취소 요청 시 새 문항 제출을 중단하고 진행 중인 문항의 채점을 마친다.
- 서버 재시작 시 실행 중이던 작업은 `interrupted`로 표시 (run 디렉터리에 `job.json` 상태 기록).

API (쓰기 요청은 `X-NLB: 1`과 localhost Host 헤더를 확인):
| Method | Path | 내용 |
|---|---|---|
| GET | `/api/setup` | 시스템 목록, 골든셋 요약, 미설정 항목(`missing`). `status_only=true`는 미설정 항목만 조회 |
| GET | `/api/runs` | run 목록: run_id, system, 상태(queued/running/done/failed/cancelled/interrupted), 시작 시각, 핵심 지표, 마지막 진행 현황 |
| POST | `/api/runs` | 실행 시작 `{system, run_id?, difficulty?, limit?, ids?, resume?}` → `{run_id, job_status}` |
| POST | `/api/runs/{id}/cancel` | 취소 |
| POST | `/api/runs/{id}/evaluate` | 재채점만 다시 실행 |
| GET | `/api/runs/{id}` | summary + run_meta(마스킹) + job 상태 + 모델 별칭. `?sheet=true`이면 답안지 문항, 난이도 순서, 예측 파일 유무 포함 |
| DELETE | `/api/runs/{id}` | 대기·진행 중이면 409. 그 외에는 실행 폴더를 `runs/.trash/<id>-<YYYYMMDD-HHMMSS>/`로 이동하고 204 반환 |
| GET | `/api/runs/{id}/prompt` | 실행에 보존된 프롬프트 원문과 버전 정보 |
| GET | `/api/runs/{id}/report.html`, `/api/runs/{id}/report.md` | 실행 폴더의 보고서 읽기 전용 제공 |
| GET | `/api/runs/{id}/events` | SSE: 진행 이벤트 (접속 시 현재까지의 상태 스냅샷 먼저 전송) |
| GET | `/api/runs/{id}/items?qid=…` 또는 `/api/runs/{id}/items/{qid}` | 문항 상세: 질문, gold/pred SQL, gold/pred 실행 요약, 판정 사유, trace 요약(툴 호출 순서·인자·결과 앞부분). `live=true`이면 진행 중인 실행의 현재 예측을 조회 |
| GET | `/api/compare?runs=a,b,c` | 리더보드, 난이도별 집계, 오류 유형, 문항×run 매트릭스와 짝 비교 |
| GET | `/api/ledger` | 실행별 최신 원장 기록. 현재 골든셋과 해시가 다른 실행 및 최신 기록과 스냅샷이 다른 실행 표시 |
| GET, POST | `/api/golden` | 골든 문항, 배지, 파일 리비전, 검증 오류 조회 및 문항 추가 |
| GET, PUT, DELETE | `/api/golden/{id}` | 문항 상세와 스냅샷 결과 조회, 편집, 삭제 |
| GET | `/api/golden/{id}/history` | 실행별 판정과 예측 SQL 조회 |
| POST | `/api/golden/format`, `/api/golden/run-sql`, `/api/golden/refresh` | ClickHouse SQL 정렬, 읽기 전용 시험 실행, 변경 문항 스냅샷 갱신 |
| GET, POST | `/api/prompts` | 기본 및 사용자 프롬프트 조회, 사용자 프롬프트 등록. `path`를 주면 해당 참조를 조회 |
| PUT, DELETE | `/api/prompts/{id}` | 새 버전 저장 또는 보관. `DELETE /api/prompts/{id}/purge?confirm=true`는 참조가 없는 보관 항목 영구 삭제 |
| POST | `/api/prompts/lint` | 입력 템플릿 검사 결과와 표본 호스트·기준일 미리보기 |
| GET, PUT | `/api/settings/defaults` | 실행 기본값 조회, 프롬프트 참조와 데이터 기준일 변경 |
| GET, PUT | `/api/settings/dataset` | 골든셋 경로와 필드 매핑의 유효값 및 출처 조회, 덮어쓰기 저장 |
| POST | `/api/settings/dataset/check` | 입력한 경로와 매핑으로 JSONL을 확인하고 파일 통계와 오류 반환 |
| GET | `/api/export?runs=...&format=xlsx\|csv` | 파일 다운로드 (report/export.py 재사용) |

### 12.3 디자인 방향: "채점 답안지"
주제는 사람이 시험지를 채점하는 일이다. 한국 OMR 답안지의 연분홍 괘선과 선생님의 빨간 펜 채점(정답 ○, 오답 빗금 ╱)을 시각 언어로 쓴다. 이 은유는 **문항 매트릭스 한 곳**에만 강하게 쓰고 나머지는 조용한 업무 도구로 둔다.

색 (토큰):
| 이름 | 값 | 용도 |
|---|---|---|
| `--paper` | `#FCFCFD` | 배경 (차가운 흰색, 크림색 금지) |
| `--rule` | `#EFB7AF` | OMR 괘선·버블 테두리, 표 구분선(약하게) |
| `--rule-soft` | `#F8E1DD` | 답안지에서 마우스를 올리거나 선택한 행, 채점 대기 버블 채움 |
| `--ink` | `#1E2230` | 본문, 사인펜 마킹 |
| `--grader` | `#D3263A` | 채점 빨간 펜: ○/╱ 마크, 오답 강조, 주요 버튼 |
| `--muted` | `#6B7080` | 보조 텍스트 |
(성공에 초록을 쓰지 않는다. 정답·오답 모두 빨간 펜으로, 모양(○ vs ╱)으로 구분 + 텍스트 대체 제공. 회색 점선 버블에는 오류를 ×, 미제출을 짧은 가로선으로 표시한다.)

상단 테마 버튼으로 **시스템 → 라이트 → 다크**를 순환한다. 선택은 `localStorage`의 `nlb-theme`에 저장하고, 기본값인 시스템은 `prefers-color-scheme`을 따른다. 페이지는 CSS를 불러오기 전에 저장된 선택을 적용한다. 다크 테마는 `--paper: #15171E`, `--ink: #E7E8EE`, `--muted: #9BA1B0`, `--rule: #7A3F3A`, `--rule-soft: #2A1E21`, `--grader: #FF5B6B`를 사용한다. 주요 버튼의 글자는 두 테마 모두 `--paper`를 사용한다. 오프라인 대시보드는 운영체제 테마를 따른다.

실행 답안지와 비교 매트릭스의 행은 `--rule`을 배경색과 반씩 섞은 1px 선으로 구분한다. 선택한 행의 왼쪽에는 2px `--grader` 선을 표시한다.

글꼴: IBM Plex Sans KR (UI 전체, 400/500/600) + IBM Plex Mono (SQL과 숫자 지표만). woff2를 `web/static/fonts/`에 번들 (OFL, 라이선스 파일 포함). 크기 단계: 13 / 15(본문) / 18 / 24 / 36. 지표 숫자는 `font-variant-numeric: tabular-nums`.

레이아웃: 왼쪽 260px 목록 + 오른쪽 작업 영역. 좌측 정렬. 카드 그리드 금지 — 구역은 여백과 얇은 `--rule` 선으로 나눈다. 모서리 반경은 버블(원)과 버튼(4px)만.

```
┌──────────────┬──────────────────────────────────────────────────────┐
│ NL2SQL 채점   │  [새 평가]  [결과 비교]                                │
│              │                                                      │
│ 실행 기록      │  ── 새 평가 ────────────────────────────────────────  │
│ ● gpt-x+om   │  시스템  [gpt-x+om ▾]   난이도 [전체 ▾]  문항 수 [   ]  │
│   진행 중 41% │  문항 ID [q0001, q0007 …]      [ ] 이어서 실행         │
│ ○ claude+om  │                                     [평가 시작]        │
│   83.3 · 완료 │                                                      │
│ ○ gpt-x-only │  ── 답안지 (진행 중) ────────────────────────────────  │
│   54.2 · 완료 │  easy   ○ ○ ╱ ○ ◌ ◌ ◌ ◌ ◌ ◌ ◌ ◌                    │
│              │  medium ○ ╱ ◐ ◌ ◌ ◌ …    (◐ 생성됨·채점 대기, ◌ 대기) │
│ [비교할 run    │  hard   ◌ ◌ ◌ ◌ …                                   │
│  체크 → 비교] │  41/120 · 정답 32 · 오답 7 · 오류 2   [취소]          │
└──────────────┴──────────────────────────────────────────────────────┘
```
결과 비교 화면: 상단 리더보드 표(Benchmark Index 크게, EX±CI, 유효 SQL, p50, 평균 토큰, 프롬프트 해시) → 난이도별 정확도 막대 → **답안지 매트릭스**(행 = 문항, 열 = run, 셀 = ○/╱/회색 점선, 필터: 난이도·호스트·모두 오답·한 run만 정답) → 셀 클릭 시 오른쪽 상세 패널(gold/pred SQL 나란히, 결과 행 수, 사유, 툴 호출 타임라인).

실행 화면에는 Benchmark Index와 R-VES, 호출 효율, **보고서** 링크와 **요약 복사**를 표시한다. **삭제**는 대기·진행 중에는 비활성화하며 확인을 거쳐 실행 폴더를 옮긴다. 실행 목록, 비교, 웹 기록에는 실제 실행 폴더가 있는 항목만 표시한다. `.trash`는 제외하며 원장 파일은 보존한다. 비교 리더보드에는 R-VES, 평균 도구 호출, 최대 단계 도달률을 표시한다. 결과 비교와 **기록**에서는 현재 데이터 해시가 다른 실행을 ‘골든셋 다름’으로 표시한다. 기록에서 최신 실행과 스냅샷이 다르면 ‘스냅샷 다름’을 표시한다.

사이드바의 **선택한 실행 삭제**에는 선택한 항목 중 대기·진행 중이 아닌 실행의 수를 표시한다. 한 번 확인한 뒤 기존 삭제 API를 실행별로 순차 호출한다. 완료 후 목록을 갱신하고 선택을 해제하며, 실패 건수는 버튼 아래에 표시한다. 열어 둔 실행을 삭제하면 목록의 첫 실행을 열고, 목록이 비어 있으면 **기록**을 연다. **선택한 실행 비교**는 채점 결과가 있는 항목을 사용한다.

움직임: 진행 중 답안지에서 문항이 채점될 때 빨간 펜 마크가 그려지는 한 가지 (SVG stroke-dashoffset 250ms). 그 외 등장 애니메이션 없음. `prefers-reduced-motion`이면 즉시 표시.

문구 원칙: 버튼은 동작 그대로 ("평가 시작", "취소", "다시 채점", "XLSX 내보내기"). 오류는 무엇이 잘못됐고 어떻게 고치는지 (예: "LITELLM_API_KEY가 비어 있습니다. .env에 값을 넣고 서버를 다시 시작하세요."). 빈 상태는 다음 행동을 안내 ("아직 실행 기록이 없습니다. 왼쪽 위에서 첫 평가를 시작하세요.").

품질 기준: 키보드로 모든 조작 가능, 포커스 링 보임(`--grader` 2px), 버블에 `aria-label`("q0007 오답, 값 불일치"), 대비 WCAG AA, 1024px 이하에서 왼쪽 목록은 상단 드롭다운으로 접힘. 2000문항 × 10 run 매트릭스도 끊김 없이 (가상 스크롤 또는 페이지).

### 12.4 프롬프트 라이브러리

- 상단 **프롬프트** 탭에서 기본, 내 프롬프트, 보관함을 조회한다. 편집기는 줄 번호, 변수 강조, 글자 수와 예상 토큰 수, 실시간 검사 및 미리보기를 제공한다. 사용자는 버전 메모를 남기고 이전 버전과 줄 단위로 비교할 수 있다.
- 실행 화면과 단일 실행 HTML 보고서의 **프롬프트 보기**에서 저장된 템플릿을 연다. 결과 비교는 실행별 프롬프트 이름과 버전을 표시한다. 서로 다른 프롬프트를 사용한 두 실행을 고르면 **프롬프트 비교**에서 줄 단위 차이를 보여준다.

### 12.5 골든셋 편집기

- 상단 **골든셋** 탭의 왼쪽에는 ID·난이도·DB 호스트·질문과 정답 스냅샷 및 판정 배지를 표시한다. ID·질문·SQL 부분 검색과 난이도·호스트 필터를 적용한다. `/`는 검색에 포커스를 옮기고 ↑/↓와 Enter로 문항을 선택한다.
- 오른쪽에서 질문, 난이도, DB 호스트와 SQL을 편집한다. 추가 JSON 필드는 읽기 전용으로 표시한다. SQL 편집기는 IBM Plex Mono와 줄 번호, 로컬 구문 강조를 사용하며 Tab은 스페이스 두 칸을 입력한다. **정렬**은 sqlglot의 ClickHouse 방언을 사용한다.
- 결과 영역은 활성 스냅샷의 앞 20행, 전체 행 수, 실행 시각과 스냅샷 ID를 표시한다. **실행해 보기**는 기존 제한이 적용된 읽기 전용 실행기로 SQL을 두 번 실행한다. 최상위 `ORDER BY` 유무, 실행 시간, 반복 실행 결과 차이, 변동 함수와 행 수 경고를 표시한다. **이 문항 기록**에는 실행별 판정과 펼쳐 볼 수 있는 예측 SQL이 있다.
- 저장하지 않은 변경은 문항과 탭에 ●로 표시한다. 화면 이동·문항 변경·다시 불러오기 전에 확인을 받고, 마지막 수정 이후 실행에 성공하지 않았으면 저장에도 확인을 받는다. ID가 고유한 문항을 추가할 수 있고 삭제는 확인 후 실행한다.

## 13. 웹 설정: 모델·MCP 선택 (Open WebUI 방식)

### 13.1 개념
- 웹에서는 YAML의 `systems` 대신 **평가 시점에 조합**한다: 모델(OpenAI 호환 연결 + 모델 ID + 파라미터) × 허가한 MCP 서버·도구 × 프롬프트 × 문항 세트. 이 조합을 "실행 사양(run spec)"이라 부르고 run_meta.json에 스냅샷으로 남긴다.
- YAML `systems`는 CLI용으로 유지한다. CLI도 `nlb run --model <conn>/<model> --mcp <server>[,<server>] --preset <name>`로 같은 사양을 쓸 수 있게 한다.
- MCP를 하나도 고르지 않으면 `llm_only` (베이스라인), 하나 이상이면 `llm_mcp`.

### 13.2 설정 저장소 `.nlb/settings.json`
- 위치: `--settings` 옵션, 기본 `<프로젝트>/.nlb/settings.json`. 디렉터리 700, 파일 600으로 생성. `.gitignore`에 `.nlb/`.
- 원자적 쓰기(임시 파일 → rename). 스키마 `version: 1`.
```json
{"version": 1,
 "connections": [{"id": "litellm", "name": "사내 LiteLLM", "base_url": "http://...:4000/v1",
                  "api_key": "sk-... 또는 ${LITELLM_API_KEY}", "enabled": true,
                  "model_ids": [], "prefix_id": "", "headers": {}, "use_env_proxy": true}],
 "mcp_servers": [{"id": "openmetadata", "name": "OpenMetadata", "url": "http://.../mcp",
                  "auth": "bearer", "token": "... 또는 ${OM_TOKEN}", "enabled": true,
                  "transport": "auto", "use_env_proxy": true,
                  "default_tools": ["search_metadata", "get_entity_details"]}],
 "defaults": {"temperature": 0, "max_tokens": null, "prompt_llm_only": "prompts/llm_only.md",
              "prompt_llm_mcp": "prompts/llm_mcp.md", "reference_date": "",
              "max_steps": 15, "item_timeout_s": 300}}
```
- 비밀값(`api_key`, `token`)은 API 응답에서 절대 원문을 보내지 않는다: `{"set": true, "env": "LITELLM_API_KEY"|null}` 형태. 수정 시 빈 값 = 기존 값 유지, `${VAR}` = 환경변수 참조.
- 설정 저장, YAML 로드와 인증 헤더 생성 시 API 키와 MCP 토큰의 앞뒤 공백 및 짝이 맞는 바깥 따옴표 한 쌍을 제거한다. MCP 토큰은 대소문자와 관계없이 앞의 `Bearer `도 제거한다. 내부 스페이스와 줄바꿈은 제거 후 토큰 문자 집합(`[A-Za-z0-9._~+/=-]`)에 맞을 때만 정리한다. 환경변수 참조는 값을 해석한 뒤 적용한다.
- 첫 실행 시 settings.json이 없으면 YAML config의 기존 `systems`에서 연결·MCP를 가져와 초기화(가져오기 1회).
- `clickhouse.default`와 `clickhouse.hosts`에는 웹에서 저장한 접속 프로필 필드만 기록한다. 설정 화면은 골든셋의 호스트와 문항 수, 필드별 유효값의 출처를 표시한다. 비밀번호는 쓰기 전용이며 `${VAR}`를 지원한다. 기본 계정으로 접속하는 경우 설정, 새 평가 확인 단계, `nlb run`, `nlb ch-check`에 안내를 표시한다.
- `solver_clickhouse.default`와 `solver_clickhouse.hosts`는 풀이용 계정을 독립적으로 저장하며 접속 호스트를 지정할 수 있다. 풀이용 프로필은 채점용 설정에서 상속하지 않는다. 점검은 `SELECT 1`과 `getSetting('readonly')`를 확인하고 가능한 경우 `SHOW GRANTS`를 실행한다. 채점용 사용자 이름과 같거나, `readonly=0`이면서 SELECT 및 SHOW를 넘는 권한이 확인되면 경고를 표시한다.
- `dataset`은 `path`와 `field_map`을 저장한다. 웹과 CLI는 경로와 매핑을 필드별로 설정 → YAML 순으로 찾는다. 매핑이 양쪽에서 비어 있으면 내부 필드명을 사용한다. 각 작업은 경로의 `~`와 `${VAR}`를 해석하고 JSONL을 다시 읽는다. 설정의 **골든셋** 섹션은 값과 출처를 표시한다. **확인**은 저장 없이 문항 수, ID가 없는 문항 수, 난이도 분포, 호스트 수, 해시, 수정 시각과 처음 세 개의 파싱 오류를 반환한다. `nlb serve`는 초기 설정과 YAML 없이 시작할 수 있다. 골든셋 경로나 ClickHouse 프로필이 비어 있으면 각각의 설정으로 이동할 수 있는 안내를 표시한다. 골든셋을 열 수 없으면 새 평가를 차단한다.

- `defaults.prompt_llm_only`와 `defaults.prompt_llm_mcp`는 §5.3의 프롬프트 참조를 받는다. `defaults.reference_date`는 ISO 날짜(`YYYY-MM-DD`) 또는 빈 문자열이다. 설정의 **데이터 기준일**에서 변경한다.
- 사용자 프롬프트는 설정 파일과 같은 디렉터리의 `prompts/<id>.json`에 저장한다. 기본 위치는 `.nlb/prompts/`다. 디렉터리는 700, 파일은 600으로 생성하며 잠금과 원자적 교체를 적용한다. 저장은 버전 목록에 원문, 해시, 생성 시각, 메모를 추가한다. 보관하면 새 평가 선택 목록에서 숨겨지며, 영구 삭제는 보관했고 알려진 실행 디렉터리에 참조가 없을 때 다시 확인한 뒤 수행한다.

### 13.3 연결 관리 (설정 화면)
OpenAI 호환 연결:
- 목록 + 추가/수정/삭제/켜기·끄기. 필드: 이름, Base URL, API Key, 모델 ID 필터(비우면 전체), Prefix ID(선택), 추가 헤더(선택), 시스템 프록시 사용.
- **연결 확인**: `GET {base_url}/models` (timeout 10s) → 성공 시 모델 수와 목록, 실패 시 원인(HTTP 401 → "API Key를 확인하세요", 연결 거부/timeout → "URL에 접근할 수 없습니다") 표시. 결과는 메모리 캐시(5분) + "새로고침".
- 모델 표시 이름: `prefix_id`가 있으면 `prefix/model`.

MCP 서버:
- 필드: 이름, URL, 인증(없음 / Bearer), 토큰, 전송 방식(`auto` / `streamable_http` / `sse`), 시스템 프록시 사용, 켜기·끄기. OpenMetadata 주소의 기본 포트는 `8585`이고, 배포 경로 뒤에 `/mcp`를 붙인다. Bearer 인증에는 개인 액세스 토큰 또는 봇 JWT를 사용한다.
- 토큰을 붙여 넣으면 입력 아래에 토큰 길이를 표시하고, `Bearer `로 시작하면 자동 제거 안내를 함께 표시한다.
- `auto`는 Streamable HTTP를 먼저 시도한다. HTTP 400·404·405·406이나 응답 형식 불일치가 발생하면 같은 주소에서 SSE를 시도한 뒤 필요하면 경로에 `/sse`를 붙인다. 인증, 연결, 시간 초과, TLS 오류가 발생하면 즉시 중단한다. 명시한 전송 방식은 입력한 주소에서 한 번 시도한다.
- 시스템 프록시는 기본적으로 사용한다. OpenAI 호환 연결(`llm`)과 MCP(`mcp`)의 YAML 설정, 웹 설정에서 `use_env_proxy: false`로 끌 수 있다. 모델 목록 확인과 생성, 두 MCP 전송 방식에 각 연결의 설정을 적용한다.
- **연결 확인**: 세션 열고 `list_tools` → 도구 목록 표시. 각 도구: 이름, 설명, 상태(허가 가능 / **차단됨**: 기본 차단 규칙(§5.2) 또는 실행·변경 계열). 체크박스로 `default_tools` 지정. 차단된 도구는 체크 불가 + 사유 표시. 하드 차단은 설정으로 해제할 수 없다.
- 연결에 성공하면 사용한 전송 방식과 최종 URL을 반환하고, 실행의 `run_meta.json`에는 서버별로 두 값을 기록한다. 실패 시 한국어 진단과 자동 모드에서 시도한 전송 방식을 표시한다. CLI에서 `nlb mcp-tools --url URL --token-env VAR`로 독립 점검할 수 있다.
- 웹 연결 확인과 CLI 점검에는 정리된 토큰의 길이와 JWT 형식 여부를 표시한다. JWT 페이로드에서 `exp`가 있으면 로컬 시각으로 표시하고 과거면 `만료됨`을 붙인다. `sub`와 `iss`도 있을 때 표시한다. 이 진단은 서명 검증을 수행하지 않는다.
- `nlb mcp-import-opencode [path]`는 OpenCode 설정에서 원격 MCP 서버의 URL과 `headers.Authorization`을 가져온다. JSONC의 `//` 줄 주석을 지원하며 `{env:VAR}`는 `${VAR}`로 저장한다. 전송 방식은 `auto`로 설정하고 같은 ID는 건너뛴다. CLI 출력에서는 토큰을 마스킹한다.

### 13.4 새 평가 흐름
한 화면, 위에서 아래로 4단계(순서가 있는 과정이므로 번호 사용):
1. **모델**: 켜진 연결들의 모델을 연결별 그룹으로 검색 가능한 선택창. 파라미터: temperature, max_tokens, (고급) seed, max_steps, 문항별 timeout. 실행 유형에 맞는 기본·사용자 프롬프트 선택, 최신 또는 특정 버전 지정, 미리보기.
2. **MCP 허가**: 켜진 MCP 서버 체크박스. 서버를 펼치면 도구 체크박스(기본값 = `default_tools`, 차단 도구는 비활성). "MCP 없이 (LLM 단독)" 상태를 명확히 표시.
3. **문항** (§13.5).
4. **확인**: 실행 이름(자동 `모델+MCP서버들`, 수정 가능), 요약(모델, 허가 도구 수, 문항 수·난이도 분포, 프롬프트), **효율(R-VES) 측정**(기본 켜짐, 정답 문항당 양쪽 SQL의 추가 실행 횟수 안내) → **평가 시작**. 시작 직전 서버가 MCP 도구 목록을 다시 확인해 허가 도구가 사라졌으면 오류로 알림.
- 실행 허용 트랙은 확인 단계에서 켜고 문항당 SQL 실행 횟수, 미리보기 행 수와 쿼리 실행 시간을 지정한다. 선택한 모든 문항의 호스트에 사용할 풀이용 계정이 필요하다.
- 지난 실행 화면에 **이 설정으로 다시 실행** → 사양을 폼에 채워 넣음 (연결·도구가 없어졌으면 해당 항목에 경고).

### 13.5 문항 선택: 프리셋 + 빠른 선택
- **프리셋(문항 세트)**: 이름 + 설명 + 규칙. 종류:
  - 내장: `전체`, `스모크 테스트` (난이도별 균등 샘플, 총 10문항, seed 0), `난이도별 균등 샘플` (N과 seed 입력).
  - 사용자 정의: config YAML `question_presets:` 또는 settings.json `question_presets` — `{name, description, ids: [...]}` 또는 `{name, description, rule: {difficulty: [...], db_host: [...], sample: {n, per: difficulty|none, seed}}}`. 웹에서 현재 선택을 "프리셋으로 저장" 가능.
- **빠른 선택** (프리셋 옆 버튼):
  - 이전 실행에서 틀린 문항 (실행 선택, 오답/오류/미제출 체크)
  - 다른 실행과 같은 문항
  - 선택한 실행 모두가 틀린 문항
  - ID 붙여넣기 (쉼표·공백·줄바꿈 구분, 없는 ID는 경고)
- 추가 좁히기: 난이도·DB 호스트 다중 선택 필터는 프리셋 결과에 교집합으로 적용.
- 결과 미리보기: "선택 N문항 · easy a / medium b / hard c" + 처음 몇 문항 목록.
- 실행에는 해석된 **ID 목록 + 프리셋 이름/규칙**을 run_meta에 기록. 비교 화면에서 문항 세트가 다르면 경고 ("공통 문항 87개 기준으로 비교 중").

### 13.6 MCP 여러 서버
- `llm_mcp`는 서버 여러 개를 동시에 연결한다. 도구 이름 충돌 방지: LLM에 노출하는 이름은 `<server_id>__<tool>` (64자 제한, 허용 문자 `[A-Za-z0-9_-]`).
- run_meta에 서버별 허가 도구 목록과 각 서버의 도구 카탈로그 해시를 기록.

### 13.7 골든셋 파일 편집과 감사 기록

- 웹 편집기는 현재 유효한 골든셋 경로와 필드 매핑을 사용한다. 매핑이나 JSONL 검증 오류가 있으면 줄과 필드를 표시하고 파일을 읽기 전용으로 연다. 난이도 선택은 `scoring.difficulty_weights`를 따른다.
- 저장 전 단일 읽기 전용 SELECT/WITH 가드와 ClickHouse 문법을 검사한다. 수정된 줄에는 기존 JSON 키와 순서 및 추가 필드를 유지한다. 나머지 줄의 원본 바이트, UTF-8 BOM과 줄바꿈을 보존한다. 문항 삭제로 줄 번호 기반 자동 ID가 바뀔 경우에는 영향받는 ID를 원래 값으로 명시한다.
- 파일 옆의 잠금 파일을 잡고 읽을 때의 mtime과 SHA-256을 확인한 뒤 임시 파일을 원자적으로 교체한다. 브라우저 탭 세션의 첫 수정에 원본을 `<file>.bak-<YYYYmmdd-HHMMSS>`로 백업하며 최신 10개를 유지한다. 파일을 다른 곳에서 수정했다면 다시 불러와야 한다.
- 설정의 **ID 고정**과 `nlb dataset pin-ids`는 ID가 없는 문항에 현재 줄 번호 기반 ID를 기록한다. 같은 잠금, 변경 확인, 백업, 감사 기록을 적용하고 기존 문항 ID 및 다른 JSONL 내용을 보존한다.
- 설정 파일 옆 `golden-edits.jsonl`에 시각, 경로, 작업, 문항 ID, 변경된 원본 키, 전후 해시와 SQL 변경을 기록한다. 설정에서 읽은 비밀값은 마스킹한다. 기본 경로는 Git이 무시하는 `.nlb/golden-edits.jsonl`이다.
- 변경 후 갱신 버튼은 기존 작업 대기열에서 변경된 문항만 재실행한다. 정답 SQL, 호스트, 데이터베이스가 그대로인 다른 문항의 결과를 이어받고 삭제한 문항은 제외한 새 스냅샷을 활성화한다. 이전 실행의 점수는 그대로 보존한다.

## 14. 정답 결과 스냅샷 (고정 데이터 전제)

평가용 ClickHouse 데이터는 날짜를 포함해 고정되어 있다. 따라서 정답 SQL 실행 결과를 미리 저장하고 채점 기준으로 쓴다. 예측 SQL은 항상 실제로 실행한다.

### 14.1 저장
- 위치: `gold_snapshots/<snapshot_id>/` (`.gitignore`). `snapshot_id` = 생성 시각 `YYYYmmdd-HHMMSS`. `gold_snapshots/current` 파일에 활성 스냅샷 id.
- `manifest.json`: 생성 시각, 골든셋 경로·해시, 문항 수, 성공/실패 수, ClickHouse 호스트별 database, 패키지 버전. 문항별 해시는 SQL 이외의 필드 변경도 골든셋 편집기에서 확인하는 데 사용한다.
- `results.jsonl.gz`: 문항당 1줄 `{id, db_host, database, gold_sql_hash, ok, error, error_type, columns, column_types, rows, row_count, result_hash, order_sensitive, ms, executed_at}`.
- 값은 **타입 보존 인코딩**으로 저장한다 (예: `{"$t":"decimal","v":"1.10"}`, datetime/date/UUID/IPv4/bytes/Array/Tuple/Map/NaN/Inf 포함). 불러온 결과로 비교한 판정이 실시간 실행 결과로 비교한 판정과 항상 같아야 한다.
- `result_hash`에는 정규화된 결과의 순서 포함·순서 무관 해시를 모두 저장한다. `order_sensitive`는 생성 시 설정에 해당하는 해시가 `ordered`인지 나타낸다.
- 결과가 `max_result_rows`를 넘는 정답은 실패로 기록 (골든셋 점검 대상).

### 14.2 사용
- `scoring.gold_source: auto | snapshot | live` (기본 `auto`).
  - `auto`: 활성 스냅샷에 해당 문항이 있고 `gold_sql_hash`와 `db_host`가 일치하면 스냅샷, 아니면 실시간 실행 (결과에 `gold_from: live` 표시, summary에 개수 집계).
  - `snapshot`: 스냅샷에 없거나 해시가 다르면 그 문항은 `gold_missing`으로 채점에서 제외.
  - `live`: 기존 방식.
- summary.json과 run_meta에 `gold_source`, `snapshot_id`, 스냅샷에서 가져온 문항 수를 기록. 비교 화면에서 실행끼리 스냅샷이 다르면 경고.

### 14.3 점검
- `nlb gold snapshot [--ids/--preset]`은 각 정답 SQL을 **두 번** 실행해 스냅샷을 만들고 활성화한다. 두 실행 결과가 채점 규칙에 따라 다르면 `nondeterministic` 경고를 기록한다.
- 정적 점검 경고: 정답 SQL에 `now()`, `today()`, `yesterday()`, `rand*()`, `generateUUID*()` 등 실행마다 달라지는 함수 사용; 결과 0행; 결과 행 수 과다(> 10,000).
- `nlb gold verify`는 스냅샷에서 복원한 결과를 다시 실행한 결과와 비교한다. 생성과 검증 모두 §4.2의 `scoring.strict_order`와 `scoring.float_tol`을 적용한다. 행 순서를 무시하는 문항에서 행 배치만 바뀐 경우에는 변경을 보고하지 않는다.
- `nlb gold status`: 활성 스냅샷 요약, 실패·경고 문항.

### 14.4 결과 미리보기
- results.jsonl에 정답·예측 결과 미리보기 저장: 앞 20행, 셀당 200자 제한, 컬럼 이름·타입 포함 (`gold_preview`, `pred_preview`). 웹 문항 상세에서 두 결과를 나란히 보여주고, 비교 시 매칭된 컬럼 순서로 정렬해 다른 셀을 강조.
- 미리보기는 회사 데이터이므로 `runs/` 안에만 두고 export(XLSX/CSV)에는 `--include-previews`를 줄 때만 포함.

### 14.5 웹
- 설정 탭에 "정답 스냅샷" 섹션: 활성 스냅샷(생성 시각, 문항 수, 실패·경고 수), **스냅샷 만들기**(작업 대기열로 실행, 진행률 표시), **데이터 고정 여부 확인**(verify), 경고 문항 목록(사유별).
- 현재 골든셋과 활성 스냅샷의 파일 경로나 해시가 다르면 설정에 **골든셋 다름**을 표시한다.
- 새 평가 확인 단계에 "정답 기준: 스냅샷 2026-12-11 09:03 (118/120문항)" 표시. 스냅샷이 없으면 "정답 쿼리를 매번 실행합니다. 설정에서 스냅샷을 만들면 채점이 빨라집니다."


## 15. 보조 LLM 판정과 검토

- 기본값은 꺼짐이다. 자동 옵션을 선택한 새 실행은 채점 결과를 저장한 뒤 별도 판정 작업을 실행한다. 기존 실행은 웹의 **LLM 판정 실행** 또는 `nlb judge`에서 지정한다. 모델 레지스트리의 사용 중인 내부 게이트웨이 연결만 사용할 수 있다. 풀이와 판정 모델 ID가 같으면 안내한다.
- 양쪽 SQL 실행이 성공했고 비교 결과가 `row_count`, `column_count`, `order`, `values` 중 하나인 EX 오답만 보낸다. 질문, 기준일, SQL, 비교 사유와 원래 결과 순서의 미리보기, 컬럼 이름·타입, 전체 행 수를 사용한다. 미리보기 기본값은 10행이고 저장된 결과의 범위에서 1–20행을 선택한다. 실행당 기본 상한은 200문항이다.
- 버전이 있는 고정 프롬프트와 온도 0을 쓴다. JSON 판정이 올바르지 않으면 `unclear`로 기록한다. 전송 오류는 한 번 재시도한다. 완료 시 `judge.jsonl`을 교체하고 취소 시 기존 파일을 보존한다. `review.jsonl`은 문항별 최신 검토 결정과 당시 판정을 보관한다. 재채점 이전 판정과 검토는 현재 평가의 집계에서 제외한다.
- 공식 EX의 채점 분모에 대해 `equivalent` 문항 또는 사람이 정답으로 인정한 문항을 각각 더해 보조 EX를 구한다. 검토 일치는 검토 당시 판정이 같은 답을 제안했는지와 사람이 정답을 인정했는지를 비교한다. 보조 EX와 비용은 실행 화면, 단일 실행 보고서, 원장 CSV에 표시한다. 순위는 공식 지표를 사용한다.
