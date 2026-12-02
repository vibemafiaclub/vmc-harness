"""Antigravity(agy) 어댑터 (CLI 1.5.21 실측 — docs/verification/agy-hooks.md).

- 훅 파일: 프로젝트 `.agents/hooks.json`. 이벤트는 SessionStart·PreInvocation·PreToolUse·PostToolUse·PostInvocation·Stop
  (UserPromptSubmit·SessionEnd 없음). 입력은 camelCase(conversationId·transcriptPath·toolCall{id,name,args}·lastUserInput)
- 이벤트 대응: PreInvocation 중 invocationNum=0(사람 메시지 직후 첫 모델 호출)을 UserPromptSubmit으로 본다(prompt=lastUserInput).
  그 밖의 PreInvocation은 핸들러를 부르지 않고 쌓인 주입만 넣는다. PostInvocation은 쓰지 않는다
- 도구 입력은 Claude 모양으로 바꿔 게이트를 그대로 쓴다: run_command(CommandLine)→Bash(command),
  edit_file(Path·Target·Replacement)→Edit(file_path·old_string·new_string), write_file(Path·Content)→Write,
  write_file Append=true→Write(지금 내용 + 덧붙일 내용), read_file(Path)→Read
- 차단: PreToolUse `{"decision":"deny","reason"}`, Stop `{"decision":"continue","reason"}`(reason이 시스템 메시지로 들어간다).
  **PreToolUse에 `{}`·`{"decision":""}`를 내면 막힌다** — 통과는 아무것도 내지 않는다(실측)
- 주입: SessionStart·PreInvocation의 `injectSteps[].systemMessage`만 모델에 들어간다. PreToolUse·PostToolUse는 주입 수단이
  없어(PostToolUse는 결과 통째 교체뿐) 대기열에 담았다가 다음 PreInvocation에 넣는다.
  같은 배열에 `metadata.user_markdown` 단계를 섞으면 모델 주입까지 빠진다(실측) — 사람용 한 줄(notice)은 주입할 것이
  없을 때만 따로 낸다(대화형 화면 표시는 미검증)
- Stop: `continuationActive`가 계속 false로 와서(문서와 다름, 실측) `executionNum>0`으로 이어진 정지를 가른다.
  사람 취소·오류로 멈춘 정지는 막지 않는다
- 실패한 도구 호출: PostToolUse에 `error`가 비지 않고 온다 → 기록만(Claude PostToolUseFailure와 같은 처리).
  셸 종료 코드는 입력에 없다(0이 아닌 종료도 error가 빈 채로 온다). transcript의 결과 줄("Command exited with code N.")은
  훅이 끝난 뒤에 쓰여 훅 안에서 못 읽는다(실측) — Codex처럼 null
- 에이전트 셸 안 세션 id: ANTIGRAVITY_CONVERSATION_ID (task.state.SESSION_ENV)
"""

import json
import os

from vmc_harness.hooks.adapters import common

NAME = "agy"
TOOL_ALIAS = {"run_command": "Bash", "edit_file": "Edit", "write_file": "Write", "read_file": "Read"}
TERMINAL_REASONS_BLOCKABLE = ("NO_TOOL_CALL", "")


def is_agy(raw):
    raw = raw or {}
    if "conversationId" in raw or "toolCall" in raw or "invocationNum" in raw:
        return True
    tp = str(raw.get("transcriptPath") or "").replace("\\", "/")
    return "/antigravity" in tp


def map_event(event, raw):
    """agy 이벤트 → 하네스 이벤트. None이면 핸들러를 부르지 않는다(쌓인 주입만 넣는다)."""
    if event == "PreInvocation":
        return "UserPromptSubmit" if int((raw or {}).get("invocationNum") or 0) == 0 else None
    if event == "PostInvocation":
        return None
    if event == "PostToolUse" and (raw or {}).get("error"):
        return "PostToolUseFailure"
    return event


def _tool_input(name, args, cwd):
    args = args if isinstance(args, dict) else {}
    if name == "run_command":
        return {"command": args.get("CommandLine") or ""}
    if name == "edit_file":
        return {"file_path": args.get("Path"), "old_string": args.get("Target") or "",
                "new_string": args.get("Replacement") or ""}
    if name == "write_file":
        content = args.get("Content") or ""
        if args.get("Append"):
            p = args.get("Path")
            try:
                with open(os.path.join(cwd, p) if p and not os.path.isabs(p) else p, "r", encoding="utf-8",
                          errors="replace", newline="") as f:
                    content = f.read() + content
            except (OSError, TypeError):
                pass
        return {"file_path": args.get("Path"), "content": content}
    if name == "read_file":
        return {"file_path": args.get("Path")}
    return dict(args)


def to_common(event, raw, root=None):
    """agy 입력 → Claude 모양 입력(common.build가 읽는 이름)."""
    raw = raw or {}
    tc = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
    cwd = raw.get("cwd") or ((raw.get("workspacePaths") or [None])[0]) or os.getcwd()
    name = tc.get("name")
    out = {"session_id": raw.get("conversationId"), "transcript_path": raw.get("transcriptPath"), "cwd": cwd,
           "hook_event_name": event, "tool_use_id": tc.get("id"), "agy": raw}
    if name:
        out["tool_name"] = TOOL_ALIAS.get(name, name)
        out["tool_input"] = _tool_input(name, tc.get("args"), cwd)
    if event == "UserPromptSubmit":
        out["prompt"] = raw.get("lastUserInput") or ""
    if event == "Stop":
        out["stop_hook_active"] = bool(raw.get("continuationActive")) or int(raw.get("executionNum") or 0) > 0
    if event in ("PostToolUse", "PostToolUseFailure") and raw.get("error"):
        out["error"] = raw["error"]
    return out


def normalize(event, raw, root):
    return common.build(event, NAME, to_common(event, raw, root), root)


# ---- 주입 대기열 (PreToolUse·PostToolUse에서 못 넣은 것 → 다음 PreInvocation) ----

def _queue_path(root, session_id):
    from vmc_harness.core.project import local_dir
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(session_id or "none"))
    return local_dir(root) / "agy-pending" / ("%s.json" % safe)


def _load(root, session_id):
    try:
        with open(str(_queue_path(root, session_id)), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(root, session_id, data):
    p = _queue_path(root, session_id)
    if not data.get("inject") and not data.get("notice"):
        try:
            p.unlink()
        except OSError:
            pass
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with open(str(tmp), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(str(tmp), str(p))


def enqueue(root, session_id, inject=(), notice=None):
    if not root or (not inject and not notice):
        return
    d = _load(root, session_id)
    d.setdefault("inject", []).extend([s for s in inject if s])
    if notice:
        d.setdefault("notice", []).append(notice)
    _save(root, session_id, d)


def _drain(root, session_id):
    if not root:
        return [], []
    d = _load(root, session_id)
    _save(root, session_id, {})
    return list(d.get("inject") or []), list(d.get("notice") or [])


def _steps(injects, notices):
    """모델용 주입이 있으면 그것만(사람용 단계를 섞으면 주입이 빠진다 — 실측), 없으면 사람용 한 단계."""
    if injects:
        return [{"systemMessage": {"systemMessage": s}} for s in injects]
    if notices:
        return [{"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": " / ".join(notices)}}}]
    return []


def _dump(d):
    return (json.dumps(d, ensure_ascii=False) if d else ""), 0


def flush(root, raw):
    """핸들러 없이 쌓인 주입만 넣는 PreInvocation."""
    raw = raw or {}
    if raw.get("conversationId") is None or not root:
        return "", 0
    injects, notices = _drain(str(root), raw.get("conversationId"))
    steps = _steps(injects, notices)
    if injects and notices:
        enqueue(str(root), raw.get("conversationId"), notice=" / ".join(notices))   # 사람용 한 줄은 다음 빈 호출에
    return _dump({"injectSteps": steps} if steps else {})


def render(event, result, ctx=None):
    """HookResult → (stdout, exit code). PreToolUse 통과는 빈 출력이어야 한다(`{}`는 막힘 — 실측)."""
    if result is None:
        return "", 0
    root = getattr(ctx, "root", None)
    sid = getattr(ctx, "session_id", None)
    raw = getattr(ctx, "raw", None) or {}
    agy_raw = raw.get("agy") if isinstance(raw.get("agy"), dict) else {}
    if event == "PreToolUse":
        if result.block:
            return _dump({"decision": "deny", "reason": result.reason or "[vmc-harness:gate_violation] 차단"})
        enqueue(root, sid, result.inject or [], result.notice)
        return "", 0
    if event in ("PostToolUse", "PostToolUseFailure"):
        extra = [result.reason] if result.block and result.reason else []
        enqueue(root, sid, list(result.inject or []) + extra, result.notice)
        return "", 0
    if event == "Stop":
        if result.block and str(agy_raw.get("terminationReason") or "") in TERMINAL_REASONS_BLOCKABLE:
            return _dump({"decision": "continue", "reason": result.reason or "[vmc-harness:gate_violation] 차단"})
        return "", 0
    if event == "UserPromptSubmit":
        if result.block:
            return _dump({"injectSteps": [{"errorMessage": {"userMessage": result.reason or "차단"}}],
                          "terminationBehavior": "terminate"})
        q_inj, q_not = _drain(root, sid)
        notices = q_not + ([result.notice] if result.notice else [])
        injects = list(result.inject or []) + q_inj
        steps = _steps(injects, notices)
        if injects and notices:
            enqueue(root, sid, notice=" / ".join(notices))   # 사람용 한 줄은 다음 빈 호출에
        return _dump({"injectSteps": steps} if steps else {})
    if event == "SessionStart":
        steps = _steps(list(result.inject or []), [result.notice] if result.notice else [])
        if result.inject and result.notice:
            enqueue(root, sid, notice=result.notice)
        return _dump({"injectSteps": steps} if steps else {})
    return "", 0
