# 티켓 04 구현 기록

`llm_only` 시스템은 LiteLLM Chat Completions로 ClickHouse SQL을 생성한다. 생성 시스템에 전달하는 `Question`에는 질문, DB 호스트, 난이도만 있다. 골든 SQL과 ClickHouse 접속 정보는 채점 단계에서 사용한다.

## 사용법

저장소 루트에서 `.venv`에 프로젝트를 설치한다. 예시 설정의 `gpt-x-only`를 사용하려면 `LITELLM_BASE_URL`, `LITELLM_API_KEY`를 설정하고 `llm.model`에 프록시의 모델 별칭을 지정한다.

```bash
nlb generate --config configs/example.yaml --system gpt-x-only --run-id sample --limit 3
nlb generate --config configs/example.yaml --system gpt-x-only --run-id sample --resume --limit 3
nlb evaluate --config configs/example.yaml --run runs/sample
```

`nlb run`은 `generate`와 같은 인자를 받아 생성한 뒤 채점한다. `--difficulty`와 `--ids`를 함께 적용할 수 있고 `--limit`은 일치하는 문항에 적용한다. `system.schema_file`로 프롬프트의 `{schema}`를 채울 수 있다. `llm.extra`는 추가 요청 필드, `system.item_timeout_s`는 문항당 시간 제한, `trace.max_chars`는 도구 결과의 최대 글자 수를 지정한다.

## 실행 파일과 이어하기

- `run_meta.json`은 시스템 설정의 마스킹된 사본, 프롬프트·스키마·골든셋 해시, 필드 매핑과 필터를 담는다. 채점 요약은 생성 시점의 프롬프트 해시를 보존한다.
- `predictions.jsonl`에는 완료된 문항이 도착 순서대로 추가된다. 문항별 메시지, 도구 호출, 토큰 사용량은 `traces/`에 기록한다.
- 이어하기는 기록된 모든 ID를 건너뛴다. 마지막 JSONL 행의 기록이 중단되면 해당 행부터 재개한다. 필터를 바꾸어 이어하면 이전과 새 필터가 선택한 문항을 함께 채점한다. 입력 파일과 시스템 설정은 기존 실행과 일치해야 한다. 실행 디렉터리당 생성 프로세스 하나가 기록할 수 있다.
- 생성 메타데이터가 있는 실행은 기록된 문항 범위를 채점한다. 외부 예측의 누락 문항은 기존 규칙대로 `no_sql`로 집계한다.

## 검증

HTTP 모의 전송과 가짜 LLM·ClickHouse 실행기로 검증했다. `.venv/bin/pytest -q` 결과는 144개 통과였다. 실제 LiteLLM과 ClickHouse를 연동하는 검증은 수행하지 않았다.
