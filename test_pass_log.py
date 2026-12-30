"""Tests for the pass record (pass_log.py) and its report (pass_report.py)."""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pass_log
import pass_report
from engines import claude_engine, codex_engine

FINDING = {"severity": "low", "category": "correctness", "title": "T", "file": "a.py", "line": 3,
           "problem": "long text"}
CLAUDE_CFG = {"language": "zh-TW", "review_timeout_seconds": 9,
              "claude": {"model": "opus", "skeptic_model": "sonnet", "effort": "medium"}}
CODEX_CFG = {"language": "zh-TW", "review_timeout_seconds": 9,
             "codex": {"model": "gpt", "skeptic_model": ""}}


class WorkDir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "reviews" / "100"
        self.work.mkdir(parents=True)
        self.context = self.work / "mr_context.json"
        self.context.write_text(json.dumps({"project": "g/app", "iid": 5,
                                            "diff_refs": {"head_sha": "h1"}, "changes": []}))
        self.out = self.work / "final_findings.json"
        self.home = self.root / "claude"
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def events(self):
        return pass_report.load(self.root / "reviews" / "_passes" / "passes.jsonl")[0]

    def skeptic(self, session, reply, agent="a1", kind="skeptic"):
        folder = self.home / "projects" / "p" / session / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"agent-{agent}.meta.json").write_text(json.dumps({"agentType": kind}))
        entries = [{"type": "user", "message": {"content": "vet C1"}},
                   {"type": "assistant", "message": {"content": [
                       {"type": "tool_use", "name": "SubagentHandback",
                        "input": {"message": reply}}]}}]
        (folder / f"agent-{agent}.jsonl").write_text("\n".join(map(json.dumps, entries)))


class TestClaudePasses(WorkDir):
    def run_pass(self, mode="deep", session="s1", spawned=0, rc=0, findings=(FINDING,)):
        def fake(cmd, stdout, **kw):
            stdout.write("warning: x\n" + json.dumps({
                "session_id": session, "total_cost_usd": 0.5, "num_turns": 4,
                "usage": {"output_tokens": 10},
                "subagent_stats": {"by_type": {"skeptic": spawned} if spawned else {}}}) + "\n")
            self.out.write_text(json.dumps({"findings": list(findings)}))
            return mock.Mock(returncode=rc)
        with mock.patch("subprocess.run", side_effect=fake), \
             mock.patch("engines.resolve_cli", side_effect=lambda n: n):
            return claude_engine.run_review(self.work, self.context, self.out, "/wt",
                                            CLAUDE_CFG, mode)

    def test_both_passes_and_their_raw_logs_survive(self):
        self.run_pass("lite", "s1", findings=())
        self.run_pass("deep", "s2")
        lite, deep = self.events()
        self.assertEqual([lite["kind"], deep["kind"]], ["lite", "deep"])
        self.assertIn('"s1"', Path(lite["log"]).read_text())
        self.assertIn('"s2"', Path(deep["log"]).read_text())
        self.assertEqual(deep["usage"]["cost_usd"], 0.5)
        self.assertEqual((deep["project"], deep["iid"], deep["head_sha"]), ("g/app", 5, "h1"))
        self.assertEqual(deep["findings"][0]["title"], "T")
        self.assertNotIn("problem", deep["findings"][0])

    def test_record_is_outside_the_models_working_directory(self):
        self.run_pass()
        self.assertFalse(Path(self.events()[0]["log"]).is_relative_to(self.work))

    def test_skeptic_verdicts_are_copied(self):
        drop = {"index": 0, "verdict": "drop", "reason": "既有行為"}
        for reply in ({"verdicts": [drop]}, [drop]):     # both shapes seen in real runs
            with self.subTest(type(reply).__name__):
                self.skeptic("s1", json.dumps(reply))
                self.run_pass(spawned=1)
                vetting = self.events()[-1]["vetting"]
                self.assertEqual(vetting["status"], "ok")
                self.assertEqual(vetting["verdicts"], [drop])
                self.assertEqual(vetting["candidates"], ["vet C1"])

    def test_missing_or_unparsable_skeptic_reply_is_not_read_as_nothing_dropped(self):
        self.run_pass(spawned=1)
        self.skeptic("s2", "I think it is fine")
        self.run_pass(session="s2", spawned=1)
        self.assertEqual([e["vetting"]["status"] for e in self.events()],
                         ["unreadable", "unreadable"])

    def test_no_dispatch_is_none(self):
        self.skeptic("s1", "{}", kind="Explore")
        self.run_pass()
        self.assertEqual(self.events()[0]["vetting"], {"status": "none"})

    def test_failed_pass_is_recorded_without_stale_findings(self):
        self.assertEqual(self.run_pass(rc=1), 1)
        self.assertEqual((self.events()[0]["rc"], self.events()[0]["findings"]), (1, None))

    def test_recording_failure_never_reaches_the_review(self):
        (self.root / "reviews" / "_passes").write_text("not a folder")
        with self.assertLogs("mr_sentinel.pass_log", "ERROR"):
            self.assertEqual(self.run_pass(), 0)

    def test_deep_check_after_an_appeal_has_its_own_kind(self):
        import appeal
        self.context = self.context.rename(self.work / appeal.DEEP_GATE_CONTEXT)
        self.run_pass()
        self.assertEqual(self.events()[0]["kind"], "appeal_confirm")


class TestCodexPasses(WorkDir):
    def run_pass(self, replies, mode="deep"):
        with mock.patch.object(codex_engine, "_exec_pass", side_effect=replies):
            return codex_engine.run_review(self.work, self.context, self.out, "/wt",
                                           CODEX_CFG, mode)

    def test_candidates_and_verdicts(self):
        verdict = {"index": 0, "verdict": "drop", "reason": "r"}
        self.assertEqual(self.run_pass([json.dumps({"findings": [FINDING]}),
                                        json.dumps({"verdicts": [verdict]})]), 0)
        event = self.events()[0]
        self.assertEqual(event["vetting"]["verdicts"], [verdict])
        self.assertEqual(event["vetting"]["candidates"][0]["title"], "T")
        self.assertEqual(event["findings"], [])

    def test_failure(self):
        self.assertEqual(self.run_pass([RuntimeError("x")]), 1)
        self.assertEqual((self.events()[0]["rc"], self.events()[0]["vetting"]),
                         (1, {"status": "unreadable"}))


class TestReport(WorkDir):
    def test_summary(self):
        base = {"head_sha": "h", "rc": 0, "seconds": 10}
        rec = lambda kind, **kw: pass_log.record(self.work, "pass", **{**base, "kind": kind, **kw})
        rec("lite", findings=[], usage={"cost_usd": 0.2})
        rec("deep", findings=[FINDING], usage=None, vetting={"status": "ok", "verdicts": [
            {"verdict": "drop", "reason": "r"}, {"verdict": "keep"}]})
        rec("deep", findings=[], vetting={"status": "unreadable"})      # not after a lite one
        pass_log.record(self.work, "round", mode="deep", findings=[FINDING], posted=1,
                        dropped={"held_back": [FINDING]})
        events = self.events()
        s = pass_report.summarize(events)
        self.assertEqual(s["confirmation"], {"passes": 1, "found_something": 1, "findings": 1})
        self.assertEqual((s["vetting"]["keep"], s["vetting"]["drop"]), (1, 1))
        self.assertEqual(s["dropped_by_script"], {"held_back": 1})
        self.assertIsNone(s["passes"]["deep"]["avg_cost_usd"])
        text = pass_report.render(s, None)
        self.assertIn("1 次裁決讀不到", text)
        self.assertEqual([d["by"] for d in pass_report.drops(events)], ["skeptic", "held_back"])

    def test_outcomes_come_from_the_history(self):
        db = self.root / "h.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE findings(note_id, mr_id, body, status, appeal_verdict)")
        conn.execute("INSERT INTO findings VALUES (1, 100, 'x T y', 'closed', 'fixed')")
        conn.commit()
        conn.close()
        pass_log.record(self.work, "round", mode="deep", posted=2, dropped={},
                        findings=[FINDING, {"title": "gone", "gate": "g"}])
        self.assertEqual(pass_report.outcomes(self.events(), db),
                         {"review": {"fixed": 1}, "gate": {"unknown": 1}})

    def test_broken_lines_are_counted_not_hidden(self):
        pass_log.record(self.work, "round", mode="deep", findings=[], posted=0)
        path = self.root / "reviews" / "_passes" / "passes.jsonl"
        path.write_text(path.read_text() + "{half\n")
        self.assertEqual(pass_report.load(path)[1], 1)
        self.assertEqual(pass_report.load(path, since="2999-01-01")[0], [])

    def test_nothing_recorded_yet_is_an_error(self):
        with mock.patch.object(pass_report, "PASSES", self.root / "none.jsonl"), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(pass_report.main([]), 1)


if __name__ == "__main__":
    unittest.main()
