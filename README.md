# NL2SQL Benchmark

사내 골든셋으로 자연어 질문에서 생성한 SQL을 평가한다. ClickHouse에서 실행한 예측 SQL 결과를 정답 결과와 비교하고, 여러 모델의 점수를 오프라인 HTML 대시보드와 CSV·XLSX·JSONL 파일로 확인할 수 있다. [설계 문서](DESIGN.md)

## 1. 사내 PC에 설치

Python 3.12를 설치한 뒤 저장소 루트에서 실행한다. 이후 명령도 같은 디렉터리에서 실행한다.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Windows PowerShell에서는 `py -3.12 -m venv .venv`로 가상환경을 만들고 `.\.venv\Scripts\Activate.ps1`로 활성화한다.

사내 PC에서 인터넷에 접속할 수 없다면 같은 OS와 CPU 아키텍처의 인터넷 연결 PC에서 Python 3.12로 wheel을 내려받는다. 저장소 소스와 `wheelhouse/`를 사내 PC로 옮긴다.

```bash
python -m pip download --dest wheelhouse --only-binary=:all: . 'setuptools>=64' wheel
```

사내 PC에서 가상환경을 만들고 활성화한 뒤 로컬 wheel만 사용해 설치한다.

```bash
python -m pip install --no-index --find-links=wheelhouse -e .
```

## 2. 로컬 설정과 환경변수

```bash
cp configs/example.yaml configs/local.yaml
nlb serve --config configs/local.yaml
```

브라우저에서 `127.0.0.1:8765`를 열고 **설정 → 골든셋**에 실제 UTF-8 JSONL 경로와 파일의 필드명을 입력한다. **확인**에서 문항 수, 난이도 분포, DB 호스트 수, 해시, 수정 시각과 줄 번호 오류를 확인한 뒤 **저장**을 누른다. 문항 ID 필드가 없으면 줄 번호를 기반으로 생성한다.

저장한 경로와 각 필드 매핑은 웹과 CLI에서 YAML 값보다 우선한다. 비운 값은 YAML에서 가져오며, 매핑이 양쪽에서 비어 있으면 `question`, `gold_sql`, `db_host`, `difficulty`, `id`를 사용한다. 절대 경로, `~`, `${VAR}`를 사용할 수 있다. 상대 경로는 명령을 실행한 디렉터리 기준이며, 파일은 각 작업에서 다시 읽는다. `nlb dataset show --config configs/local.yaml`에서 현재 경로와 출처, 문항 수, 난이도와 해시를 확인할 수 있다.

YAML에도 기본 경로와 매핑을 둘 수 있다. 아래 예시의 `question_text`, `reference_sql`, `host`, `level`을 사용할 파일에 맞게 바꾼다.

```yaml
dataset:
  path: data/company_golden.jsonl
  field_map:
    question: question_text
    gold_sql: reference_sql
    db_host: host
    difficulty: level
```

`clickhouse.default`에 포트, 기본 데이터베이스, TLS 사용 여부를 맞춘다. 호스트별 설정이 다르면 골든셋의 `db_host` 값으로 `clickhouse.hosts`의 키를 지정하고 필요한 값만 덮어쓴다. 웹의 **설정 → ClickHouse 연결**에서 같은 항목을 설정할 수 있다. 저장한 웹 설정은 YAML보다 우선하며, 각 필드에 `설정`, `YAML`, `기본값`이 표시된다. 실행할 시스템의 `llm.model`에는 사내 LiteLLM에 등록된 모델 별칭을 입력한다. 아래 명령은 예제의 MCP 시스템 이름인 `gpt-x+om`을 사용한다.

저장소 루트에 `.env`를 만들고 사내에서 발급받은 값으로 설정한다. YAML의 `${VAR}`가 해당 값을 참조하며, 셸 환경변수가 같은 이름의 `.env` 값보다 우선한다.

| 변수 | 값 |
| --- | --- |
| `CH_USER` | 읽기 전용 ClickHouse 사용자 |
| `CH_PASSWORD` | ClickHouse 비밀번호 |
| `LITELLM_BASE_URL` | LiteLLM의 OpenAI 호환 API 기본 URL |
| `LITELLM_API_KEY` | LiteLLM API 키 |
| `OM_MCP_URL` | OpenMetadata의 Streamable HTTP MCP 엔드포인트 URL |
| `OM_TOKEN` | OpenMetadata MCP 인증용 Bearer JWT |

## 3. 첫 실행

1. **골든셋 스키마 확인.** 필수 필드, ID 중복, 난이도와 호스트별 문항 수를 확인하고 오류가 난 줄을 수정한다.

   ```bash
   nlb validate --config configs/local.yaml
   ```

2. **정답 SQL 검증.** `--exec`로 전체 정답 SQL을 ClickHouse에서 실행한다. 실패한 문항 ID와 오류를 확인하고 SQL, 권한 또는 호스트 설정을 수정한 뒤 다시 실행한다.

   ```bash
   nlb validate --config configs/local.yaml --exec
   ```

3. **MCP 도구 확인.** 필요한 메타데이터 조회 도구가 허용되고 쿼리 실행 및 쓰기 도구에 `(hidden)` 표시가 있는지 확인한다. 사내 도구 이름에 맞춰 `mcp.tool_allowlist`와 `mcp.tool_denylist`를 설정한다. `llm_only` 시스템은 이 단계를 건너뛴다.

   ```bash
   nlb mcp-tools --config configs/local.yaml --system gpt-x+om
   ```

4. **5문항 시험 실행.** `runs/smoke-om/`의 `predictions.jsonl`, `results.jsonl`, `summary.json`에서 예측과 채점 결과를 확인한다. `report.html`은 브라우저에서 열 수 있고 `report.md`는 집계 요약을 담는다.

   ```bash
   nlb run --config configs/local.yaml --system gpt-x+om --run-id smoke-om --limit 5
   ```

5. **전체 실행.** 새 실행 ID를 사용하고 `--limit`을 빼면 골든셋 전체를 평가한다.

   ```bash
   nlb run --config configs/local.yaml --system gpt-x+om --run-id full-om
   ```

6. **실행 비교 및 기록 확인.** `--runs` 뒤에 비교할 실행 디렉터리를 나열한다. `nlb ledger`는 실행별 최신 채점 기록을 완료 시각 내림차순으로 표시한다.

   ```bash
   nlb report --runs runs/full-om --out reports/dashboard.html
   nlb export --runs runs/full-om --format xlsx --out reports/raw.xlsx
   nlb ledger
   nlb ledger --csv reports/ledger.csv
   ```

## 4. 모델 비교

비교할 LiteLLM 모델 별칭마다 `systems` 항목을 추가한다. 기존 시스템 항목을 복제하고 `name`과 `llm.model`만 바꿔 프롬프트, 도구, 생성 파라미터가 같도록 한다. 비교 실행 사이에 프롬프트 파일을 수정하지 않는다. 같은 골든셋과 채점 설정으로 각 시스템을 실행하고, 리더보드에서 프롬프트 해시가 같은지 확인한다.

아래는 `gpt-x+om`을 복제해 `model-b+om`을 추가한 경우다. 두 실행에 사용할 ID는 기존 실행과 겹치지 않게 지정한다.

```bash
nlb run --config configs/local.yaml --system gpt-x+om --run-id compare-a
nlb run --config configs/local.yaml --system model-b+om --run-id compare-b
nlb report --runs runs/compare-a runs/compare-b --out reports/comparison.html
```

### 웹에서 평가 및 비교

`nlb serve`를 실행하고 브라우저에서 `127.0.0.1:8765`를 연다. **설정**에서 골든셋 경로와 ClickHouse 프로필을 입력하거나 `--config configs/local.yaml`로 YAML을 지정한다. 모델 연결과 MCP 서버를 추가한 뒤 **연결 확인**으로 모델과 도구를 조회한다. **새 평가**에서 모델, 프롬프트, 허가 도구와 문항을 선택한 뒤 **평가 시작**을 누르면 답안지에 진행 상태가 표시된다.

실행 기록의 **이 설정으로 다시 실행**은 저장된 실행 사양을 새 평가에 채운다. 비교 화면에서는 채점 결과를 살펴보고 매트릭스에서 고른 문항으로 새 평가를 시작할 수 있다. XLSX 통합 문서나 CSV 결과와 요약을 담은 ZIP도 내려받을 수 있다.

**짝 비교**는 두 실행이 모두 채점한 공통 문항의 EX 차이, 95% 구간과 McNemar p값을 표시한다. 세 실행 이상을 고르면 처음 선택한 실행이 기준이다. 답안지를 **A만 정답**이나 **B만 정답**으로 좁히고, 리더보드와 짝 비교를 Markdown으로 내려받을 수 있다.

채점한 실행의 **보고서**는 오프라인 HTML을 연다. **요약 복사**는 Markdown 집계를 클립보드로 복사한다. 상단 **기록**은 최신 채점순으로 실행을 표시한다. 결과 비교와 기록에서 실행에 사용한 골든셋 해시가 현재 파일과 다르면 ‘골든셋 다름’을 표시한다.

평가 후 저장된 MCP 도구 응답에 전체 골든셋의 정답 SQL이 나오는지 검사한다. 일치 내역은 실행의 `leakage.json`과 웹 답안지에서 확인할 수 있다. 이전 실행의 저장된 응답은 `nlb leak-scan`으로 검사한다.

**삭제**한 실행은 `runs/.trash/`로 이동하며, 폴더를 원래 이름으로 `runs/`에 옮겨 복원하거나 해당 폴더를 지워 영구 삭제할 수 있다.

상단 테마 버튼을 누르면 **시스템 → 라이트 → 다크** 순서로 바뀐다. 선택은 브라우저에 저장되며, 기본값인 **시스템**과 `nlb report`의 오프라인 HTML은 운영체제 테마를 따른다.

### LLM 보조 판정과 검토

모델 연결을 **내부 게이트웨이**로 지정한 뒤 **설정 → LLM 판정 (보조)**에서 판정 모델, 미리보기 행 수, 실행당 최대 문항을 선택한다. 결과 데이터 일부가 판정 모델로 전달된다. 자동 판정은 기본으로 꺼져 있으며 새 평가의 확인 단계에서 실행별로 선택할 수 있다.

채점이 끝난 실행에서 **LLM 판정 실행**을 누른다. **LLM 판정: 같은 답**으로 후보를 좁히고 문항 상세에서 **정답 인정** 또는 **오답 유지**를 선택한다. 실행 화면, 단일 실행 보고서와 원장 CSV에서 보조 EX를 확인할 수 있다. 공식 EX와 비교 순위는 원래 실행 결과를 사용한다.

```bash
nlb judge runs/<id> [--model CONN/MODEL] [--limit N]
```

### 웹에서 골든셋 편집

**골든셋** 탭에서 설정된 JSONL의 문항을 검색하고 난이도·DB 호스트로 좁힐 수 있다. `/`로 검색, ↑/↓와 Enter로 문항을 선택한다. 문항을 열면 정답 SQL, 스냅샷 결과의 앞 20행, 문항별 평가 기록을 확인할 수 있다.

**설정 → 골든셋**에서 **ID 고정**을 누르거나 `nlb dataset pin-ids`를 실행하면 현재 줄 번호 기반 ID를 명시적으로 저장한다. 이후 줄을 추가하거나 삭제해도 고정한 ID를 유지한다.

질문, 난이도, DB 호스트 또는 정답 SQL을 수정한 뒤 **실행해 보기**로 읽기 전용 실행 결과와 경고를 확인할 수 있다. **정렬**은 ClickHouse SQL을 포맷한다. 마지막 편집 이후 실행 확인 없이 저장하면 확인 대화상자가 열린다. 문항을 추가할 때는 고유한 ID를 입력한다.

각 브라우저 탭 세션의 첫 수정 시 골든셋 옆에 `.bak-<시각>` 백업을 만들고 최신 10개를 보관한다. 편집 기록은 설정 파일 옆 `golden-edits.jsonl`에 쌓인다. 감사 기록과 백업에도 실제 문항과 정답 SQL이 포함되므로 사내 PC에 보관한다. 다른 프로그램이 파일을 수정했으면 **다시 불러오기**를 누른 뒤 변경을 적용한다.

저장 후 **변경 문항 스냅샷 갱신**으로 수정된 문항의 정답 SQL만 다시 실행할 수 있다. 이전 평가 결과는 당시 골든셋 해시와 함께 남는다.

### 연결, MCP 서버, 문항 프리셋

`nlb serve`는 프로젝트의 `.nlb/settings.json`을 처음 만들 때 YAML `systems`에서 OpenAI 호환 연결과 MCP 서버 설정을 가져온다. 연결과 서버의 ID는 가져온 시스템 이름에서 파생된다. `serve`, `run --model`, `presets`에 `--settings PATH`를 지정하면 같은 별도 설정 파일을 사용할 수 있다. 새 디렉터리와 파일 권한은 각각 `700`, `600`이다. 비밀값은 `${LITELLM_API_KEY}`처럼 참조로 저장할 수 있으며 연결을 사용할 때 프로세스 환경변수와 `.env`에서 찾는다.

설정 API는 `/api/settings/connections`와 `/api/settings/mcp`에서 항목을 관리하고 각 항목의 `/verify`에서 모델이나 도구 목록을 확인한다. `/api/models?refresh=1`은 5분 캐시를 건너뛴다. 수정 시 빈 API 키, 토큰, 추가 헤더 값은 저장값을 유지한다. API 응답에는 저장 여부와 환경변수 이름이 표시된다. 쓰기 요청에는 localhost Host와 `X-NLB: 1` 헤더가 필요하다.

`nlb presets`에서 프리셋 이름과 해석된 문항 수를 확인한다. 아래 명령의 첫 `gpt-x-om`은 가져온 연결 ID이고 마지막 `gpt-x`는 모델 ID다. `--mcp`에 서버 ID를 쉼표로 나열하면 각 서버의 기본 허가 도구를 사용한다. 이 옵션을 생략하면 모델만 사용한다.

```bash
nlb presets --config configs/local.yaml
nlb run --config configs/local.yaml --model gpt-x-om/gpt-x --mcp gpt-x-om --preset '스모크 테스트'
nlb run --config configs/local.yaml --model gpt-x-om/gpt-x --ids q0001,q0002
```

사용자 프리셋은 YAML의 `question_presets`에 정의하거나 웹 새 평가 화면에서 **프리셋으로 저장**으로 현재 문항 ID를 저장한다. 실행의 `run_meta.json`에는 모델 파라미터, 프롬프트, 허가 도구와 서버별 카탈로그 해시, 해석된 문항 ID, 프리셋 정보가 기록된다.

### 사용자 프롬프트

상단 **프롬프트** 탭에서 새 프롬프트를 추가하거나 기본 템플릿을 **복제해서 편집**한다. 저장할 때마다 새 버전이 만들어진다. **새 평가**의 모델 단계에서는 실행 유형에 맞는 프롬프트를 고르고 최신 또는 이전 버전을 지정할 수 있다. YAML의 `systems[].prompt`와 설정의 `defaults.prompt_llm_only`, `defaults.prompt_llm_mcp`는 파일 경로와 사용자 프롬프트 참조를 지원한다. 예를 들어 `user:sample@2`는 2번 버전, `user:sample`은 실행 준비 시 최신 버전이다.

`{db_host}`는 문항의 호스트로, `{reference_date}`는 **설정 → 프롬프트 기본값 → 데이터 기준일**의 값으로 치환된다. 기준일을 비우면 변수가 그대로 남는다. 편집기에서 경고와 예시 호스트로 치환한 미리보기를 확인할 수 있다. 정답이나 난이도 변수는 저장이 차단된다. 골든 문항이나 정답 SQL과 일치하는 내용이 있으면 **유출 의심**으로 표시되며 저장은 가능하다.

실행 폴더의 `prompt.md`에는 사용한 템플릿 원문을 보존한다. 실행 화면과 HTML 보고서의 **프롬프트 보기**에서 확인한다. 서로 다른 템플릿을 쓴 두 실행을 선택하면 **프롬프트 비교**를 열 수 있다. 보관한 프롬프트는 새 평가 선택 목록에서 숨겨지며, 실행 참조가 없는 항목만 영구 삭제할 수 있다. 티켓 20 이전에 템플릿 원문을 저장하지 않은 실행은 당시 해시를 표시한다.

```bash
nlb prompts import prompt.md --name Sample --kind llm_mcp --config configs/local.yaml
nlb prompts list
nlb prompts show user:sample@1
nlb prompts export user:sample@1 -o saved-prompt.md
nlb prompts lint saved-prompt.md --kind llm_mcp --config configs/local.yaml
```

`import`와 `lint`에서 `--config`를 생략하면 `configs/local.yaml`, `configs/example.yaml` 순으로 찾는다. 설정 파일이 없으면 템플릿 자체를 검사한다. 웹에서 별도 `--settings PATH`를 사용했다면 CLI에서도 해당 경로를 지정한다.

## 5. 채점 기준

- **EX(실행 정확도)**는 채점 대상 중 예측 SQL과 정답 SQL의 실행 결과가 일치한 비율이다. 정답 SQL 실행 실패(`gold_error`)와 스냅샷에 일치하는 정답이 없는 문항(`gold_missing`)은 EX 분모에서 제외한다.
- 컬럼 순서와 별칭은 무시한다. 기본값 `scoring.strict_order: auto`에서는 정답 SQL의 최상위 `ORDER BY`가 있을 때 행 순서를 비교하고, 그 외에는 행의 중복 횟수를 포함해 비교한다. `always`와 `never`로 행 순서 비교를 고정할 수 있다.
- 부동소수점과 소수 값의 비교에는 `scoring.float_tol`을 상대·절대 허용 오차로 적용한다. 기본값은 `1e-6`이다.
- **Benchmark Index**는 채점 대상이 있는 난이도 `d`의 EX를 가중 평균한 점수다. 공식은 `100 × Σ(w_d × EX_d) / Σ(w_d)`다. 기본 가중치는 `easy=1`, `medium=2`, `hard=3`이며 설정에 없는 난이도는 `1`을 사용한다.
- **R-VES**는 결과가 일치한 SQL의 실행 효율을 0–125점으로 집계한다. 정답 문항의 정답·예측 SQL을 각각 기본 3회 추가로 실행한다. 횟수는 `scoring.ves.repeats`로 1–10회 사이에서 설정한다. 측정을 끄려면 `scoring.ves.enabled: false`를 지정하거나 웹 새 평가의 확인 단계에서 **효율(R-VES) 측정**을 해제한다.
- **도구 사용 효율**은 도구와 LLM 호출 분포, 도구별 사용률, 최대 단계 도달률, 호출 횟수별 EX를 보여준다. LLM 단독 실행의 도구 지표와 이전 실행에서 기록하지 않은 지표는 ‘–’로 표시한다.
- 요약과 XLSX는 실행별 `scoring.difficulty_weights`의 키 순서를 따른다. 대시보드는 `--runs`에 지정한 순서대로 설정을 읽고 각 난이도가 처음 등장한 위치를 사용한다. 설정에 없는 난이도는 뒤에 이름순으로 표시한다.

### 고정 데이터에서 스냅샷 사용

웹 **설정 → 정답 스냅샷**에서 스냅샷을 만들고 **데이터 고정 여부 확인**으로 현재 정답 결과와 대조할 수 있다. CLI에서도 같은 활성 스냅샷을 사용한다.

```bash
nlb gold snapshot --config configs/local.yaml
nlb gold status
nlb gold verify --config configs/local.yaml
```

`scoring.gold_source: auto`는 활성 스냅샷에서 ID, 호스트, 정답 SQL 해시가 일치하는 문항을 재사용하고 나머지를 실시간 실행한다. `snapshot`은 일치하는 결과가 없는 문항을 채점에서 제외한다. `live`는 정답 SQL을 매번 실행한다. 예측 SQL은 항상 ClickHouse에서 실행한다.

채점 결과의 앞 20행은 웹 문항 상세에서 확인할 수 있다. 결과 미리보기까지 내보내려면 웹 **결과 미리보기 포함** 또는 CLI `--include-previews`를 사용한다.

## 6. MCP 연결 문제 해결

사내 PC에서 연결에 실패하면 먼저 `OM_TOKEN`을 현재 셸의 환경변수로 설정하고 아래 명령을 실행한다. 이 점검에는 벤치마크 설정 파일이 필요 없다.

```bash
nlb mcp-tools --url http://host:8585/mcp --token-env OM_TOKEN
```

- 명령은 시도한 전송 방식, URL, 결과를 줄마다 출력한다. 연결되면 찾은 도구를 출력하고 차단된 도구에 `(hidden)`을 붙인다. YAML의 허용·차단 목록도 확인하려면 `--config configs/local.yaml --system gpt-x+om`을 사용한다.
- 웹 **연결 확인**과 `mcp-tools`는 토큰 길이와 JWT 형식 여부를 표시한다. JWT에는 확인 가능한 경우 로컬 만료 시각, `만료됨` 상태, `sub`, `iss`가 표시된다. 만료 시각은 서명 검증 없이 읽는다.
- OpenCode 설정 등에서 복사한 `Bearer …`를 붙여 넣으면 접두사, 바깥 따옴표와 앞뒤 공백이 정리된다. 토큰이 줄바꿈으로 나뉘었으면 허용 문자만 남는 경우 이어 붙인다. 공백 오류가 표시되면 발급 화면에서 토큰을 다시 복사한다.
- `404` 또는 웹 페이지 응답이면 URL에 `/mcp`가 포함되는지 확인한다. 배포 경로가 있는 경우 `http://host:8585/openmetadata/mcp`처럼 배포 경로까지 입력한다. OpenMetadata에서 **Settings → Applications**에 MCP Server 앱이 설치되어 있어야 한다. `401`·`403`이면 프로필의 **Access Token**에서 새 개인 토큰을 발급하거나 봇 JWT의 권한을 확인한다. [OpenMetadata 연결 가이드](https://docs.open-metadata.org/v1.12.x/how-to-guides/mcp/connect), [MCP 서버 설치 및 인증](https://docs.open-metadata.org/v1.12.x/how-to-guides/mcp)
- 기본 `auto`는 Streamable HTTP를 먼저 시도하고, 전송 방식 또는 경로가 맞지 않으면 같은 URL에서 SSE를 시도한 뒤 필요하면 `/sse`를 붙여 시도한다. 서버 설정을 알고 있으면 `--transport streamable_http` 또는 `--transport sse`를 지정한다. 명시 모드는 입력한 URL을 사용한다. 웹에서는 **전송 방식**, YAML에서는 `mcp.transport`를 사용한다.
- 사내 주소로 연결할 때 프록시 진단이 나오면 같은 명령에 `--no-proxy`를 추가해 비교한다. 웹 설정에서 해당 MCP 서버나 모델 연결의 **시스템 프록시 사용 (HTTP_PROXY)**을 끄거나 `NO_PROXY`에 호스트를 추가할 수 있다. YAML에서 끄려면 `mcp.use_env_proxy` 또는 `llm.use_env_proxy`를 `false`로 지정한다.

OpenCode에서 이미 원격 MCP 서버를 설정했다면 `nlb mcp-import-opencode /path/to/opencode.jsonc`로 가져올 수 있다. 경로를 생략하면 현재 디렉터리에서 `opencode.json`과 `opencode.jsonc`를 순서대로 찾는다. `{env:VAR}` 참조는 `${VAR}`로 저장하고 같은 ID는 건너뛴다. 처음 설정 파일을 만들 때 기존 YAML 연결도 가져오려면 `--config configs/local.yaml`을 함께 지정한다.

## 7. ClickHouse 연결 문제 해결

```bash
nlb ch-check --config configs/local.yaml
nlb ch-check --config configs/local.yaml --host 192.0.2.10 --sample 1
```

호스트마다 접속 대상, 프록시 사용 여부, 서버·계정·기본 DB, 읽기 전용 값과 설정 적용 여부를 표시한다. 기본으로 앞의 정답 SQL 3개를 실행한다. 연결과 설정 전송만 확인하려면 `--sample 0`을 사용한다. 웹에서는 **설정 → 정답 스냅샷 → ClickHouse 점검**으로 전체를 확인하거나 **ClickHouse 연결 → 연결 확인**에서 호스트 하나만 확인할 수 있다.

| 분류 | 코드 또는 증상 | 확인할 항목 |
| --- | --- | --- |
| `connect` | DNS, 연결 거부, 프록시, 포트 오류 | HTTP 8123 또는 TLS 8443을 확인한다. 9000과 9440은 네이티브 포트다. `db_host`에는 호스트명 또는 IP만 넣고 포트는 프로필에 설정한다. 프록시 연결이라면 `NO_PROXY`에 DB 호스트를 추가하거나 `use_env_proxy: false`를 지정한다. |
| `tls` | 인증서, TLS 연결 실패 | `secure`와 포트, 인증서가 신뢰하는 호스트 이름을 확인한다. |
| `auth` | 516, 192 | `CH_USER`, `CH_PASSWORD` 또는 웹 연결 프로필을 확인한다. 기본값은 `default` 계정과 빈 비밀번호다. |
| `readonly_settings` | 164 또는 읽기 전용 설정 변경 거부 | `settings_mode: auto`(기본)는 읽기 전용을 확인한 뒤 설정을 빼고 한 번 재시도한다. `none`을 지정하려면 읽기 전용 계정이 필요하다. |
| `unknown_table`, `unknown_database` | 60, 81 | 호스트 프로필의 기본 `database`를 골든 SQL에서 사용하는 데이터베이스에 맞춘다. |
| `syntax`, `unknown_column` | 62, 47 | 정답 SQL이면 골든셋을 확인한다. 예측 SQL이면 답안의 문법과 컬럼 이름을 확인한다. |
| `timeout`, `too_many_rows`, `memory` | 159/209, 158/396, 241 | 쿼리의 실행 시간, 결과 행 수와 DB 메모리 제한을 확인한다. |
| `guard`, `other` | 읽기 전용 SQL 검사 또는 기타 오류 | 단일 SELECT/WITH인지 확인하거나 점검에 출력되는 서버 메시지를 확인한다. |

`.nlb/settings.json`에 저장한 비밀번호는 화면에서 다시 표시되지 않는다. `${CH_PASSWORD}` 같은 환경변수 참조를 저장할 수 있다. 웹에서 다른 파일을 사용하면 CLI에서도 같은 `--settings PATH`를 지정한다. 실행 답안지에서 정답 또는 예측 오류 분류를 선택하면 해당 문항을 볼 수 있다. 정답 실행 실패는 EX 분모에서 제외하고 **채점 불가(정답 실행 실패)**로 집계한다.

연결 오류를 수정했거나 기본 DB를 변경했고 활성 스냅샷을 쓰고 있다면 **정답 스냅샷**에서 다시 검증하거나 새 스냅샷을 만든다. `none` 모드는 계정의 서버 제한을 따른다. 서버가 초과 시 결과 일부를 반환하도록 설정되어 있으면 클라이언트는 잘린 결과를 구분할 수 없다.

## 8. 보안 및 데이터 보관

- 풀이 모델은 ClickHouse 접속정보나 쿼리 실행 도구를 받지 않는다. 정답 SQL 검증과 채점에서만 읽기 전용 ClickHouse 계정과 실행 시간 제한을 사용한다.
- `data/`의 실제 골든셋, `runs/`, `reports/`, `gold_snapshots/`, `.env`, `.nlb/`, `configs/local*.yaml`은 Git에 커밋하지 않는다. 결과와 트레이스에도 실제 질문, SQL, 도구 응답이 포함될 수 있으므로 사내 PC에 보관한다. 저장소에는 합성 샘플 `data/sample_golden.jsonl`만 둔다.

## 명령 참조

| 명령 | 주요 옵션 | 동작 |
| --- | --- | --- |
| `nlb dataset show` | `[--config PATH] [--settings PATH]` | 유효한 골든셋 경로와 출처, 문항 수, ID가 없는 문항 수, 난이도 분포, 호스트 수와 SHA-256을 표시한다. |
| `nlb dataset pin-ids` | `[--config PATH] [--settings PATH]` | 현재 자동 생성한 문항 ID를 JSONL에 기록한다. |
| `nlb validate` | `--config PATH` `[--exec] [--settings PATH]` | 골든셋 스키마를 검증한다. `--exec`를 지정하면 정답 SQL도 실행한다. |
| `nlb ch-check` | `--config PATH [--host HOST] [--sample N] [--settings PATH]` | ClickHouse의 연결, 설정 전송, 정답 SQL을 호스트별로 진단한다. |
| `nlb mcp-tools` | `--config PATH --system NAME` 또는 `--url URL [--token-env VAR]`, `[--transport MODE] [--no-proxy]` | MCP 연결을 점검하고 도구 목록을 표시한다. |
| `nlb mcp-import-opencode` | `[PATH] [--settings PATH] [--config PATH]` | OpenCode에 등록된 원격 MCP 서버를 가져온다. |
| `nlb generate` | `--config PATH --system NAME` `[--run-id ID]` `[--resume]` `[--limit N]` `[--difficulty LEVEL]` `[--ids ID1,ID2]` | SQL을 생성해 `runs/<id>/predictions.jsonl`에 저장한다. |
| `nlb evaluate` | `--config PATH --run runs/<id>` | 예측 파일을 채점해 결과, 요약, 단일 실행 보고서와 원장 항목을 작성한다. |
| `nlb run` | `--config PATH`, `--system NAME` 또는 `--model CONN/MODEL [--mcp IDS] [--settings PATH] [--preset NAME]`, 공통 문항 선택 옵션 | 생성과 채점을 순서대로 실행한다. |
| `nlb prompts` | `list\|show\|export\|import\|lint` `[--settings PATH] [--config PATH]` | 프롬프트 버전을 조회하거나 UTF-8 파일로 가져오기, 내보내기, 검사를 수행한다. |
| `nlb presets` | `--config PATH` `[--settings PATH]` | 프리셋과 현재 골든셋에서 선택되는 문항 수를 표시한다. |
| `nlb report` | `--runs DIR [DIR ...] --out PATH` | 채점된 실행을 비교하는 단일 HTML 대시보드를 만든다. |
| `nlb report-run` | `RUN_DIR` | 기존 채점 결과로 `report.html`과 `report.md`를 재생성한다. |
| `nlb compare` | `RUN_A RUN_B [--seed N] [--json]` | 두 실행의 짝 비교 통계와 한 실행만 맞힌 문항 ID를 출력한다. |
| `nlb leak-scan` | `RUN_DIR [--config PATH] [--settings PATH]` | 저장된 MCP 도구 응답을 설정된 전체 골든셋과 대조한다. |
| `nlb judge` | `RUN_DIR [--model ID] [--limit N] [--settings PATH]` | 저장된 실행 결과에 LLM 보조 판정을 수행한다. |
| `nlb ledger` | `[--runs-dir DIR] [--csv PATH]` | 완료된 평가의 실행별 최신 기록을 표나 CSV로 출력한다. |
| `nlb export` | `--runs DIR [DIR ...] --format FORMAT --out PATH` `[--include-previews]` | `xlsx`, `csv`, `jsonl` 중 지정한 형식으로 내보낸다. CSV는 `_results.csv`와 `_summary.csv`를 생성한다. |
| `nlb gold snapshot` | `--config PATH` `[--ids ID1,ID2 또는 --preset NAME]` `[--settings PATH]` | 정답을 두 번씩 실행해 스냅샷을 만들고 활성화한다. |
| `nlb gold status` | `[--config PATH]` | 활성 스냅샷의 문항 수와 실패·경고 문항을 표시한다. |
| `nlb gold verify` | `--config PATH` | 활성 스냅샷을 현재 결과와 비교한다. 차이가 있으면 문항과 사유를 표시하고 종료 코드 1을 반환한다. |
| `nlb serve` | `[--config PATH] [--settings PATH] [--runs-dir DIR] [--port PORT]` | 로컬 웹 앱을 실행한다. 초기 설정은 웹에서 입력할 수 있다. |
