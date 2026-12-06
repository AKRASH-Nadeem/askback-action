"""What the action decides on its own. askback is replaced by a script that writes what it is
told to; the real one runs in `.github/workflows/test.yml`.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import run as action  # found through the path above

FAKE = """
import json, os, sys
from pathlib import Path
args = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
reports = Path(args["--reports-dir"])
reports.mkdir(parents=True)
for fmt in os.environ.get("FAKE_WRITES", "").split(","):
    if fmt == "json":
        (reports / "askback.json").write_text(os.environ["FAKE_REPORT"], encoding="utf-8")
    elif fmt:
        (reports / ("askback." + fmt)).write_text("fake " + fmt, encoding="utf-8")
print("FAILED: something" if os.environ["FAKE_EXIT"] != "0" else "PASSED: something")
sys.exit(int(os.environ["FAKE_EXIT"]))
"""


def report(checks: int = 2, unmeasured: int = 0, incomplete: bool = False) -> str:
    data = {
        "summary": {
            "total": 4,
            "passed": 3,
            "pass_rate": 0.75,
            "critical_failures": 1,
            "unmeasured_checks": unmeasured,
        },
        "cases": [{"results": [{"checks": [{}] * checks}]}],
    }
    if incomplete:
        data["incomplete"] = {"reason": "budget"}
    return json.dumps(data)


class Run(unittest.TestCase):
    def go(
        self, exit_code: int = 0, writes: str = "json,html,md", body: str | None = None,
        **inputs: str
    ) -> tuple[int, dict[str, str], str, str]:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        work = Path(temp.name)
        fake = work / "fake.py"
        fake.write_text(FAKE, encoding="utf-8")
        env = {
            **action.os.environ,
            "RUNNER_TEMP": str(work),
            "GITHUB_OUTPUT": str(work / "output"),
            "GITHUB_STEP_SUMMARY": str(work / "summary"),
            "INPUT_CONFIG": "askback.yaml",
            "INPUT_SUITES": "",
            "INPUT_FORMAT": "json,html",
            "INPUT_REDACTION": "ci",
            "INPUT_BASELINE": "",
            "INPUT_UPLOAD_SARIF": "false",
            "INPUT_PR_COMMENT": "false",
            "INPUT_FAIL_ON_UNMEASURED": "false",
            "INPUT_WORKING_DIRECTORY": str(work),
            "FAKE_EXIT": str(exit_code),
            "FAKE_WRITES": writes,
            "FAKE_REPORT": report() if body is None else body,
            **{f"INPUT_{k.upper()}": v for k, v in inputs.items()},
        }
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            code = action.run(env, [sys.executable, str(fake)])
        outputs = dict(
            line.split("=", 1) for line in (work / "output").read_text("utf-8").splitlines()
        )
        return code, outputs, (work / "summary").read_text("utf-8"), log.getvalue()

    def test_a_failed_run_that_wrote_its_report_is_a_failure(self) -> None:
        for exit_code in (1, 2, 3):
            code, outputs, _, _ = self.go(exit_code)
            self.assertEqual(code, exit_code)
            self.assertEqual(outputs["exit-code"], str(exit_code))
            self.assertTrue(outputs["report-path"].endswith("askback.json"))

    def test_a_pass_reports_its_outputs(self) -> None:
        code, outputs, summary, _ = self.go(0)
        self.assertEqual((code, outputs["pass-rate"]), (0, "0.75"))
        self.assertIn("| Checks that ran | 2 |", summary)

    def test_exit_zero_with_no_report_does_not_pass(self) -> None:
        code, outputs, summary, _ = self.go(0, writes="")
        self.assertEqual((code, outputs["exit-code"], outputs["report-path"]), (3, "3", ""))
        self.assertEqual(outputs["pass-rate"], "")
        self.assertIn("nothing is known to have been measured", summary)

    def test_exit_zero_without_every_report_asked_for_does_not_pass(self) -> None:
        self.assertEqual(self.go(0, writes="json,md")[0], 3)

    def test_a_report_missing_its_unmeasured_count_is_not_read_as_zero(self) -> None:
        data = json.loads(report())
        del data["summary"]["unmeasured_checks"]
        code, outputs, summary, _ = self.go(0, body=json.dumps(data))
        self.assertEqual((code, outputs["pass-rate"]), (3, ""))
        self.assertNotIn("Checks not measured", summary)

    def test_the_unmeasured_count_reaches_the_summary_and_an_annotation(self) -> None:
        _, _, summary, log = self.go(0, body=report(unmeasured=7))
        self.assertIn("| **Checks not measured** | **7** |", summary)
        self.assertIn("::warning title=askback: not measured::7 check(s)", log)

    def test_a_run_that_measured_nothing_says_so(self) -> None:
        _, _, summary, log = self.go(0, body=report(checks=0))
        self.assertIn("This run measured nothing", summary)
        self.assertIn("::warning title=askback: not measured", log)

    def test_an_incomplete_run_has_no_pass_rate(self) -> None:
        self.assertEqual(self.go(3, body=report(incomplete=True))[1]["pass-rate"], "")

    def test_refused_inputs_never_run(self) -> None:
        for inputs in (
            {"redaction": "full"},
            {"redaction": "FULL"},
            {"config": ""},
            {"format": "json,pdf"},
            {"upload_sarif": "yes"},
            {"pr_comment": "1"},
            {"fail_on_unmeasured": "yes"},
        ):
            with self.subTest(inputs):
                code, outputs, _, _ = self.go(0, **inputs)
                self.assertEqual((code, outputs["report-path"]), (3, ""))

    def test_askback_output_cannot_issue_workflow_commands(self) -> None:
        log = self.go(1)[3]
        token = re.search(r"::stop-commands::(\w+)", log)
        assert token
        inside = log[token.end() : log.index(f"::{token[1]}::")]
        self.assertIn("FAILED: something", inside)

    def test_sarif_and_comment_are_off_unless_asked(self) -> None:
        outputs = self.go(1, writes="json,html,md,sarif")[1]
        self.assertNotIn("sarif-path", outputs)
        self.assertNotIn("comment-path", outputs)

    def test_sarif_and_comment_when_asked(self) -> None:
        _, outputs, _, _ = self.go(
            1, writes="json,html,md,sarif", upload_sarif="true", pr_comment="true"
        )
        self.assertTrue(outputs["sarif-path"].endswith("askback.sarif"))
        self.assertIn("comment-path", outputs)


class Arguments(unittest.TestCase):
    def test_fail_on_unmeasured_is_askbacks_flag_and_off_by_default(self) -> None:
        env = {"INPUT_CONFIG": "c.yaml"}
        self.assertNotIn("--fail-on-unmeasured", action.build_arguments(env, Path("r"))[0])
        env["INPUT_FAIL_ON_UNMEASURED"] = "true"
        self.assertIn("--fail-on-unmeasured", action.build_arguments(env, Path("r"))[0])

    def test_redaction_defaults_to_ci_and_overrides_the_config(self) -> None:
        args, _ = action.build_arguments({"INPUT_CONFIG": "c.yaml"}, Path("r"))
        self.assertIn("--redaction=ci", args)
        self.assertNotIn("--compare-baseline", args)

    def test_suites_and_baseline(self) -> None:
        env = {"INPUT_CONFIG": "c.yaml", "INPUT_SUITES": "a, b\nc", "INPUT_BASELINE": "base.json"}
        args, _ = action.build_arguments(env, Path("r"))
        self.assertEqual([a for a in args if a.startswith("--suite")], ["--suite=a", "--suite=b", "--suite=c"])
        self.assertIn("--compare-baseline", args)
        self.assertIn("--baseline=base.json", args)


class Metadata(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit(self) -> None:
        for path in [ROOT / "action.yml", *(ROOT / ".github" / "workflows").glob("*.yml")]:
            for ref in re.findall(r"^\s*(?:- )?uses:\s*(\S+)", path.read_text("utf-8"), re.MULTILINE):
                if not ref.startswith("./"):
                    self.assertRegex(ref, r"@[0-9a-f]{40}$", path.name)

    def test_ci_tests_the_askback_release_the_action_installs(self) -> None:
        action_yml = (ROOT / "action.yml").read_text("utf-8")
        workflow = (ROOT / ".github/workflows/test.yml").read_text("utf-8")
        pinned = re.findall(r'default: "askback\[http\]==([\d.]+)"', action_yml)
        self.assertEqual(len(pinned), 1)
        self.assertEqual(re.findall(r"ref: [0-9a-f]{40} # askback v([\d.]+)", workflow), pinned)


class Install(unittest.TestCase):
    def test_empty_package_raises_input_error(self) -> None:
        with mock.patch.object(action, "stream") as stream:
            with self.assertRaises(action.InputError):
                action.install("", Path("/tmp/work"), {})
            stream.assert_not_called()

    def test_venv_failure_does_not_retry(self) -> None:
        with (
            mock.patch.object(action, "stream", return_value=(1, "venv error")) as stream,
            mock.patch.object(action.time, "sleep") as sleep,
        ):
            with self.assertRaises(action.InputError):
                action.install("askback==0.2.2", Path("/tmp/work"), {})
            self.assertEqual(stream.call_count, 1)
            sleep.assert_not_called()

    def test_succeeds_on_first_attempt(self) -> None:
        with (
            mock.patch.object(action, "stream", return_value=(0, "")) as stream,
            mock.patch.object(action.time, "sleep") as sleep,
        ):
            exe = action.install("askback==0.2.2", Path("/tmp/work"), {})
            self.assertEqual(exe.name, "askback")
            self.assertEqual(stream.call_count, 2)
            sleep.assert_not_called()

    def test_succeeds_on_retry(self) -> None:
        results = [(0, ""), (1, "err1"), (1, "err2"), (1, "err3"), (0, "ok")]
        with (
            mock.patch.object(action, "stream", side_effect=results) as stream,
            mock.patch.object(action.time, "sleep") as sleep,
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            exe = action.install("askback==0.2.2", Path("/tmp/work"), {})
            self.assertEqual(exe.name, "askback")
            self.assertEqual(stream.call_count, 5)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [10, 30, 60])
            output = log.getvalue()
            self.assertIn("attempt 1/4 failed", output)
            self.assertIn("attempt 2/4 failed", output)
            self.assertIn("attempt 3/4 failed", output)

    def test_fails_after_all_attempts(self) -> None:
        results = [(0, ""), (1, "err1"), (1, "err2"), (1, "err3"), (1, "err4")]
        with (
            mock.patch.object(action, "stream", side_effect=results) as stream,
            mock.patch.object(action.time, "sleep") as sleep,
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            with self.assertRaises(action.InputError) as ctx:
                action.install("askback==0.2.2", Path("/tmp/work"), {})
            self.assertIn("4 attempts", str(ctx.exception))
            self.assertEqual(stream.call_count, 5)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [10, 30, 60])
            output = log.getvalue()
            for attempt in range(1, 5):
                self.assertIn(f"attempt {attempt}/4 failed", output)


if __name__ == "__main__":
    unittest.main()
