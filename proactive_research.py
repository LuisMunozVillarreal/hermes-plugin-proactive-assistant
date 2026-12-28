"""Collect untrusted public evidence for the research slot, without a model."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import html
import http.client
from itertools import zip_longest
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode
import xml.etree.ElementTree as ET

if __name__ == "__main__":
    # Isolated Python excludes even the script directory. Load our sibling only.
    sys.path.append(str(Path(__file__).resolve().parent))

from initiative_model import _download, _host

_LIMIT = 262144
_TOPIC = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+#-]{0,79}")
_REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}")


def _matches(topic, text):
    return bool(re.search(r"(?<!\w)" + re.escape(topic) + r"(?!\w)", text, re.I))


def investigate(context, config) -> list[dict]:
    """Match locally. Only configured public terms and feed URLs reach the worker."""
    if not isinstance(config, dict) or not isinstance(context, list):
        return []
    feeds = config.get("research_feeds", [])
    topics = config.get("research_topics", [])
    if not (
        isinstance(feeds, list)
        and len(feeds) <= 3
        and all(map(_host, feeds))
        and isinstance(topics, list)
        and 1 <= len(topics) <= 12
        and all(
            isinstance(t, str) and _TOPIC.fullmatch(t) and t == t.strip()
            for t in topics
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
    scores = {t: sum(_matches(t, text) for text in excerpts) for t in topics}
    matched = [
        t for t in sorted(scores, key=scores.__getitem__, reverse=True) if scores[t]
    ][:3]
    if not matched:
        return []
    # One hard deadline covers DNS, slow reads and parsing across every source.
    try:
        worker = subprocess.run(
            [sys.executable, "-I", "-B", __file__, "--collect"],
            input=json.dumps([feeds, matched]).encode(),
            env={},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=13,
            check=True,
        )
        return json.loads(worker.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return []


def _projects(topic):
    today = datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=90)
    query = urlencode(
        {
            "q": f'"{topic}" in:name,description is:public archived:false fork:false pushed:>={cutoff}',
            "sort": "stars",
            "per_page": 15,
        }
    )
    # GitHub requires a User-Agent. No redirects, proxies or account credentials.
    connection = http.client.HTTPSConnection("api.github.com", timeout=3)
    try:
        connection.request(
            "GET",
            "/search/repositories?" + query,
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
    found = []
    for row in data["items"][:15]:
        if not isinstance(row, dict) or any(
            row.get(flag) is not False
            for flag in ("private", "archived", "disabled", "fork")
        ):
            continue
        name, description = row.get("full_name"), row.get("description")
        if not (
            isinstance(name, str)
            and _REPO.fullmatch(name)
            and name.split("/")[1] not in (".", "..")
            and row.get("html_url") == f"https://github.com/{name}"
            and isinstance(description, str)
            and description.strip()
        ):
            continue
        try:
            pushed = datetime.strptime(
                row.get("pushed_at"), "%Y-%m-%dT%H:%M:%SZ"
            ).date()
        except (TypeError, ValueError):
            continue
        summary = " ".join(description.split())[:420]
        if cutoff <= pushed <= today and _matches(topic, name + " " + summary):
            found.append(
                dict(
                    title=name,
                    url=row["html_url"],
                    summary=f"{summary} Last push: {pushed}.",
                )
            )
    return found


def _text(item, tag):
    node = item.find("{*}" + tag)
    if node is None:
        return ""
    # RSS descriptions often contain escaped HTML; Atom can also embed XHTML.
    text = re.sub(r"<[^<>]*>", " ", " ".join(node.itertext()))
    return " ".join(html.unescape(text).split())


def _articles(url, topics):
    body = _download(url)
    if not body or len(body) > _LIMIT or b"<!DOCTYPE" in body.upper() or b"\0" in body:
        return []
    root = ET.fromstring(body.decode("utf-8"))
    found = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        title = _text(item, "title")[:240]
        summary = ""
        for tag in ("encoded", "content", "summary", "description"):
            text = _text(item, tag)[:480]
            if len(text) <= len(summary) or text.casefold() == title.casefold():
                continue
            if any(_matches(t, title + " " + text) for t in topics):
                summary = text
        if not title or not summary:
            continue
        for link in item.findall("{*}link"):
            article = (link.get("href") or link.text or "").strip()
            if link.get("rel", "alternate") == "alternate" and _host(article) == _host(
                url
            ):
                found.append(dict(title=title, url=article, summary=summary))
                break
    return found


def _mix(groups):
    """Round-robin the groups, backfilling from available sources."""
    found = {}
    for batch in zip_longest(*groups):
        for row in batch:
            if row:
                found.setdefault(row["url"], row)
                if len(found) == 6:
                    return list(found.values())
    return list(found.values())


def _results(tasks):
    for task in tasks:
        try:
            yield task.result()
        except (
            OSError,
            ValueError,
            ET.ParseError,
            http.client.HTTPException,
            RecursionError,
        ):
            continue


def _collect(feeds, topics):
    # Overlap the bounded requests; keep selection independent of response order.
    with ThreadPoolExecutor(max_workers=6) as pool:
        projects = [pool.submit(_projects, t) for t in topics]
        articles = [pool.submit(_articles, url, topics) for url in feeds]
        return _mix([_mix(_results(projects)), _mix(_results(articles))])


if __name__ == "__main__" and sys.argv[1:] == ["--collect"]:
    print(json.dumps(_collect(*json.load(sys.stdin))))
