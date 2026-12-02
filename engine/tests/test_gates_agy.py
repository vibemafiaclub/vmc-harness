"""Antigravity(agy) 어댑터·설치·세션 파서 (spec 02·07·09 — agy 1.5.21 실측 형식, 합성 데이터)."""

import json
import os
import sqlite3
from unittest import mock

from tests.gates_util import KERNEL_ONLY, GatesCase
from tests.util import HarnessTestCase
from vmc_harness.core import inject
from vmc_harness.hooks import dispatcher
from vmc_harness.hooks.adapters import agy, common
from vmc_harness.hooks.contract import HookResult

CID = "11111111-2222-3333-4444-555555555555"


class AgyCase(GatesCase):
    def agy_raw(self, event, tool=None, args=None, **extra):
        tp = str(self._tmp / "agy-cli" / "brain" / CID / ".system_generated" / "logs" / "transcript_full.jsonl")
        r = {"conversationId": CID, "workspacePaths": [str(self.root)], "cwd": str(self.root),
             "transcriptPath": tp, "artifactDirectoryPath": os.path.dirname(tp), "modelName": "m",
             "lastUserInput": "고쳐줘", "hookEventName": event}
        if tool:
            r["toolCall"] = {"id": "call_1", "name": tool, "args": args or {}}
            r["stepIdx"] = 4
        r.update(extra)
        return r

    def agy_hook(self, event, tool=None, args=None, modules=KERNEL_ONLY, agent="agy", **extra):
        return dispatcher.dispatch(event, agent, json.dumps(self.agy_raw(event, tool, args, **extra)), modules=modules)


class TestAgyAdapter(AgyCase):
    def test_detect(self):
        self.assertEqual(common.detect_agent(None, self.agy_raw("PreToolUse")), "agy")
        self.assertEqual(common.detect_agent(None, {"transcript_path": "/u/.claude/projects/x.jsonl"}), "claude")

    def test_map_event(self):
        self.assertEqual(agy.map_event("PreInvocation", {"invocationNum": 0}), "UserPromptSubmit")
        self.assertIsNone(agy.map_event("PreInvocation", {"invocationNum": 2}))
        self.assertIsNone(agy.map_event("PostInvocation", {}))
        self.assertEqual(agy.map_event("PostToolUse", {"error": ""}), "PostToolUse")
        self.assertEqual(agy.map_event("PostToolUse", {"error": "exit status 1"}), "PostToolUseFailure")

    def test_tool_shapes(self):
        ctx = agy.normalize("PreToolUse", self.agy_raw("PreToolUse", "edit_file", {
            "Path": str(self.root / "a.py"), "Target": "x", "Replacement": "y"}), self.root)
        self.assertEqual((ctx.tool_name, ctx.tool_input["old_string"], ctx.tool_input["new_string"]), ("Edit", "x", "y"))
        self.assertEqual(ctx.write_paths, ["a.py"])
        self.assertEqual(ctx.session_id, CID)
        ctx = agy.normalize("PreToolUse", self.agy_raw("PreToolUse", "run_command", {"CommandLine": "rm -rf build"}), self.root)
        self.assertEqual((ctx.tool_name, ctx.command), ("Bash", "rm -rf build"))
        (self.root / "log.txt").write_bytes(b"a\n")   # 줄끝 그대로(Windows 텍스트 쓰기는 CRLF로 바꾼다)
        ctx = agy.normalize("PreToolUse", self.agy_raw("PreToolUse", "write_file", {
            "Path": str(self.root / "log.txt"), "Content": "b\n", "Append": True}), self.root)
        self.assertEqual((ctx.tool_name, ctx.tool_input["content"]), ("Write", "a\nb\n"))

    def test_stop_continuation(self):
        ctx = agy.normalize("Stop", self.agy_raw("Stop", continuationActive=False, executionNum=1), self.root)
        self.assertTrue(ctx.raw["stop_hook_active"])   # continuationActive가 계속 false로 온다(실측) — executionNum으로
        ctx = agy.normalize("Stop", self.agy_raw("Stop", continuationActive=False, executionNum=0), self.root)
        self.assertFalse(ctx.raw["stop_hook_active"])

    def test_failed_tool_is_record_only(self):
        ctx = agy.normalize("PostToolUseFailure", self.agy_raw("PostToolUse", "run_command", {"CommandLine": "npm test"},
                                                                error="exit status 1"), self.root)
        from vmc_harness.gates import verify_timing
        self.assertEqual(verify_timing.exit_code(ctx.raw, True), (1, False))


class TestAgyDispatch(AgyCase):
    def test_deny_format(self):
        out, rc = self.agy_hook("PreToolUse", "write_file", {"Path": str(self.root / ".harness/ledger/x.json"), "Content": "{}"})
        d = json.loads(out)
        self.assertEqual(d["decision"], "deny")
        self.assertIn("vmc-harness", d["reason"])

    def test_pass_is_empty(self):
        # `{}`·`{"decision": ""}`를 내면 agy가 막는다(실측) — 통과는 빈 출력
        out, rc = self.agy_hook("PreToolUse", "write_file", {"Path": str(self.root / "src/app.py"), "Content": "x"})
        self.assertEqual((out, rc), ("", 0))
        out, rc = self.agy_hook("PreToolUse", "run_command", {"CommandLine": "git status"})
        self.assertEqual((out, rc), ("", 0))

    def test_shell_engine_guard(self):
        out, _ = self.agy_hook("PreToolUse", "run_command", {"CommandLine": "echo x >> .harness/ledger/tasks/a.jsonl"})
        self.assertEqual(json.loads(out)["decision"], "deny")

    def test_injection_queue(self):
        msg = inject.message("pm_opinion", "범위가 넓다")
        mod = type("M", (), {})()
        mod.on_pre_tool = lambda ctx: HookResult(inject=[msg])
        with mock.patch.dict("sys.modules", {"tests._agy_fake": mod}):
            with mock.patch.object(dispatcher, "_in_work", lambda ctx: True):
                out, _ = self.agy_hook("PreToolUse", "read_file", {"Path": str(self.root / "a")},
                                       modules=[("tests._agy_fake", False)])
        self.assertEqual(out, "")   # 도구 훅은 주입 수단이 없다 — 대기열로
        out, _ = self.agy_hook("PreInvocation", invocationNum=1, modules=[])
        steps = json.loads(out)["injectSteps"]
        self.assertEqual(steps, [{"systemMessage": {"systemMessage": msg}}])
        out, _ = self.agy_hook("PreInvocation", invocationNum=2, modules=[])
        self.assertEqual(out, "")   # 한 번만

    def test_notice_not_mixed_with_inject(self):
        # 같은 배열에 user_markdown 단계를 섞으면 모델 주입이 빠진다(실측)
        out, _ = agy.render("SessionStart", HookResult(inject=[inject.message("pm_opinion", "a")], notice="알림"),
                            type("C", (), {"root": str(self.root), "session_id": CID, "raw": {}})())
        steps = json.loads(out)["injectSteps"]
        self.assertTrue(all("metadata" not in s["systemMessage"] for s in steps))
        out, _ = self.agy_hook("PreInvocation", invocationNum=3, modules=[])
        self.assertEqual(json.loads(out)["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"], "알림")

    def test_stop_block_and_cancel(self):
        r = HookResult(block=True, reason="[vmc-harness:gate_violation] 증거 없음")
        c = type("C", (), {"root": str(self.root), "session_id": CID, "raw": {"agy": {"terminationReason": "NO_TOOL_CALL"}}})()
        self.assertEqual(json.loads(agy.render("Stop", r, c)[0]), {"decision": "continue", "reason": r.reason})
        c.raw = {"agy": {"terminationReason": "USER_CANCELED"}}
        self.assertEqual(agy.render("Stop", r, c), ("", 0))

    def test_prompt_block_terminates(self):
        r = HookResult(block=True, reason="막음")
        d = json.loads(agy.render("UserPromptSubmit", r, None)[0])
        self.assertEqual(d["terminationBehavior"], "terminate")
        self.assertEqual(d["injectSteps"][0]["errorMessage"]["userMessage"], "막음")

    def test_cli_accepts_agy_events(self):
        # 설정 파일이 부르는 CLI 경로 — 인자 목록에 agy 고유 이벤트가 없으면 훅이 인자 오류로 끝난다(E2E에서 실측)
        import subprocess
        import sys
        env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        for ev in ("PreInvocation", "PostInvocation"):
            p = subprocess.run([sys.executable, "-m", "vmc_harness", "hook", ev, "--agent", "agy"], cwd=str(self.root),
                               input=json.dumps(self.agy_raw(ev, invocationNum=1)), capture_output=True, text=True, env=env)
            self.assertEqual(p.returncode, 0, p.stderr)

    def test_agent_events_ignored_for_other_agents(self):
        self.assertEqual(dispatcher.dispatch("PreInvocation", "claude", json.dumps(self.raw("PreInvocation"))), ("", 0))


class TestAgyInstall(HarnessTestCase):
    def setUp(self):
        super().setUp()
        self.settings = self._tmp / "agy-cli" / "settings.json"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(json.dumps({"model": "x", "trustedWorkspaces": ["/other"],
                                             "permissions": {"allow": ["command(git)"]}}), encoding="utf-8")

    def test_hooks_register_unregister(self):
        from vmc_harness.hooks import install
        self.write(".agents/hooks.json", json.dumps({"mine": {"Stop": [{"command": "x"}]}}))
        with mock.patch("vmc_harness.hooks.install._codex_exe", lambda: None), \
                mock.patch("vmc_harness.hooks.install._agy_exe", lambda: "/bin/agy"):
            r = install.register(self.root)
            self.assertEqual(r["agy"], "injected")
            self.assertEqual(r["agy_trust"]["status"], "ok")
            d = json.loads((self.root / ".agents/hooks.json").read_text(encoding="utf-8"))
            self.assertIn("mine", d)
            ours = d["vmc-harness"]
            self.assertEqual(set(ours), {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"})
            self.assertEqual(ours["PreToolUse"][0]["matcher"], "*")
            self.assertIn("--agent agy", ours["PreToolUse"][0]["hooks"][0]["command"])
            self.assertIn("--agent agy", ours["Stop"][0]["command"])
            st = json.loads(self.settings.read_text(encoding="utf-8"))
            self.assertIn(os.path.realpath(str(self.root)), st["trustedWorkspaces"])
            self.assertIn("mcp(vmc-brain/*)", st["permissions"]["allow"])
            # 에이전트 셸 샌드박스에서 vmc-harness가 돌게 하네스 홈 쓰기(실측)
            self.assertIn("write_file(%s)" % os.path.realpath(str(self.home)).replace("\\", "/"), st["permissions"]["allow"])
            self.assertFalse(install.agy_trust_needed(self.root))
            self.assertEqual(install.register(self.root)["agy"], "already_present")
            install.unregister(self.root)
        d = json.loads((self.root / ".agents/hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(list(d), ["mine"])
        st = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(st, {"model": "x", "trustedWorkspaces": ["/other"], "permissions": {"allow": ["command(git)"]}})

    def test_untrust_keeps_preexisting(self):
        from vmc_harness.hooks import install
        st = json.loads(self.settings.read_text(encoding="utf-8"))
        st["trustedWorkspaces"].append(os.path.realpath(str(self.root)))
        self.settings.write_text(json.dumps(st), encoding="utf-8")
        with mock.patch("vmc_harness.hooks.install._agy_exe", lambda: "/bin/agy"):
            install.register(self.root, agents=("agy",))
            install.unregister(self.root)
        st = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertIn(os.path.realpath(str(self.root)), st["trustedWorkspaces"])   # 원래 있던 신뢰는 그대로
        self.assertNotIn("mcp(vmc-brain/*)", st["permissions"]["allow"])

    def test_mcp_register(self):
        from vmc_harness.brain import install
        self.write(".agents/mcp_config.json", json.dumps({"mcpServers": {"other": {"command": "o"}}}))
        install.register_mcp(self.root)
        d = json.loads((self.root / ".agents/mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(d["mcpServers"]["vmc-brain"], {"command": "vmc-harness", "args": ["mcp"]})
        install.unregister_mcp(self.root)
        d = json.loads((self.root / ".agents/mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(list(d["mcpServers"]), ["other"])


class TestAgySessions(HarnessTestCase):
    def test_find_and_parse(self):
        from vmc_harness import sessions
        base = self._tmp / "agy-cli"
        tp = base / "brain" / CID / ".system_generated" / "logs" / "transcript_full.jsonl"
        tp.parent.mkdir(parents=True)
        rows = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-02T10:00:00+09:00",
             "content": "<USER_REQUEST>\n버그 고쳐줘\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-02T10:00:05+09:00",
             "input_tokens": 100, "cache_read_tokens": 1000, "output_tokens": 50,
             "tool_calls": [{"name": "edit_file", "args": {"Path": "/p/a.py", "Target": "a", "Replacement": "b"}}]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "created_at": "2026-12-02T10:00:10+09:00", "content": "ok"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-12-02T10:01:00+09:00",
             "input_tokens": 20, "cache_read_tokens": 1100, "output_tokens": 30},
            {"step_index": 4, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": "2026-12-02T10:01:01+09:00",
             "content": "hook"},
        ]
        tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        db = sqlite3.connect(str(base / "conversation_summaries.db"))
        db.execute("CREATE TABLE conversation_summaries (conversation_id text, workspace_uris text)")
        db.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (CID, json.dumps(["file://" + str(self.root)])))
        db.execute("INSERT INTO conversation_summaries VALUES (?, ?)", ("other", json.dumps(["file:///elsewhere"])))
        db.commit()
        db.close()
        found = sessions.find(self.root, agent="agy")
        self.assertEqual([a for a, _ in found], ["agy"])
        self.assertEqual(sessions.find_by_id(self.root, CID)[0], "agy")
        s = sessions.parse(found[0][1])
        self.assertTrue(s.measured)
        self.assertEqual((s.agent, s.session_id, s.human_turns), ("agy", CID, 1))
        self.assertEqual(s.human_prompts[0]["text"], "버그 고쳐줘")
        self.assertEqual(s.token_parts, {"input": 120, "output": 80, "cache_read": 2100, "cache_creation": 0})
        self.assertEqual(s.work_tokens(), 200)
        self.assertEqual(s.agent_sec, 61.0)
        self.assertEqual(s.tool_calls[0]["paths"], ["/p/a.py"])
