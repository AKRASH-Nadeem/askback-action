# askback-action

Runs [askback](https://github.com/Raj-Purohith-Arjun/askback) in a workflow and fails the job on
its exit code.

```yaml
- uses: Raj-Purohith-Arjun/askback-action@v1
  with:
    config: askback.yaml
```

Check your repository out first, and start the agent your config points at, or point it at a
deployed one. askback has been validated against very little real traffic: read its README's
Status table before relying on a green run.

## What passes and what fails

| Exit | Meaning | Job |
|---:|---|---|
| 0 | passed | green |
| 1 | a case or gate failed, or `fail-on-unmeasured` did | red |
| 2 | regression against `baseline` | red |
| 3 | could not be judged: bad config or input, install failed, reports missing | red |

A report being written says nothing about the result: a failed run writes one too.

**A green check is not "everything was checked".** The job summary states how many checks ran and
how many checks, cases and samples were not measured, and the run carries a warning when any were.
Not measured does not by itself fail the job: read the count, or set `fail-on-unmeasured: "true"`.

## Inputs

| Input | Default | |
|---|---|---|
| `config` | required | Without one askback would grade its own demo agent. |
| `suites` | all the config selects | Comma, space or newline separated. |
| `format` | `json,html` | `json,html,xlsx,md,junit,sarif`. `json` and `md` are always written. `xlsx` needs the `excel` extra in `askback-package`. |
| `redaction` | `ci` | `ci` or `metrics_only`. `full` is refused. Overrides the config. |
| `baseline` | none | A baseline file; a regression against it is exit 2. |
| `fail-on-unmeasured` | `false` | Fails a run askback passed if anything was unmeasured, as the pytest plugin's `--askback-fail-on-unmeasured` does. Installs pytest beside askback. |
| `upload-sarif` | `false` | Needs `security-events: write`; fails on a pull request from a fork. |
| `pr-comment` | `false` | A new comment on each run. Needs `pull-requests: write`; fails on a fork. |
| `github-token` | `github.token` | For the comment. |
| `working-directory` | `.` | Relative paths in the config are read from here. |
| `python-version` | `3.12` | For askback only; the job's Python is unchanged. |
| `askback-package` | `askback[http]==0.2.0` | What pip installs. |

`ci` redaction does **not** promise that a reply excerpt is free of internal content, and the log of
a public repository is public. Where the answer itself is sensitive, use `metrics_only`.

## Outputs

`exit-code`, `pass-rate` (0 to 1, empty when there is none) and `report-path` (the JSON report, in
the runner's temporary directory). To keep the reports:

```yaml
- uses: Raj-Purohith-Arjun/askback-action@v1
  id: askback
  with:
    config: askback.yaml
- if: ${{ !cancelled() && steps.askback.outputs.report-path != '' }}
  uses: actions/upload-artifact@v7
  with:
    name: askback-report
    path: ${{ steps.askback.outputs.report-path }}
```

## Which askback

The default is askback 0.2.0 from PyPI. Do not go back to 0.1.0: checks in it passed without their
input. askback's dependencies are resolved at run time and are not pinned.

Linux runners are what CI tests.

## Releasing

Push a `vX.Y.Z` tag. The release workflow runs the tests and then moves `vX` to it.
