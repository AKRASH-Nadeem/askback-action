"""The action's one script: install askback, run it, report, and exit with its exit code.

The job's result is askback's exit code. A written report is never evidence of success: a run
that failed its gates writes one too. Two things overrule a pass, never a failure: exit 0
without the reports that were asked for becomes exit 3, because nothing can be shown to have
been measured, and `fail-on-unmeasured` turns it into exit 1.

Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

EXIT_OK, EXIT_FAILED, EXIT_ERROR = 0, 1, 3
MEANING = {
    0: "passed",
    1: "a gate failed",
    2: "regression against the baseline",
    3: "the run could not be judged",
}
FORMATS = ("json", "html", "xlsx", "md", "junit", "sarif")
#: `full` is absent on purpose. askback refuses it only while `CI` is set; this does not depend on that.
REDACTION = ("ci", "metrics_only")
STEM = "askback"
#: GitHub drops a job summary over 1 MiB whole.
_MAX_GATE_TEXT = 100_000
_MAX_COMMENT = 60_000
_MAX_UNMEASURED_LINES = 50
#: Installed only for `fail-on-unmeasured`: askback's pytest plugin imports it. The version
#: askback's own constraints.txt pins.
PYTEST = "pytest==9.2.0"
#: Run by the Python askback is installed in. The plugin's own function, so the input and
#: `--askback-fail-on-unmeasured` cannot come to disagree about what unmeasured means.
UNMEASURED = """
import json, sys
from askback.evaluation.results import RunReport
from askback.pytest_plugin import unmeasured
with open(sys.argv[1], encoding="utf-8") as handle:
    print(json.dumps(unmeasured(RunReport.from_dict(json.load(handle)))))
"""


class InputError(Exception):
    """An input the run cannot start from."""


def flag(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name, "").strip().lower()
    if value not in {"", "true", "false"}:
        raise InputError(f"{name[6:].lower().replace('_', '-')} must be true or false, got {value!r}.")
    return value == "true"


def build_arguments(env: Mapping[str, str], reports: Path) -> tuple[list[str], list[str]]:
    """The `askback` arguments for these inputs, and the formats that must exist afterwards."""
    config = env.get("INPUT_CONFIG", "").strip()
    if not config:
        # With no config askback grades its built-in demo agent, which passes. In someone's CI
        # that is a green check over nothing of theirs.
        raise InputError("config is required: without one only askback's demo agent would be graded.")
    redaction = env.get("INPUT_REDACTION", "").strip() or "ci"
    if redaction not in REDACTION:
        raise InputError(
            f"redaction must be one of {', '.join(REDACTION)}; got {redaction!r}. "
            "'full' is for local runs: this log and its artifacts can be public."
        )
    asked = [f.strip() for f in env.get("INPUT_FORMAT", "").split(",") if f.strip()]
    if unknown := [f for f in asked if f not in FORMATS]:
        # askback only warns about these, and the report the caller wanted would be missing.
        raise InputError(f"unknown format {', '.join(unknown)}; expected {', '.join(FORMATS)}.")
    extra = ["sarif"] if flag(env, "INPUT_UPLOAD_SARIF") else []
    formats = list(dict.fromkeys(["json", "md", *asked, *extra]))

    # `--quiet`: the per-case progress lines are printed before redaction. `=` forms: a value
    # starting with a dash stays a value.
    args = [
        f"--config={config}",
        "eval",
        "--quiet",
        f"--format={','.join(formats)}",
        f"--redaction={redaction}",
        f"--reports-dir={reports}",
        f"--name={STEM}",
    ]
    args += [f"--suite={s}" for s in re.split(r"[,\s]+", env.get("INPUT_SUITES", "")) if s]
    if baseline := env.get("INPUT_BASELINE", "").strip():
        args += ["--compare-baseline", f"--baseline={baseline}"]
    return args, formats


def report_file(reports: Path, fmt: str) -> Path:
    return reports / f"{STEM}.{'junit.xml' if fmt == 'junit' else fmt}"


def read_counts(path: Path) -> dict[str, object] | None:
    """What the JSON report says was and was not measured; None if it cannot be read as one.

    No count is defaulted: a missing `unmeasured_checks` read as 0 would claim everything ran.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        summary = data["summary"]
        cases = data["cases"]
        return {
            "total": int(summary["total"]),
            "passed": int(summary["passed"]),
            "pass_rate": float(summary["pass_rate"]),
            "critical": int(summary["critical_failures"]),
            "unmeasured_checks": int(summary["unmeasured_checks"]),
            # askback writes this one only when it is above zero.
            "unmeasured_cases": int(summary.get("unmeasured", 0)),
            "unmeasured_samples": sum(
                1 for c in cases for s in c.get("samples", []) if s.get("unmeasured")
            ),
            "checks_run": sum(len(r["checks"]) for c in cases for r in c["results"]),
            "incomplete": bool(data.get("incomplete")),
            "selection": data.get("selection") or {},
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"::error::Cannot read the report ({type(exc).__name__}: {exc}).")
        return None


def render_summary(code: int, counts: Mapping[str, object] | None, notes: list[str]) -> str:
    lines = [f"## askback: {MEANING.get(code, 'failed unexpectedly')} (exit {code})", ""]
    lines += [f"**{note}**\n" for note in notes]
    if counts is None:
        lines += ["No report could be read, so **nothing is known to have been measured**."]
        return "\n".join(lines) + "\n"
    if counts["checks_run"] == 0:
        lines += ["**This run measured nothing: no check ran.**", ""]
    if counts["selection"]:
        lines += ["**Partial run:** only a selection of the suites was graded.", ""]
    if counts["incomplete"]:
        lines += ["**Incomplete run:** it stopped early and has no pass rate.", ""]
    lines += [
        "| Measured | |",
        "|---|---:|",
        f"| Checks that ran | {counts['checks_run']} |",
        f"| **Checks not measured** | **{counts['unmeasured_checks']}** |",
        f"| **Cases not measured** | **{counts['unmeasured_cases']}** |",
        f"| Samples not measured | {counts['unmeasured_samples']} |",
        f"| Cases passed | {counts['passed']} of {counts['total']} |",
        f"| Failing critical checks | {counts['critical']} |",
        "",
        "Not measured is neither passed nor failed. A passing case can hold unmeasured checks.",
    ]
    return "\n".join(lines) + "\n"


def gate_lines(output: str) -> str:
    """The verdict askback printed: from the first gate line to the end."""
    found = re.search(r"^(?:PASSED|FAILED|ERROR|UNCHECKED|error): ", output, re.MULTILINE)
    return output[found.start() :][:_MAX_GATE_TEXT] if found else ""


def stream(command: list[str], cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
    """Run `command`, copying its output to the log with workflow commands switched off.

    A finding can quote the agent's reply, and a reply must not be able to drive the runner.
    """
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}", flush=True)
    seen: list[str] = []
    try:
        with subprocess.Popen(
            command,
            cwd=cwd,
            env=dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as process:
            assert process.stdout is not None  # PIPE was asked for
            for line in process.stdout:
                print(line, end="", flush=True)
                seen.append(line)
        return process.returncode, "".join(seen)
    finally:
        print(f"\n::{token}::", flush=True)


def install(package: str, work: Path, env: Mapping[str, str], extra: list[str]) -> Path:
    """askback in a virtualenv of its own, so the caller's environment is not changed.

    Returns the directory holding the virtualenv's executables.
    """
    if not package:
        raise InputError("askback-package is empty.")
    venv = work / "venv"
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    for command in (
        [sys.executable, "-m", "venv", str(venv)],
        [str(scripts / "python"), "-m", "pip", "install", "--quiet", package, *extra],
    ):
        code, _ = stream(command, work, env)
        if code != 0:
            raise InputError(f"could not install askback (exit {code}); the log says why.")
    return scripts


def find_unmeasured(
    checker: list[str], report: Path, cwd: Path, env: Mapping[str, str]
) -> list[str] | None:
    """What went unmeasured, or None when that could not be found out."""
    try:
        done = subprocess.run(
            [*checker, str(report)],
            cwd=cwd,
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        lines = json.loads(done.stdout)
        if not isinstance(lines, list):
            raise TypeError("unexpected answer")
    except (OSError, TypeError, ValueError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        print(f"::error title=askback::Could not look for unmeasured checks: {_escape(detail[-2000:])}")
        return None
    return [str(line) for line in lines]


def apply_strictness(
    code: int, found: list[str] | None, notes: list[str]
) -> int:
    """The exit code with `fail-on-unmeasured` on. It overrules a pass and nothing else."""
    if found is None:
        notes.append("fail-on-unmeasured is on and could not be applied.")
        return code or EXIT_ERROR
    if not found:
        return code
    token = secrets.token_hex(16)
    shown = found[:_MAX_UNMEASURED_LINES]
    if len(found) > len(shown):
        shown.append(f"and {len(found) - len(shown)} more, in the JSON report")
    # The lines carry reasons from the report, so workflow commands are off around them.
    print("\n".join([f"::stop-commands::{token}", *shown, f"::{token}::"]), flush=True)
    passed = " askback's own gates passed." if code == EXIT_OK else ""
    notes.append(f"fail-on-unmeasured: {len(found)} unmeasured.{passed}")
    return code or EXIT_FAILED


def append(env: Mapping[str, str], name: str, text: str) -> None:
    with open(env[name], "a", encoding="utf-8") as handle:
        handle.write(text)


def run(
    env: Mapping[str, str], executable: list[str] | None = None, checker: list[str] | None = None
) -> int:
    """Everything the `run` step does. `executable` and `checker` replace the install, in tests."""
    work = Path(tempfile.mkdtemp(prefix="askback-", dir=env.get("RUNNER_TEMP") or None))
    # Fresh for every invocation, so a report left by an earlier one is never read as this one's.
    reports = work / "reports"
    outputs = {"exit-code": str(EXIT_ERROR), "pass-rate": "", "report-path": ""}
    code, output, notes, counts, formats = EXIT_ERROR, "", [], None, []
    markdown = ""
    try:
        args, formats = build_arguments(env, reports)
        cwd = Path(env.get("INPUT_WORKING_DIRECTORY", "").strip() or ".").resolve()
        if not cwd.is_dir():
            raise InputError(f"working-directory {cwd.name!r} is not a directory.")
        comment = flag(env, "INPUT_PR_COMMENT")
        strict = flag(env, "INPUT_FAIL_ON_UNMEASURED")
        child = {**env, "CI": "true", "PYTHONUTF8": "1"}
        command = executable
        if command is None:
            package = env.get("INPUT_PACKAGE", "").strip()
            scripts = install(package, work, child, [PYTEST] if strict else [])
            command = [str(scripts / "askback")]
            checker = [str(scripts / "python"), "-I", "-c", UNMEASURED]
        code, output = stream([*command, *args], cwd, child)
        if code < 0:
            notes.append(f"askback was killed by signal {-code}.")
            code = EXIT_ERROR
    except (InputError, OSError) as exc:
        notes.append(str(exc))
        comment = False
    else:
        json_report = report_file(reports, "json")
        if json_report.is_file():
            outputs["report-path"] = str(json_report)
            counts = read_counts(json_report)
        if missing := [f for f in formats if not report_file(reports, f).is_file()]:
            notes.append(f"Asked for but not written: {', '.join(missing)}.")
        if code == EXIT_OK and (missing or counts is None):
            notes.append("askback exited 0 without a complete report, so the run cannot pass.")
            code = EXIT_ERROR
        if counts is not None and not counts["incomplete"] and counts["total"]:
            outputs["pass-rate"] = str(counts["pass_rate"])
        if report_file(reports, "md").is_file():
            markdown = report_file(reports, "md").read_text(encoding="utf-8")
        if strict and counts is not None:
            found = find_unmeasured(checker, json_report, work, child) if checker else None
            code = apply_strictness(code, found, notes)
        sarif = report_file(reports, "sarif")
        if flag(env, "INPUT_UPLOAD_SARIF") and sarif.is_file():
            outputs["sarif-path"] = str(sarif)

    outputs["exit-code"] = str(code)
    summary = render_summary(code, counts, notes)
    if comment:
        # The counts and askback's own summary only: neither quotes a reply or a check detail.
        body = work / "comment.md"
        body.write_text(f"{summary}\n{markdown}"[:_MAX_COMMENT], encoding="utf-8")
        outputs["comment-path"] = str(body)
    if gates := gate_lines(output):
        # Tildes, longer than any fence a quoted reply is likely to hold.
        summary += f"\n### Gates\n\n~~~~~~~~text\n{gates.rstrip()}\n~~~~~~~~\n"

    append(env, "GITHUB_OUTPUT", "".join(f"{k}={v}\n" for k, v in outputs.items()))
    append(env, "GITHUB_STEP_SUMMARY", f"{summary}\n{markdown}")
    for note in notes:
        print(f"::error title=askback::{_escape(note)}")
    if counts is None:
        print("::warning title=askback::Nothing is known to have been measured.")
    elif counts["checks_run"] == 0 or counts["unmeasured_checks"] or counts["unmeasured_cases"]:
        print(
            f"::warning title=askback: not measured::{counts['unmeasured_checks']} check(s) and "
            f"{counts['unmeasured_cases']} case(s) were not measured; "
            f"{counts['checks_run']} check(s) ran."
        )
    if code != EXIT_OK:
        print(f"::error title=askback exit {code}::{MEANING.get(code, 'askback failed unexpectedly')}.")
    return code


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def post_comment(env: Mapping[str, str]) -> int:
    """Comment on the pull request this run belongs to. Asked for and failed is a failed step."""
    try:
        event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        pull = event.get("pull_request")
        if pull is None:
            print("::notice title=askback::pr-comment is on, but this run is not for a pull request.")
            return 0
        endpoint = f"repos/{env['GITHUB_REPOSITORY']}/issues/{int(pull['number'])}/comments"
        done = subprocess.run(
            ["gh", "api", endpoint, "--silent", "-F", f"body=@{env['COMMENT_PATH']}"],
            check=False,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"::error title=askback::Could not comment ({type(exc).__name__}: {_escape(str(exc))}).")
        return EXIT_ERROR
    if done.returncode != 0:
        print("::error title=askback::Could not comment. The job needs `pull-requests: write`.")
        return EXIT_ERROR
    return 0


if __name__ == "__main__":
    commands = {"run": run, "comment": post_comment}
    raise SystemExit(commands[sys.argv[1]](os.environ))
