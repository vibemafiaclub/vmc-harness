"""Antigravity CLI(agy) 대화 기록 — `~/.gemini/antigravity-cli/brain/<대화 id>/.system_generated/logs/transcript_full.jsonl`.

한 줄 = 한 step {step_index, source, type, status, created_at, content | model·input_tokens·cache_read_tokens·output_tokens·tool_calls}
(agy 1.5.21 실측 — docs/verification/agy-hooks.md).
- 사람 메시지: type USER_INPUT + source USER_EXPLICIT. 본문은 `<USER_REQUEST>…</USER_REQUEST>`에 사람이 친 글이 있고 뒤에
  시각·설정 변경 같은 메타 블록이 붙는다 — 요청 블록만 쓴다. 하위 에이전트 대화의 첫 지시는 SYSTEM_MESSAGE라 빠진다
- 턴: 사람 메시지 → 다음 사람 메시지 전 마지막 step 시각
- 토큰: PLANNER_RESPONSE마다 그 호출의 input(캐시 읽기 제외)·cache_read·output(생각 포함) — 누적이 아니라 더한다
- 도구: PLANNER_RESPONSE.tool_calls[{name, args}] — 경로는 args.Path
- 대화의 작업 폴더: `conversation_summaries.db`(sqlite)의 workspace_uris. 훅 입력의 workspacePaths와 같은 값
위치 환경변수: VMC_AGY_ROOT(antigravity-cli 폴더 자체), 없으면 ~/.gemini/antigravity-cli
"""

import json
import os
import re
import sqlite3
from pathlib import Path

from vmc_harness.sessions.common import iso, read_lines, span_sec, ts

_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)
_INPUT_TRIM = 2000
TRANSCRIPT_REL = Path(".system_generated") / "logs" / "transcript_full.jsonl"


def agy_root():
    p = os.environ.get("VMC_AGY_ROOT")
    if p:
        return Path(p).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def workspaces():
    """{대화 id: [작업 폴더 경로]} — 요약 DB를 읽기 전용으로. 못 읽으면 빈 dict."""
    db = agy_root() / "conversation_summaries.db"
    if not db.is_file():
        return {}
    out = {}
    try:
        uri = "file:%s?mode=ro" % db.as_posix()
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            for cid, uris in conn.execute("SELECT conversation_id, workspace_uris FROM conversation_summaries"):
                try:
                    lst = json.loads(uris or "[]")
                except ValueError:
                    lst = []
                out[cid] = [_from_uri(u) for u in lst if isinstance(u, str)]
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return out


def _from_uri(u):
    if u.startswith("file://"):
        u = u[len("file://"):]
        if re.match(r"^/[A-Za-z]:", u):   # file:///C:/… (Windows)
            u = u[1:]
    from urllib.parse import unquote
    return unquote(u)


def find(project_root, under):
    """이 프로젝트(하위 폴더 포함) 대화들 [(path)]."""
    base = agy_root() / "brain"
    if not base.is_dir():
        return []
    out = []
    for cid, paths in workspaces().items():
        if not any(under(p, project_root) for p in paths):
            continue
        f = base / cid / TRANSCRIPT_REL
        try:
            if f.is_file() and f.stat().st_size > 0:
                out.append(f)
        except OSError:
            continue
    return out


def conversation_id(path):
    """transcript 경로 → 대화 id(brain/<id>/…)."""
    parts = Path(path).parts
    if "brain" in parts:
        i = parts.index("brain")
        if i + 1 < len(parts):
            return parts[i + 1]
    return None


def human_text(content):
    """USER_INPUT 본문 → 사람이 친 글."""
    if not isinstance(content, str):
        return ""
    m = _REQUEST.search(content)
    return (m.group(1) if m else content).strip()


def parse(path, windows=None):
    from vmc_harness.sessions import Session, clip_turns, in_windows
    path = Path(path)
    s = Session(session_id=conversation_id(path), agent="agy")
    records = read_lines(path)
    if not records:
        return s
    ws = workspaces().get(s.session_id) if s.session_id else None
    s.cwd = (ws or [None])[0]
    prompts, events, tools, calls = [], [], [], []   # calls: [(시각, input, cache_read, output)]
    for r in records:
        t = ts(r.get("created_at"))
        if t is None:
            continue
        rtype = r.get("type")
        if rtype == "USER_INPUT" and r.get("source") == "USER_EXPLICIT":
            text = human_text(r.get("content"))
            if text:
                prompts.append((t, text))
            continue
        events.append(t)
        if rtype == "PLANNER_RESPONSE":
            if any(k in r for k in ("input_tokens", "output_tokens", "cache_read_tokens")):
                calls.append((t, int(r.get("input_tokens") or 0), int(r.get("cache_read_tokens") or 0),
                              int(r.get("output_tokens") or 0)))
            for tc in r.get("tool_calls") or []:
                if not isinstance(tc, dict) or not tc.get("name"):
                    continue
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                inp = {k: (v[:_INPUT_TRIM] if isinstance(v, str) else v) for k, v in args.items()}
                paths = [args["Path"]] if isinstance(args.get("Path"), str) and args.get("Path") else []
                tools.append({"at": iso(t), "name": tc["name"], "input": inp, "paths": paths})
    all_ts = [p[0] for p in prompts] + events
    if not all_ts:
        return s
    s.started_at, s.ended_at = iso(min(all_ts)), iso(max(all_ts))
    prompts.sort(key=lambda x: x[0])
    events.sort()
    turns = []
    for i, (start, _) in enumerate(prompts):
        nxt = prompts[i + 1][0] if i + 1 < len(prompts) else None
        cand = [e for e in events if e >= start and (nxt is None or e < nxt)]
        if cand:
            turns.append((start, max(cand)))
    s.prompt_times = [iso(t) for t, _ in prompts]
    if windows is not None:
        prompts = [p for p in prompts if in_windows(p[0], windows)]
        tools = [x for x in tools if in_windows(ts(x["at"]), windows)]
        calls = [c for c in calls if in_windows(c[0], windows)]
        turns = clip_turns(turns, windows)
    s.human_prompts = [{"at": iso(t), "text": x} for t, x in prompts]
    s.human_turns = len(prompts)
    s.tool_calls = tools
    s.agent_sec = round(span_sec(turns), 1)
    parts = {"input": sum(c[1] for c in calls), "output": sum(c[3] for c in calls),
             "cache_read": sum(c[2] for c in calls), "cache_creation": 0}
    s.token_parts = parts
    s.tokens = parts["input"] + parts["output"] + parts["cache_read"]
    s.measured = bool(turns) and bool(calls)
    return s
