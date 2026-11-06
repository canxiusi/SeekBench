"""Volcengine Responses search adapter. Never requests a cited website."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit

ENDPOINT = "https://ark.cn-beijing.volces.com/api/v3/responses"
PROTOCOL = "ark-search-only-v1"
VERBATIM = (
    "You are a search proxy. Call web_search exactly once with the user query verbatim. "
    "Then output every search result as one line: N. title — url. Do not answer or summarize."
)
REWRITE = (
    "You are a search proxy, not an assistant. First rewrite the user query into ONE different keyword phrase that a web search engine "
    "will match better: remove quotes and operators (site:, OR, -), keep the distinctive names, titles, identifiers and version numbers, "
    "drop filler words. Call web_search exactly once with that rewritten keyword. Then output every search result as one line: "
    "N. title — url. Do not answer or summarize."
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(key: str, model: str, prompt: str, query: str) -> tuple[int, dict]:
    payload = {"model": model, "instructions": prompt, "input": query,
               "tools": [{"type": "web_search", "max_keyword": 1, "limit": 10}],
               "thinking": {"type": "disabled"}}
    request = urllib.request.Request(
        ENDPOINT, data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(
        _NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    try:
        with opener.open(request, timeout=120) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                return 502, {}
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("error") or data.get("status") != "completed":
                return 502, {}
            return response.status, data
    except urllib.error.HTTPError as exc:
        # Do not forward provider error bodies, credentials or request headers.
        status = exc.code
        exc.close()
        return status, {}
    except (OSError, ValueError):
        return 502, {}


def citations(data: dict) -> list[dict]:
    results = []
    output = data.get("output")
    for message in output if isinstance(output, list) else []:
        if not isinstance(message, dict) or message.get("type") != "message":
            continue
        content = message.get("content")
        for part in content if isinstance(content, list) else []:
            annotations = part.get("annotations") if isinstance(part, dict) else None
            for annotation in annotations if isinstance(annotations, list) else []:
                if not isinstance(annotation, dict) or annotation.get("type") != "url_citation":
                    continue
                url = annotation.get("url")
                if not isinstance(url, str):
                    continue
                try:
                    parsed = urlsplit(url)
                    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
                        continue
                except ValueError:
                    continue
                results.append({"url": url, "title": str(annotation.get("title") or ""),
                                "date": annotation.get("publish_time"),
                                "content": str(annotation.get("summary") or "").strip()})
    return results


def search(key: str, model: str, arguments: dict) -> tuple[int, dict]:
    if not isinstance(arguments, dict) or set(arguments) - {"query", "count"}:
        return 400, {"error": "only query and count are supported"}
    query, count = arguments.get("query"), arguments.get("count", 8)
    if not isinstance(query, str) or not query.strip() or len(query) > 4096:
        return 400, {"error": "query must contain 1..4096 characters"}
    if type(count) is not int or not 1 <= count <= 50:
        return 400, {"error": "count must be an integer in 1..50"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_request, key, model, prompt, query) for prompt in (VERBATIM, REWRITE)]
        legs = [future.result() for future in futures]
    seen, results = set(), []
    for status, data in legs:
        if status == 200:
            for row in citations(data):
                if row["url"] not in seen:
                    seen.add(row["url"])
                    results.append(row)
    statuses = [status for status, _ in legs]
    if 200 not in statuses:
        return 502, {"error": "Search failed", "leg_statuses": statuses}
    return 200, {"query": query, "results": results[:count], "protocol": PROTOCOL,
                 "partial": any(status != 200 for status in statuses), "leg_statuses": statuses}
