# 웹 백엔드 구현 결과

[티켓 08](../../../tasks/08-web-backend.md)의 로컬 평가 API를 구현했다. `nlb serve --config configs/local.yaml`을 실행하면 기본 주소 `http://127.0.0.1:8765`가 출력된다. 임시 페이지와 OpenAPI 문서(`/docs`)가 제공된다. 평가 화면은 [티켓 09](../../../tasks/09-web-frontend.md) 범위다.

## 동작

- 웹 작업은 단일 FIFO 대기열에서 기존 생성·채점 함수를 사용한다. 생성 취소 후 저장된 예측은 `resume: true`로 이어서 사용한다. 웹 채점은 스레드에서 한 문항씩 처리한다. 취소 요청을 받으면 현재 문항을 끝내고 이전 채점 결과를 보존한다. CLI 채점은 설정된 동시성을 사용한다.
- `job.json`에는 상태와 시각, 실패 메시지를 저장한다. 재시작하면 이전 서버에 남은 `running`과 `queued` 작업을 `interrupted`로 바꾼다. 채점 요약이 있는 기존 CLI 실행은 `done`으로 조회된다.
- SSE는 작업 상태와 진행 이력(`progress`), 파일에 저장된 예측 상태(`predictions`)를 `snapshot` 이벤트로 먼저 보낸다. 이후 문항 완료는 `progress`, 작업 상태 변경은 `status` 이벤트로 전달한다. 작업이 종료되면 스트림을 닫는다. 문항 진행 이력은 서버 메모리에 유지한다.
- 비교 응답에는 `leaderboard`, `difficulties`, `by_difficulty`, `mismatch_reasons`, `matrix`가 포함된다. API의 실행 ID는 디렉터리 이름을 사용한다. XLSX는 통합 문서로, CSV는 결과와 요약 파일을 담은 ZIP으로 내려받는다.
- 웹에서 가져온 예측의 `prompt_path`는 지정된 실행 디렉터리 안에서만 해시를 계산한다. 기존 메타데이터에 기록된 `prompt_hash`는 재사용한다.

## 검증

- `.venv/bin/pytest -q`에서 181개 테스트를 통과했다. 웹 테스트는 가짜 생성 시스템과 실행기로 대기열, 취소·이어하기, 재채점, 재시작, 요청 헤더, 경로 검사, 비밀값 마스킹, 비교와 다운로드를 검증한다.
- 임시 루프백 Uvicorn 서버와 가짜 실행기를 사용해 작업이 끝나기 전의 SSE 진행 이벤트와 종료 상태를 확인했다. 빌드한 wheel에 임시 HTML이 포함되는 것도 확인했다.
