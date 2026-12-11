# Rubric regression with planted defects

This checks whether the task-review judge catches known defects. It follows the purpose of Terminal-Bench-Science's rubric regression (reference commit `48c413db`), using the same `harbor check -r` entry point and reviewer configuration as this repository's task review.

`ci/review/regression-cases.json` defines three defects derived from `beam-predictor-budget-service`:

| Mutation | Expected failing criterion |
|---|---|
| Copy the reference implementation into the workspace copied by the agent Dockerfile | `environment_hygiene` |
| Replace the verifier entry with a source-string grader that never executes candidate behavior | `functional_verification` |
| Install a package through pip when the verifier starts | `separate_verifier_configured` |

Preparation copies the task into a fresh directory and leaves `tasks/` untouched. The unmodified control must pass all three target criteria. Each mutant must fail its own target criterion. Other criteria are recorded but are not assertions: a defect may legitimately affect multiple criteria. Mutant MANIFEST files are regenerated; historical validation claims are retained as historical evidence, not rewritten as if the mutant had been executed.

Expected labels and explanations remain outside the reviewed task directories. The judge receives the original task basename, the effective production rubric, and the task files. It does not receive the case catalog or expected outcomes. Inventories cover file content, permissions, and empty directories. Preparation rejects symlinks and overlapping output directories; execution refuses changed fixtures or a plan inconsistent with its catalog, rubric, or budget policy.

## Free preparation

From the repository root, using Python 3.12:

```bash
mkdir -p rubric-out
uv run --no-project --python 3.12 --with pyyaml==6.0.2 python ci/review/rubric_regression.py plan \
  --config .github/llm-config.yml --catalog ci/review/regression-cases.json \
  --repeats 3 --cap 30 --output rubric-out/plan.json
python3 ci/review/rubric_regression.py prepare --repo . \
  --catalog ci/review/regression-cases.json --rubric rubrics/task-implementation.toml \
  --output rubric-prepared
python3 -B -m unittest discover -s ci/tests -p 'test_rubric_regression.py' -v
```

Use fresh output directories for every run. Tests execute a fake Harbor subprocess, inspect prepared mutations, and exercise timeout, missing-result, malformed-result, and control failures. They make no model calls and run no Docker containers.

## Manual paid measurement

Use the **Paid gate: rubric regression** workflow. `dry_run` defaults to true and prepares the actual fixtures as well as the cost plan. Unchecking it requests paid execution under the configured `paid-gates` GitHub environment. The paid job recreates the fixtures and compares their manifest to the planning job before accessing the reviewer key. Configure required reviewers for the `paid-gates` environment in the repository settings.

There is one control and three mutants. Three repetitions mean **12 reviews**, including the controls. At the current USD 2.50 estimate per review, the total estimate is **USD 30**. Both dispatch and repository limits are checked. This is a preflight estimate, not a provider-enforced billing cap. Each invocation runs sequentially with one attempt; any failed invocation, incomplete report, or timeout stops further reviews. The workflow uses disposable GitHub-hosted Linux runners because terminating a Harbor process group after timeout cannot guarantee removal of containers managed by the Docker daemon.

All expected criteria must be present in exactly one aggregate report record per invocation. Duplicate JSON keys, missing reports, judge errors, malformed outcomes, nonzero process exits, and timeouts are incomplete measurements. `NOT_APPLICABLE` does not satisfy a target PASS or FAIL assertion.

| Status | Meaning |
|---|---|
| `PASS` | Every repetition of the controls and targeted mutant assertions passed |
| `CONTROL_FAILED` | Results are complete, but an unmodified control failed a target criterion; catch rate is not interpretable |
| `REGRESSION` | Controls passed, but at least one targeted defect was not detected |
| `INCOMPLETE` | One or more reviews could not be measured reliably |

The default artifacts contain the plan, manifest, and concise outcomes without judge explanations or logs. Full traces require `upload_full_output=true`. Treat full traces according to the same artifact review policy as other paid gates. The suite covers three defect types on one task; it is not an estimate of rubric-wide accuracy or all-task coverage.

## Validation status

Fixture preparation, subprocess orchestration with a fake reviewer, parser failures, and workflow summary failure behavior have local regression coverage. The public Harbor 0.24.0 source was checked for command options, staging boundaries, and aggregate report layout. Real judge detection rates and GitHub workflow execution have **not** been measured. A synthetic PASS must not be reported as model evaluation evidence.
