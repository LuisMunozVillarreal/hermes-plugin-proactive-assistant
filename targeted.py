"""Find merged fixes. Only static research_queries strings may leave the host."""

import http.client
import json
import re
import subprocess
import sys
from urllib.parse import urlencode

_QUERY = re.compile(
    r"[a-zA-Z0-9][a-zA-Z0-9.+#_-]*(?: [a-zA-Z0-9][a-zA-Z0-9.+#_-]*){1,9}"
)


def investigate(context: list, config: dict) -> list[dict]:
    """Choose the first approved query whose words occur in one excerpt."""
    if not isinstance(context, list) or not isinstance(config, dict):
        return []
    queries = config.get("research_queries")
    if (
        not isinstance(queries, list)
        or not 1 <= len(queries) <= 24
        or not all(
            isinstance(q, str) and len(q) <= 120 and _QUERY.fullmatch(q)
            for q in queries
        )
    ):
        return []
    excerpts = [
        row["text"][:1200].removeprefix("user: ")
        for row in context[:24]
        if isinstance(row, dict)
        and isinstance(row.get("text"), str)
        and isinstance(row.get("source"), str)
        and not row["text"].startswith("assistant:")
        and (not row["source"].startswith("chat-") or row["text"].startswith("user: "))
    ]
    for query in queries:
        terms = [
            re.compile(r"(?<!\w)" + re.escape(t) + r"(?!\w)", re.I)
            for t in query.split()
        ]
        if not any(all(term.search(text) for term in terms) for text in excerpts):
            continue
        try:
            worker = subprocess.run(
                [sys.executable, "-I", "-B", __file__, "--search"],
                input=json.dumps(query).encode(),
                env={},
                timeout=9,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            return json.loads(worker.stdout)
        except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
            return []
    return []


_PULL = re.compile(
    r"https://github[.]com/[a-zA-Z0-9-]+/(?![.]{1,2}/)[a-zA-Z0-9_.-]+/pull/[1-9][0-9]*"
)
_LIMIT = 262144


def _search(query):
    params = urlencode({"q": query + " in:title is:pr is:merged", "per_page": 5})
    connection = http.client.HTTPSConnection("api.github.com", timeout=5)
    try:
        connection.request(
            "GET",
            "/search/issues?" + params,
            headers={"User-Agent": "hermes-proactive-assistant"},
        )
        with connection.getresponse() as response:
            if response.status != 200:
                return []
            body = response.read(_LIMIT + 1)
    finally:
        connection.close()
    if len(body) > _LIMIT:
        return []
    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return []
    found = {}
    for item in data["items"][:5]:
        if not isinstance(item, dict):
            continue
        url = item.get("html_url")
        if not isinstance(url, str) or len(url) > 240 or not _PULL.fullmatch(url):
            continue
        title, description = item.get("title"), item.get("body")
        if not isinstance(title, str) or not isinstance(description, str):
            continue
        title = " ".join(title.split())[:240]
        summary = " ".join(description.split())[:480]
        if title and summary:
            found[url] = dict(title=title, url=url, summary=summary)
    return list(found.values())


if __name__ == "__main__" and sys.argv[1:] == ["--search"]:
    print(json.dumps(_search(json.load(sys.stdin))))
