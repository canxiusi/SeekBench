# Source search discovery

The source workflow uses the operator's existing Volcengine Ark `arkweb_mcp.py`
search adapter. It calls `_search`, which merges two searches (verbatim and
keyword rewrite) and returns provider `url_citation` annotations. It never calls
`fetch` or downloads registered source URLs. The old `check_reachability.py`
remains a legacy manual diagnostic; it is no longer scheduled or invoked by the
source workflow. Its historical HTTP results are a different measurement.

Plan locally without credentials or network:

```sh
python3 ci/sources/check_search.py --output search-plan
```

On the configured search host, use a fresh output directory:

```sh
"$SEARCH_PYTHON" ci/sources/check_search.py --output search-results \
  --adapter "$SEARCH_ADAPTER" --max-queries 129 --execute
```

The adapter path refers to trusted operator code, never a downloaded task file.
Credentials stay in that host's existing environment. `--execute` is explicit:
the plan counts unique valid URLs plus one positive control, with two API calls
per query. A cap below the complete plan refuses execution before loading the
adapter. No automatic retries or recurring paid schedule are configured.
Provider usage is recorded separately in `provider-usage.jsonl`; token counts
are not a price estimate. An interrupted run retains its plan and per-source
progress but cannot claim a complete report.

The control must return a citation on `docs.python.org` before the source batch
starts. Exact URL matches retain query strings and versions; fragments are
ignored. An arXiv abstract/PDF/HTML alias with the same paper number is separately
reported as **version unverified**, including when the cited version differs.
A different URL on the same host is not a match. No citation does not prove a
source is absent; a citation does not prove full text, correct facts, or the
required version is available. These observations do not change task scores.

The workflow is manual and default-branch-only. Configure a trusted runner with
the `websearch-sources` label and repository variables `SEARCH_PYTHON` and
`SEARCH_ADAPTER`. No service address, credential or private installation path
is committed. Summary, plan and citation report pass artifact inspection before
upload; raw provider logs stay on the search host. API/control failures and
invalid metadata fail the measurement. Citation misses and malformed registered
URLs remain advisory findings.

## Agent trial search protocol

Current trial CI uses `ark-search-only-v1` through `rl-validation/code/runner/ark_search.py` and the local MCP proxy. Each search makes two Volcengine Responses requests: the original query and a keyword rewrite. Only structured `url_citation` annotations become results; text containing URLs is not treated as evidence. Results are deduplicated with the original-query results first. No source URL is requested, and API redirects are refused. A failed leg is reported as partial; two failed legs return a tool error without fallback.

The plan records the explicit provider model and `search_only: true`. The API key remains on the runner. This is a changed tool protocol relative to historical search/fetch baselines; do not pool these runs without reporting the difference. Search-only constrains this MCP tool surface, not arbitrary shell networking by an agent with public network access. The existing task network contracts are unchanged.
