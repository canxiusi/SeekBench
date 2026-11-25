# Optional task configuration summary

A task README remains optional. Existing handwritten READMEs produce a warning
because their configuration claims are not automatically checked. This tool adds
an opt-in managed block derived from selected `task.toml` fields: task name and
version, category/language/difficulty, agent and verifier network modes and time
limits, and declared environment resources. It does not infer narrative accuracy,
copy measured scores, or insert reference answers.

Preview a candidate without changing task files:

```sh
python3 -B tools/task-readme/generate.py tasks/example > /tmp/example-readme-review.md
```

Alternatively, use `--output /tmp/example-readme-review.md`; this refuses an
existing destination and rejects destinations inside the source task or the
repository's `tasks/` tree, including symbolic-link aliases. Review the candidate
and adopt it only in an authorized task-editing change. Update that task's manifest
as part of adoption. This CI development does not adopt blocks into original tasks.

The block is delimited by `BEGIN WSB MANAGED CONFIG` and `END WSB MANAGED CONFIG`
HTML comments. Once present, stale content, malformed marker lines, reversed
markers and duplicate blocks fail `ci_checks/check-task-readme.py`. Regeneration
replaces only that block and preserves the surrounding authored text. New blocks
are prepended to existing handwritten documents, leaving those documents intact.

```sh
python3 -B tools/task-readme/generate.py --check tasks/example
python3 -B ci_checks/check-task-readme.py tasks/example
```

Checking missing or handwritten READMEs remains non-blocking. A generated summary
checks the displayed fields only: it does not verify prose, require TBS Hub author
metadata, or claim that omitted fields or inherited runtime defaults were checked.
