import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import old_injection

DAO = 'sb.append(" AND name LIKE \'%" + name + "%\'");\nString q = "SELECT id FROM t WHERE a = 1";\n'
EDIT = "@@ -1,1 +1,1 @@\n-a\n+b\n"
CFG = {"language": "zh-TW"}


class OldInjectionCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.work = Path(d.name)
        self.wt = self.work / "wt"

    def source(self, path, text=DAO):
        (self.wt / path).parent.mkdir(parents=True, exist_ok=True)
        (self.wt / path).write_text(text)
        return {"new_path": path, "old_path": path, "diff": EDIT}


class TestFilesToCheck(OldInjectionCase):
    def paths(self, changes, settled=()):
        return [f["path"] for f in
                old_injection.files_to_check(changes, self.wt, list(settled), "zh-TW")]

    def test_only_changed_shipped_source_that_may_build_code(self):
        changes = [self.source("src/Dao.java"), self.source("src/Plain.java", "int a = 1;\n"),
                   self.source("docs/a.md"), self.source("tests/test_dao.py"),
                   {"new_path": "src/Deleted.java", "diff": EDIT}]
        self.assertEqual(self.paths(changes), ["src/Dao.java"])

    def test_a_file_the_mr_creates_has_nothing_old_in_it(self):
        self.assertEqual(self.paths([{**self.source("New.java"), "diff": "@@ -0,0 +1,2 @@\n+x\n"}]), [])

    def test_an_answered_finding_is_not_raised_again_unless_it_was_fixed(self):
        change = self.source("Dao.java")
        thread = {"finding": "`Dao.java`\n\n🟠 **Medium** · 既有問題：可注入", "settled_as": "reason"}
        self.assertEqual(self.paths([change], [thread]), [])
        self.assertEqual(self.paths([change], [{**thread, "settled_as": "fixed"}]), ["Dao.java"])
        self.assertEqual(self.paths([change], [{**thread, "finding": "`Dao.java`\n\n別的問題"}]),
                         ["Dao.java"])


class TestCheck(OldInjectionCase):
    def check(self, reply, rc=0, changes=None):
        def run(work, context, output, wt, cfg):
            if reply is not None:
                output.write_text(reply)
            return rc
        self.engine = mock.Mock()
        self.engine.run_old_injection.side_effect = run
        changes = [self.source("Dao.java")] if changes is None else changes
        return old_injection.check(self.engine, self.work, {"changes": changes}, self.wt, [], CFG)

    def test_a_finding_is_marked_as_not_this_mrs_doing(self):
        [f] = self.check(json.dumps({"findings": [
            {"file": "Dao.java", "severity": "high", "line": 9, "title": "可注入", "fix": "改綁定。"}]}))
        self.assertEqual((f["title"], f["severity"], f["line"], f["category"], f["pre_existing"]),
                         ("既有問題：可注入", "medium", None, "security", True))
        self.assertIn("回覆追蹤的卡號", f["fix"])

    def test_a_file_it_was_not_asked_about_is_dropped(self):
        self.assertEqual(self.check('{"findings": [{"file": "Other.java", "title": "x"}]}'), [])

    def test_nothing_to_check_costs_no_model_pass(self):
        self.assertEqual(self.check("", changes=[self.source("a.md")]), [])
        self.engine.run_old_injection.assert_not_called()

    def test_an_unfinished_pass_is_none_never_clean(self):
        with self.assertLogs("mr_sentinel.old_injection", "ERROR"):
            self.assertIsNone(self.check('{"findings": []}', rc=1))
            self.assertIsNone(self.check(None))
            self.assertIsNone(self.check('{"done": true}'))
            self.assertIsNone(self.check('{"findings": ["x"]}'))

    def test_last_rounds_output_is_never_read_as_this_ones(self):
        (self.work / old_injection.OUTPUT_NAME).write_text('{"findings": []}')
        with self.assertLogs("mr_sentinel.old_injection", "ERROR"):
            self.assertIsNone(self.check(None))


if __name__ == "__main__":
    unittest.main()
