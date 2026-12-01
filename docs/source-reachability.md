# Source reachability

This document describes legacy HTTP measurements taken before the source policy
changed to search-only inspection. The current workflow is documented in
[source-search.md](source-search.md); it never crawls source URLs.

`ci/sources/check_reachability.py` is retained for interpreting old evidence and
offline regression controls. Do not run its network mode under the current
search-only policy. Inventory-only mode remains available without network:

```sh
python3 -B ci/sources/check_reachability.py --inventory-only
```

## Reading observations

- `reachable`: nonempty HTTP 2xx response, completed transfer and no recognized challenge marker.
- `challenge`: recognized Cloudflare challenge, including an HTTP 200 “Just a moment” page.
- `forbidden`: HTTP 403 without a recognized challenge body.
- `http_error`: other HTTP failure or unresolved redirect.
- `timeout`, `transport_error`: time budget exhausted or curl failed (DNS, TLS, connection, etc.).
- `size_limit`: response exceeds the 2 MiB limit; not counted as reachable because the transfer
  was not verified. Large papers or repository pages may legitimately have this status.
- `empty_response`: successful HTTP status but no body.
- `invalid_url`: malformed/unsupported URL or apparent prose contamination; no request is made.
- `not_measured`: inventory-only mode; makes no network requests.

URLs are deduplicated per task and across a run. Metadata-only notes are not URLs. Missing or malformed
metadata is reported, and tasks with no URLs remain visible as `NO_URLS`. Metadata lacks a uniform
load-bearing marker, so all registered URLs are checked rather than guessing which are essential.
A task is `OK` only when every registered URL is reachable and there are no metadata errors;
other measured tasks are `WARN`. Inventory-only tasks are always `NOT_MEASURED`.

Reachability is an HTTP observation, not proof that the returned content contains the necessary facts,
that all full text is accessible, or that every bot challenge was detected. No fallback URL is invented,
no metadata is repaired, and no response body or curl stderr is retained in the report. Redirects are
limited to five and HTTP(S); individual requests are bounded by time and response size.

Source failures are advisory (exit 0 with observations). Invalid CLI settings, missing curl or a script
failure remain workflow errors rather than being silently counted as successful measurements. There is no active HTTP reachability workflow.

## Regression controls

The standard-library test suite uses a local HTTP server with real curl for success, ordinary curl UA,
redirect, 403, 404, challenge, timeout, empty and oversized responses. Additional cases cover curl
transport errors, invalid URLs that must not be fetched, both metadata formats, deduplication, malformed
metadata, report counts and inventory-only mode. No external service is needed for these controls.
