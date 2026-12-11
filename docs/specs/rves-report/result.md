# 티켓 17 구현 결과

[티켓](../../../tasks/17-rves-efficiency-auto-report.md)과 [구현 계획](plan.md)을 적용했다.

- 정답 문항의 정답·예측 SQL을 같은 채점 워커에서 교차 실행하고 중앙값으로 R-VES를 계산한다. 설치된 `clickhouse-connect` 1.14.0은 응답 헤더를 `QueryResult.summary`에 담는다. 한 문항의 모든 표본에서 `elapsed_ns`를 사용할 수 있을 때 서버 시간을 쓰며, 그 외에는 전체 표본에 클라이언트 시간을 쓴다. 서버가 캐시 해제 설정을 거부하면 해당 호스트에서는 설정을 빼고 실행한다.
- 생성 종료 사유와 MCP 허가 도구를 기록하고 도구·LLM 호출 분포, 도구별 사용량, 최대 단계 도달률, 호출 구간별 EX를 집계한다. 호출 통계의 분모에는 호출 기록이 있는 문항을 사용한다. Benchmark Index 보고서에는 Kish 유효 표본 크기로 계산한 근사 Wilson 95% 신뢰구간을 표시한다.
- CLI와 웹 채점이 같은 발행 경로를 사용한다. HTML·Markdown 보고서와 잠금 기반 원장 항목을 각각 저장하므로 보고서 실패 시에도 채점 결과와 가능한 원장 항목을 남긴다. 웹은 현재 채점 파일보다 오래된 보고서를 제공하지 않는다. `nlb report-run`으로 복구할 수 있다.
- 웹에서 R-VES를 실행별로 설정할 수 있다. 실행 화면에서 보고서 열기와 Markdown 요약 복사를 제공한다. 원장 행은 해당 실행으로 연결되고, 최신 항목과 골든셋 해시나 정답 스냅샷이 다르면 ‘골든셋 다름’을 표시한다.

## 검증

- `.venv/bin/pytest -q` 실행 결과 299개 통과. ClickHouse, LLM, MCP는 가짜 실행기와 합성 자료로 검증했다.
- 브라우저 검증에서 HTML 보고서 열기, Markdown 클립보드 복사, R-VES 선택 기본값, 390px 화면의 표 스크롤과 키보드 실행 이동을 확인했다.
- 라이트·다크 화면은 합성 문항으로 채점한 실행을 사용해 Chromium에서 캡처했다.

| 화면 | 라이트 | 다크 |
| --- | --- | --- |
| 실행 | [run-light](run-light.png) | [run-dark](run-dark.png) |
| 비교 | [compare-light](compare-light.png) | [compare-dark](compare-dark.png) |
| 기록 | [ledger-light](ledger-light.png) | [ledger-dark](ledger-dark.png) |
