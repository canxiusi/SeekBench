# runner/ — generic rollout executor

| File | Purpose |
|---|---|
| `run_rollouts.py` | Executor: any OpenAI-compatible endpoint + Harbor's built-in `opencode` agent + the task's own verifier |
| `mcp_proxy.py` | Local search MCP server. The rollout CLI uses DeepSeek or Tavily for `search` and `fetch`. The Ark configuration exposes `search` only. |
| `rollout_service.py` | Optional HTTP service on the Harbor host so a remote training loop can submit rollouts and pull results (`--runner http`) |
| `build_manifest.py` | Builds `manifest.json` from `tasks/` (schema in the file header) |
| `prebuild_images.sh` | Builds every task's agent image once with Harbor's `nop` agent so later rollouts hit the build cache |

`run_rollouts.py`, `mcp_proxy.py` and `rollout_service.py` use only the Python standard library (Python >= 3.10).
Harbor (tested with 0.24.0) and Docker must be installed on the host that runs them.

The manifest builder also uses the standard-library `tomllib` module and requires Python 3.11 or later. Use Python 3.12 for the commands below. From the repository root, [install the task packages](../../../harness/README.md#install-the-task-packages) before building the manifest.

## Usage

```bash
cd rl-validation/code
python3 runner/build_manifest.py --only ruff-default-ruleset-change      # writes ./manifest.json
export MY_KEY=...            # endpoint API key; only read from this variable, never printed or written to disk
export SEARCH_API_KEY=...    # search backend key (DeepSeek or Tavily), same handling
python3 runner/run_rollouts.py \
  --base-url https://api.example.com/v1 --model <model-name> --api-key-env MY_KEY \
  --tasks ruff-default-ruleset-change --n-per-task 4 --concurrency 3 --search on \
  --out runs/step0 --tag step0
```

- `--tasks`: task ids (space or comma separated), or `train`, `holdout`, `all` (by manifest `split`).
- `--concurrency` is capped by `MAX_PROJECT_CONTAINERS` (default 3, override with env `RL_MAX_CONTAINERS`).
  A cross-process slot directory (`--slot-dir`, flock) keeps the total number of concurrent Harbor trials of this
  project under the cap even if several executor processes run at once. `--harbor-wrap` optionally prefixes every
  `harbor` call with your own queueing script.
- Re-running with the same `--out` + `--tag` continues numbering (attempt starts at existing max + 1);
  `rollouts.jsonl` is append-only.
- On `SIGTERM` no new rollouts are started; running ones finish. `--dry-run` only prints the plan.
- Before each rollout the free space at `--disk-path` is checked (< 10 GB → not started, recorded as `env_error`).

Common options:

| Option | Default | Notes |
|---|---|---|
| `--context-limit` / `--output-limit` | 131072 / 32768 | Written into opencode `models.<m>.limit`. **Must fit the inference server's max length** (the RL validation used 40960 / 8192 against a 40960-token vLLM) |
| `--reasoning-field` | `reasoning_content` | Field carrying reasoning text; opencode echoes it back in later requests. Newer vLLM uses `reasoning`; use `none` for endpoints without reasoning |
| `--model-extra` | – | JSON merged into `models.<m>`, e.g. `'{"temperature":true,"options":{"temperature":1.0}}'` |
| `--opencode-config-extra` | – | JSON merged into opencode.json top level, e.g. `'{"compaction":{"auto":false}}'` |
| `--opencode-version` | `1.19.5` | Version used in the RL validation; other versions change the system prompt / tool descriptions |
| `--capture` | `on` | See below; `off` makes opencode call the endpoint directly |
| `--proxy-bind` | `auto` | Listen address of the capture and search proxies, see "Network" |
| `--search-backend` / `--search-key-env` | `deepseek` / `SEARCH_API_KEY` | Upstream of the local search MCP server |
| `--timeout-multiplier` | 1.5 | Applied to the task's agent/verifier timeouts |

## Connecting an arbitrary endpoint

Harbor's opencode agent merges `agents[].kwargs.opencode_config` verbatim into `~/.config/opencode/opencode.json`
inside the container. Each rollout's job file (`rollouts/<task>/<tag>__a<n>/harbor-job.yaml`) registers a custom provider:

```json
"provider": {"rlep": {
  "npm": "@ai-sdk/openai-compatible", "name": "RL endpoint",
  "options": {"baseURL": "<url>", "apiKey": "{env:RL_EP_TOKEN}"},
  "models": {"<model>": {"tool_call": true, "reasoning": true,
             "interleaved": {"field": "reasoning_content"},
             "limit": {"context": 131072, "output": 32768}}}}}
```

`model_name` is `rlep/<model>`. `RL_EP_TOKEN` is injected through `agents[].env: {"RL_EP_TOKEN": "${RL_EP_TOKEN}"}`
(Harbor does not resolve `{env:…}` for custom providers; the `${…}` template keeps the value out of the yaml/config).
`@ai-sdk/openai-compatible` ships inside opencode, so it works without package access during the agent phase.
The "LiteLLM could not resolve model 'rlep/…'" warning printed by Harbor is harmless.

## Capturing raw model I/O (`--capture on`, default)

The executor starts a forwarding proxy on the host; opencode's `baseURL` becomes `http://<host-ip>:<port>/r/<rollout_id>`. The proxy

- checks a one-time per-rollout token and swaps in the real key before forwarding to `--base-url`
  (**the container never sees the real key**);
- appends one line per request to `capture.jsonl`: full request body (system, tools, messages, sampling params),
  the assistant message re-assembled from the stream (content, reasoning_content, tool_calls, finish_reason, usage)
  and the HTTP status;
- after the rollout, assembles `messages.json` from "prefix chains" (below).

With `--capture off`, opencode calls the endpoint directly (the real key enters the container environment) and
`messages.json` is reconstructed from opencode's event stream **without system prompt or tool definitions** —
fine for inspecting behaviour, not for training.

## Output

```
<out>/rollouts.jsonl                          one line per rollout
<out>/rollouts/<task_id>/<tag>__a<n>/
    harbor-job.yaml  harbor.log  capture.jsonl  messages.json
<out>/jobs/<task_id>/<tag>__a<n>/<timestamp>/<trial>/   Harbor job dir (verifier/reward.json, agent/opencode.txt, agent/trajectory.json)
<out>/mcp-websearch.json                      search MCP config pointing at the local proxy (no key; 0600)
<out>/run-<tag>-<time>.json                   parameters of this invocation
```

### rollouts.jsonl fields

| Field | Meaning |
|---|---|
| `reward` | `functional` from `verifier/reward.json` (passed checks / total checks); `null` if there is no reward.json |
| `env_error` | true when no reward.json was produced (verifier failure, executor exception, disk check) — drop from training |
| `error` | free text; `endpoint never called` means the agent never reached the model |
| `n_turns` | model calls in the main + continuation segments (capture mode, excluding title/summary/sub-agent); opencode steps otherwise |
| `n_tool_calls` / `n_search_calls` | from opencode's event stream; a search call is a tool whose name starts with `websearch_` |
| `prompt_tokens` / `completion_tokens` | sum of endpoint-reported usage in capture mode (**includes the one title-generation call**); otherwise Harbor `agent_result` |
| `duration_s` | from slot acquisition to harbor exit (cached build, opencode install, agent, verifier) |
| `messages_path` / `trajectory_path` / `job_dir` | see above |

Additional fields: `split`, `search`, `base_url`, `messages_source` (`capture` | `opencode_events`), `capture_path`,
`n_chains`, `n_segments`, `compacted` (context compaction happened), `n_builtin_web_calls` (opencode's own
`webfetch`/`websearch`; unreachable when the task's `[agent]` network is `allowlist`), `endpoint_http_errors`
(endpoint returned ≥ 400 or disconnected), `harbor_rc`, `exception` (Harbor trial `exception_info`), `queue_wait_s`, `started_at`.

### messages.json

```json
{"format": "openai-chat", "source": "capture-proxy", "reward": 1,
 "tools": [... tools of the first main-segment request, OpenAI function format ...],
 "messages": [ system, user, assistant(tool_calls, reasoning_content), tool, tool, assistant, ..., assistant(final) ],
 "main_chain_index": 1, "segments": [1], "compacted": false,
 "chains": [ {"chain_index": 0, "kind": "title", "n_requests": 1, "messages": [...]},
             {"chain_index": 1, "kind": "main", "n_requests": 25, "request_params": {...}, "tools": [...],
              "messages": [...], "turns": [{"seq":..,"usage":..,"finish_reason":..}, ...]} ],
 "usage_total": {...}}
```

- Not anonymised: system prompt, tool names and tool outputs are exactly what the endpoint received.
- **Assistant messages are the versions actually generated by the endpoint** (re-assembled from the stream,
  including `reasoning_content`; tool-call arguments as emitted). When opencode replays history it re-serialises
  (`content` `null` → `""`, arguments compacted by `JSON.stringify`), so "the prompt the model saw at turn k" differs
  at token level from "concatenate the first k messages". For exact per-turn prompts use request k in `capture.jsonl`.
- Chaining: a request whose messages extend the previous request of a chain as an exact prefix continues that chain;
  otherwise a new chain starts. Chain kinds: `title` (opencode title generation), `main` (earliest chain with tools,
  containing the task prompt — top-level `messages`/`tools` are this chain), `summary` (automatic compaction request),
  `continuation` (after compaction; first user message is "What did we do so far?" + summary), `subagent`.
  `segments` = main + continuations in time order; each is internally consistent and can be a separate training sample.
  To avoid compaction, set `--context-limit` to the endpoint's real limit or pass
  `--opencode-config-extra '{"compaction":{"auto":false}}'` (over-long requests then fail and score as no-op).
- After changing the chaining logic, rebuild offline without re-running: `python3 runner/run_rollouts.py --rebuild-messages <out>`.

## Network (important)

The capture and search proxies must listen on a host address that containers can reach and on which no other
exploitable service listens. For tasks whose `[agent]` network is `allowlist` (e.g. the SDK-upgrade tasks in this
repository), this IP is the only extra host the executor passes to Harbor via `--allow-agent-host`:

- `auto` picks the first private IPv4 on a non-docker interface (skips `lo`, `docker*`, `br-*`, `veth*`).
- **Do not use the default docker bridge address (172.17.0.1).** Allow-listing it exposes every other service bound
  to the bridge (e.g. a local HTTP/SOCKS proxy) to the agent container, which can then reach the open internet.
  The executor refuses `172.17.*` and loopback addresses.
- Harbor's `--allow-agent-host` does not accept `IP:port`; the whole IP is allowed.
- For tasks whose `[agent]` network is `public`, Harbor ignores `--allow-agent-host` (with a warning); the proxies are
  reachable anyway.

See `harness/network-isolation/` in the repository root for the allowlist mechanism and a probe task to verify it.

## Search tool surface

With either backend accepted by the historical rollout CLI (`--search-backend deepseek` or `tavily`),
`mcp_proxy.py` exposes `search` and `fetch` under the server name `websearch`,
so the model sees `websearch_search` / `websearch_fetch` — the names the tasks' search scorer
(`tests/verifier/score_search.py`) recognises. Remote MCP servers that expose more tools (e.g. map/crawl/research)
would make the RL tool surface differ from the evaluation one. The upstream key lives only in the proxy process
memory; neither `mcp-websearch.json` nor the container's `opencode.json` contains it (the container only sees
`http://<host-ip>:<port>/mcp/<one-time token>`).

The [CI search protocol](../../../docs/source-search.md) configures the proxy separately with the Ark backend and exposes only `search`. Record the backend and available tools when comparing runs.

## Known limitations

1. opencode's `run` wraps arguments containing spaces in double quotes, so the user message gets an extra `"` at both ends.
2. Every rollout installs `opencode-ai@<version>` inside the container during agent setup (needs network at setup time,
   ~1–2 min). With `prebuild_images.sh` the image build itself is a cache hit (5–25 s).
3. On endpoint failures (5xx, timeouts) the agent exits early but the verifier still runs and usually returns the
   no-op baseline; such rows have `env_error=false`. Use `endpoint_http_errors`, `exception`, `error` to filter them
   (the training loops in `train/` drop them by default).
4. The container's opencode.json contains the one-time capture-proxy token (`RL_EP_TOKEN`, not the real model key);
   the model can read it.
5. A job directory is ~2 MB per rollout; Docker images dominate disk use.
6. `prompt_tokens` sums the full context of every turn (repeated history counted again), including cache hits.
