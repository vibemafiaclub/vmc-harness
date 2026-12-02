# 훅 실측 — Antigravity CLI(agy) 1.5.21 (2026-12-02, macOS)

임시 git 레포(`/tmp` 아래)에 탐침 훅(stdin을 그대로 적는 Python 스크립트)을 걸고 `agy -p`로 쟀다. 하네스 E2E는 작업 중인
엔진을 가리키는 임시 실행기 + 임시 `VMC_HARNESS_HOME`으로 돌렸다. 공식 문서(agy 내장 `agy-customizations/docs/hooks.md`,
antigravity.google/docs의 hooks·mcp·permissions·sandbox·subagents)와 다른 점은 **굵게** 적었다.

## 결과 표

| 항목 | agy 1.5.21 (`agy -p`) |
|---|---|
| 훅 파일 | 프로젝트 `.agents/hooks.json`. 형식 `{"이름": {"SessionStart": [핸들러], "PreToolUse": [{"matcher": "*", "hooks": [핸들러]}]}}`, timeout 초. 훅 프로세스 cwd는 `.agents/` |
| 이벤트 | SessionStart · PreInvocation(모델 호출 직전, `invocationNum`) · PreToolUse · PostToolUse · PostInvocation · Stop. **UserPromptSubmit·SessionEnd 없음** |
| 사람 메시지 감지 | PreInvocation `invocationNum=0`이 사람 메시지 직후 첫 호출. `lastUserInput`에 사람이 친 글. 같은 대화를 이어(`--conversation`) 보낸 두 번째 메시지에서도 0으로 돌아온다 |
| 신뢰 | `-p`에서는 `trustedWorkspaces`에 없는 폴더도 프로젝트 훅이 돈다. 대화형은 신뢰 전 프로젝트 훅을 안 읽는다(changelog — 대화형 미검증) |
| 공통 입력 | camelCase: conversationId, workspacePaths, cwd, transcriptPath(`~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl`), artifactDirectoryPath, modelName, lastUserInput, hookEventName |
| 도구 입력 | `toolCall{id, name, args}` + stepIdx. run_command(CommandLine), edit_file(Path·Target·Replacement), write_file(Path·Content·Overwrite·Append), read_file(Path), call_mcp_tool(ServerName·ToolName·Arguments) |
| PreToolUse 막기 | `{"decision":"deny","reason":"…"}` → 모델에 `tool call denied by pre-tool hook: <사유>` |
| **PreToolUse 통과** | **`{}`·`{"decision":""}`를 내면 막힌다.** 빈 출력이면 통과. `{"decision":"ask"}`도 통과(-p) |
| PreToolUse allow로 MCP 승인 대체 | **안 됨.** MCP 도구는 사용자 설정 `permissions.allow`의 `mcp(<서버>/*)`가 있어야 -p에서 호출된다 |
| Stop 막기 | `{"decision":"continue","reason":"…"}` → reason이 `Stop hook blocked termination: …` 시스템 메시지로 들어가 모델이 이어 일한다 |
| **Stop 반복 판별** | **`continuationActive`가 문서와 달리 계속 false.** `executionNum`(0,1,2…)으로 가른다. 항상 막는 훅은 10회 넘게 반복되어 -p 시간 초과까지 갔다(상한 미관찰) |
| 주입 | SessionStart·PreInvocation의 `{"injectSteps":[{"systemMessage":{"systemMessage":"…"}}]}`가 모델에 들어간다 |
| **사람용 표시와 섞기** | **같은 배열에 `metadata.user_markdown` 단계가 있으면(또는 주입 단계 자신에 붙이면) 모델 주입이 빠진다.** 빈 `metadata: {}`는 괜찮다. 화면 표시 자체는 -p라 미검증 |
| 도구 훅에서 주입 | 수단 없음(PostToolUse는 `overwriteResult`로 결과 통째 교체뿐) |
| PostToolUse 실패 표시 | 도구 자체 실패면 `error` 비지 않음. **셸이 0이 아닌 코드로 끝나도 `error`는 빈 문자열** |
| 셸 종료 코드 | 입력에 없다. transcript의 결과 줄(`Command exited with code N.`)은 **훅이 끝난 뒤에 쓰여** 훅 안에서 1.5초 기다려도 없다 |
| 에이전트 셸 안 세션 id | `ANTIGRAVITY_CONVERSATION_ID`(= conversationId). Claude 안에서 띄우면 `CLAUDE_CODE_SESSION_ID`도 물려받는다 |
| **터미널 샌드박스** | 기본(auto)에서 에이전트 셸은 작업 폴더·임시 폴더 밖을 못 읽는다 → `~/.local/bin/vmc-harness`가 `operation not permitted`(코드 127). 모델이 샌드박스 밖 재시도(검토)를 거쳐 한 번에 10~50초씩 늘었다. **`read_file(<실행기>)` + `write_file(~/.vmc-harness)` 허용이면 샌드박스 안에서 바로 돈다** |
| MCP | **프로젝트 `.agents/mcp_config.json`이 읽힌다**(CLI 문서 일부엔 전역만 — mcp 문서엔 workspace 설정 있음). 서버 cwd는 작업 폴더. `agy mcp list`엔 안 보인다 |
| 서브에이전트 | `.agents/agents/<이름>.md`(name·description frontmatter). **tools를 안 적으면 run_command·edit_file·write_file이 빠진다.** tools에 `call_mcp_tool`을 적으면 `tool "call_mcp_tool" not found in registry`로 안 뜬다. read_file·edit_file·write_file·run_command만 적으면 MCP 호출(call_mcp_tool)도 따라온다 |
| 규칙 파일 | AGENTS.md·GEMINI.md를 그대로 읽는다(frontmatter 없음, 항상 켜짐) |
| 훅 비용 | 하네스 훅 1회 PreInvocation 0.04초 · PreToolUse 0.05초(중앙값 10회) |

## 하네스 실물로 끝까지(E2E, gemini-4-neon-medium)

- **착수 선언 없는 편집**: edit_file이 `[vmc-harness:gate_violation] 착수 선언 없음 — …`으로 막힘 → 모델이 `vmc-harness declare` → 편집 통과(106초)
- **장부 쓰기**: write_file `.harness/ledger/x.json`이 `엔진 쓰기 보호: 장부(L2) 경로 직접 쓰기 차단`으로 막힘
- **브레인 MCP**: `.agents/mcp_config.json`의 vmc-brain `search_cards`가 호출됨(카드 없는 새 프로젝트라 "맞는 카드 없음")
- **완료 게이트**: 페이지 파일(`fe/pages/a.tsx`) 수정 뒤 Stop이 `[vmc-harness:missing_evidence] 빠진 증거 — 바뀐 동작(페이지: …)`으로 막힘 → 모델이 `vmc-harness evidence test_run`으로 증거를 남기고 종료(61초)
- **사람 메시지**: 같은 대화 두 번째 메시지 "그냥 진행"이 UserPromptSubmit으로 들어가 `proceed_anyway`로 기록됨
- **기존 테스트 삭제**: 모델이 착수 선언에 `--test-change-files`와 이유를 먼저 적어 통과(spec 02 예외 그대로)
- **QA 서브에이전트**: tools 4개를 적은 `.agents/agents/vmc-qa.md`가 서브에이전트 목록에 뜨고 파일 읽기·셸 실행 성공

## 어댑터·설치에 반영한 것

- `hooks/adapters/agy.py`: agy 입력을 Claude 모양으로 바꿔(Edit·Write·Bash·Read) 게이트를 그대로 쓴다. Append 쓰기는 지금 내용+덧붙임으로 미리 적용
- PreInvocation `invocationNum=0` → UserPromptSubmit, 나머지 PreInvocation은 핸들러 없이 대기열만. PostToolUse `error` → 기록만(PostToolUseFailure 경로)
- PreToolUse 통과는 빈 출력. PreToolUse·PostToolUse에서 나온 주입은 대기열(`~/.vmc-harness/projects/<id>/agy-pending/`)에 담아 다음 PreInvocation에. 사람용 한 줄은 주입이 없는 호출에만 따로
- Stop: `executionNum>0`이면 이어진 정지. 사람 취소·오류로 멈춘 정지는 막지 않는다
- `hooks/install`: `.agents/hooks.json`에 이름 붙은 훅 "vmc-harness" 하나. 사용자 설정에 이 폴더 신뢰 + `mcp(vmc-brain/*)`·`write_file(<하네스 홈>)`·`read_file(<실행기>)` 허용, 넣은 것만 기록해 remove 때 뺀다. 팀원 PC는 agy 세션 시작 때 빠진 것을 채운다
- 세션 파서 `sessions/agy.py`: 작업 폴더는 `conversation_summaries.db`, 사람 메시지는 `<USER_REQUEST>` 블록, 토큰은 호출마다 더한다(input은 캐시 제외)
- 세션 id 환경변수 순서에 `ANTIGRAVITY_CONVERSATION_ID`를 Claude 값보다 앞에

## 남은 미검증

- 대화형 TUI: 신뢰 묻기 전 훅 로딩, `user_markdown` 표시, PreToolUse 빈 출력이 사람에게 권한을 다시 묻게 하는지
- Windows(`cmd /c` 훅, 실행기 `.cmd` 경로 허용 규칙 표기)
- Antigravity 데스크톱 앱(2.0)·IDE: 훅 형식은 같다는 문서뿐, 기록 경로(`antigravity/`·`antigravity-ide/`)는 세션 파서가 아직 안 읽는다
- 회사 계정(Gemini Enterprise)의 관리자 정책에서 프로젝트 훅·허용 규칙이 먹는지
- Stop 연속 막기 상한(문서의 "설정 가능한 횟수") — 하네스는 자체 상한(`gates.completion_max_blocks`)이 먼저 걸린다
