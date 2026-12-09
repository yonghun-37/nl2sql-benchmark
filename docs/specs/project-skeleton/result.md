# 티켓 01 프로젝트 골격

[티켓 01](../../../tasks/01-skeleton.md)은 이후 생성 및 평가 작업에서 사용할 공통 설정과 골든셋 입력을 정의한다. 이 단계에서 `nlb validate`로 사내 서비스 접속 없이 파일 스키마를 검사할 수 있다.

## 구현 결과

- `config.py`는 YAML을 읽고 문자열 값의 `${VAR}`를 치환한다. 현재 작업 디렉터리의 `.env`를 기본값으로 읽고 프로세스 환경변수를 우선한다. `masked_dump()`는 `password`, `api_key`, `token` 값을 `***`로 가린다. 미정의 변수를 보고하는 시점은 [티켓 02](../executor-compare/result.md)에서 변경되었다.
- `dataset.py`는 UTF-8 JSONL을 실제 줄 번호 기준으로 읽는다. ID 필드가 없는 행에는 `q0001` 형식의 ID를 부여한다. 명시된 ID와 필수 필드는 비어 있지 않은 문자열이어야 한다. 매핑 대상 외 필드는 `extra`에 보존한다. 잘못된 행과 중복 ID를 수집한 뒤 유효한 문항과 오류를 함께 반환한다. 필터는 파일 순서를 유지하고 `limit`은 조건에 맞는 문항에 적용한다. 해시는 파일 원본 바이트를 사용한다.
- `nlb validate`는 유효 문항의 난이도별·호스트별 건수와 오류를 표시한다. 오류가 있으면 종료 코드 `1`을 반환한다. 나머지 하위 명령은 `not implemented yet`을 출력하고 종료 코드 `2`를 반환한다.

## 검증

저장소 루트에서 아래 명령으로 설치하고, 가짜 설정값으로 예시 골든셋을 검사했다. `dataset.path`의 상대 경로는 현재 작업 디렉터리를 기준으로 한다.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/pytest -q
CH_USER=demo CH_PASSWORD=placeholder \
LITELLM_BASE_URL=https://llm.example.test LITELLM_API_KEY=placeholder \
OM_MCP_URL=https://metadata.example.test/mcp OM_TOKEN=placeholder \
.venv/bin/nlb validate --config configs/example.yaml
```

단위 테스트 13개가 통과했다. 예시 골든셋은 유효 문항 12개와 오류 0개를 반환했다. 난이도별로 4개, 호스트별로 6개였다.
