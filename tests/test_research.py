from datetime import datetime, timezone
import http.client
import json
from urllib.parse import parse_qs, urlsplit
import subprocess
import unittest
from unittest.mock import patch

import proactive_research as research

CONTEXT = [{"id": "a", "source": "chat-1", "text": "user: Try DJANGO for sample-42"}]
FEED = "https://news.example/rss"
CONFIG = {"research_topics": ["Django", "Go", "Rust"], "research_feeds": [FEED]}


class Investigation(unittest.TestCase):
    def setUp(self):
        self.worker = self.enterContext(patch.object(subprocess, "run"))
        self.worker.return_value.stdout = b"[]"

    def test_only_matched_public_terms_cross_the_process_boundary(self):
        assistant = dict(CONTEXT[0], text="assistant: Rust can help.")
        research.investigate([assistant], CONFIG)
        self.worker.assert_not_called()
        research.investigate(CONTEXT + [assistant], dict(CONFIG, owner_id="not-public"))
        self.worker.assert_called_once()
        args, options = self.worker.call_args
        self.assertIn("-I", args[0])
        self.assertEqual(options["env"], {})
        self.assertEqual(json.loads(options["input"]), [[FEED], ["Django"]])
        self.assertNotIn("sample-42", str(args))
        self.assertNotIn("not-public", str(args))
        self.assertLessEqual(options["timeout"], 15)

    def test_invalid_settings_and_unmatched_topics_make_no_requests(self):
        for config in (
            {},
            {"research_topics": "Django"},
            {"research_topics": ["Django"] * 13},
            {"research_topics": ["Django", "repo:foo/bar"]},
            {"research_topics": ["Go"]},
            {"research_topics": ["user"]},
            dict(CONFIG, research_feeds=[FEED] * 4),
            dict(CONFIG, research_feeds=["https://user@host.example/feed"]),
            dict(CONFIG, research_feeds=["https://127.0.0.1/"]),
        ):
            with self.subTest(config=config):
                self.assertEqual(research.investigate(CONTEXT, config), [])
                self.worker.assert_not_called()

    def test_most_supported_terms_first_including_non_chat_context(self):
        rows = CONTEXT + [
            dict(id="b", source="memory", text="Go, Rust, Django and C++"),
            dict(id="c", source="dashboard", text="Rust"),
        ]
        research.investigate(rows, {"research_topics": ["Go", "C++", "Django", "Rust"]})
        public = json.loads(self.worker.call_args.kwargs["input"])
        self.assertEqual(public, [[], ["Django", "Rust", "Go"]])

    def test_total_deadline_abstains(self):
        self.worker.side_effect = subprocess.TimeoutExpired([], 13)
        self.assertEqual(research.investigate(CONTEXT, CONFIG), [])


def repository(name="demo", **kwargs):
    return dict(
        {
            "full_name": "tools/" + name,
            "html_url": "https://github.com/tools/" + name,
            "description": "Django test fixtures for stock imports.",
            "private": False,
            "archived": False,
            "disabled": False,
            "fork": False,
            "pushed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        **kwargs,
    )


class Collection(unittest.TestCase):
    def setUp(self):
        self.https = self.enterContext(patch.object(http.client, "HTTPSConnection"))
        self.connection = self.https.return_value
        self.response = self.connection.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = b'{"items":[]}'
        self.download = self.enterContext(
            patch.object(research, "_download", return_value=b"")
        )

    def test_search_only_returns_active_relevant_public_projects(self):
        valid = repository()
        items = [
            None,
            repository("old", pushed_at="2001-01-01T00:00:00Z"),
            repository("archive", archived=True),
            repository("fork", fork=True),
            repository("disabled", disabled=True),
            repository("secret", private=True),
            repository("wrong", description="Chess engine"),
            repository(".."),
            repository("bad", html_url="https://github.com.example/tools/bad"),
            repository("redirect", html_url="https://github.com/other/project"),
            repository("invalid", pushed_at="never"),
            valid,
        ]
        self.response.read.return_value = json.dumps({"items": items}).encode()
        rows = research._collect([], ["Django"])
        self.assertEqual([r["url"] for r in rows], [valid["html_url"]])
        self.assertEqual(rows[0]["title"], "tools/demo")
        self.assertIn(valid["description"], rows[0]["summary"])
        self.assertIn(valid["pushed_at"][:10], rows[0]["summary"])
        self.https.assert_called_once_with("api.github.com", timeout=3)
        args, options = self.connection.request.call_args
        self.assertEqual(args[0], "GET")
        path = urlsplit(args[1])
        self.assertEqual(path.path, "/search/repositories")
        query = parse_qs(path.query)["q"][0]
        self.assertIn('"Django"', query)
        self.assertIn("archived:false", query)
        self.assertIn("pushed:>=", query)
        self.assertTrue(options["headers"]["User-Agent"])
        self.assertNotIn("Authorization", options["headers"])
        self.response.read.assert_called_once_with(262145)
        self.connection.close.assert_called_once()

    def test_description_can_match_without_a_headline_match(self):
        documents = {
            FEED: b"""<rss xmlns:content="urn:example"><channel>
            <item><title>Stock imports</title><link>https://news.example/stock</link>
            <description>Short teaser</description>
            <content:encoded><![CDATA[<p>Read <b>Django</b> data &amp; export CSV.</p>]]></content:encoded>
            </item></channel></rss>""",
            FEED + "2": b"""<feed xmlns="http://www.w3.org/2005/Atom">
            <entry><title>Release</title><link rel="self" href="https://news.example/feed"/>
            <link href="https://news.example/new"/>
            <summary>Django now supports a second backend.</summary></entry></feed>""",
        }
        self.download.side_effect = documents.__getitem__
        rows = research._collect([FEED, FEED + "2"], ["Django"])
        self.assertEqual(
            rows,
            [
                dict(
                    title="Stock imports",
                    url="https://news.example/stock",
                    summary="Read Django data & export CSV.",
                ),
                dict(
                    title="Release",
                    url="https://news.example/new",
                    summary="Django now supports a second backend.",
                ),
            ],
        )
        self.assertEqual(self.download.call_count, 2)

    def test_only_substantive_same_host_feed_results(self):
        entries = [
            ("Django", "", "https://news.example/empty"),
            ("Django", "Django", "https://news.example/repeat"),
            ("News", "Unrelated item", "https://news.example/mismatch"),
            ("Django", "Details", "https://news.example.bad/link"),
            ("Django", "Details", "http://news.example/insecure"),
            ("Django", "Details", "https://bad@news.example/auth"),
            ("Django", "Details", "https://news.example:3000/port"),
            ("Django", "Details" * 200, "https://news.example/good"),
        ]
        xml = "".join(
            f"<item><title>{t}</title><link>{u}</link>"
            f"<description>{s}</description></item>"
            for t, s, u in entries
        )
        self.download.return_value = f"<rss>{xml}</rss>".encode()
        rows = research._collect([FEED], ["Django"])
        self.assertEqual([r["url"] for r in rows], [entries[-1][2]])
        self.assertLessEqual(len(rows[0]["summary"]), 500)

    def test_balance_topics_feeds_and_projects_with_unique_links(self):
        items = [repository(str(i)) for i in range(8)] + [
            repository("rust", description="Rust toolbox")
        ]
        self.response.read.return_value = json.dumps({"items": items}).encode()
        article = "<item><title>Django</title><description>CSV imports.</description><link>{}</link></item>"
        primary = [f"https://news.example/{i}" for i in range(6)]
        feeds = {
            FEED: primary[:1] + primary,
            FEED + "2": ["https://news.example/second"],
        }
        self.download.side_effect = lambda url: (
            "<rss>" + "".join(article.format(u) for u in feeds[url]) + "</rss>"
        ).encode()
        rows = research._collect(list(feeds), ["Django", "Rust"])
        links = {r["url"] for r in rows}
        self.assertEqual(len(rows), 6)
        self.assertEqual(len(links), 6)
        self.assertEqual(sum(u.startswith("https://github.com/") for u in links), 3)
        self.assertIn("https://github.com/tools/rust", links)
        self.assertIn("https://news.example/second", links)

    def test_malformed_or_failed_sources_do_not_discard_other_results(self):
        self.response.read.return_value = json.dumps({"items": [repository()]}).encode()
        self.download.side_effect = [OSError(), b"<bad>"]
        rows = research._collect([FEED, FEED + "2"], ["Django"])
        self.assertEqual([r["title"] for r in rows], ["tools/demo"])
        self.response.read.return_value = b"["
        self.download.side_effect = None
        self.download.return_value = b"""<rss><item><title>Django</title>
            <link>https://news.example/new</link><description>Stock imports</description></item></rss>"""
        rows = research._collect([FEED], ["Django"])
        self.assertEqual([r["title"] for r in rows], ["Django"])

    def test_oversize_xml_entities_and_redirect_responses_are_dropped(self):
        data = json.dumps({"items": [repository()]}).encode()
        xml = b"""<rss><item><title>Django</title><link>https://news.example/article</link>
            <description>Export CSV</description></item></rss>"""
        self.download.side_effect = [xml + b" " * 262144, b"<!DOCTYPE rss>" + xml]
        self.response.read.return_value = data + b" " * 262144
        self.assertEqual(research._collect([FEED, FEED + "2"], ["Django"]), [])
        self.response.read.return_value = data
        self.response.status = 302
        self.assertEqual(research._collect([], ["Django"]), [])
