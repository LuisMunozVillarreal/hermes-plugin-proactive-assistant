import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

CONFIG = {"research_queries": ["android workmanager retry", "sqlite database locked"]}
ROW = {"source": "chat-1", "text": "user: PRIVATE-42 SQLite database is LOCKED"}


class Targeted(unittest.TestCase):
    @patch("subprocess.run")
    def test_only_approved_problem_leaves_context(self, worker):
        import targeted

        worker.return_value.stdout = b"[]"
        for text in (
            "assistant: sqlite database locked",
            "user: SQLite database",
            "user: sqlite database unlocked",
            "sqlite database locked",
        ):
            self.assertEqual(targeted.investigate([dict(ROW, text=text)], CONFIG), [])
        for queries in (
            None,
            "sqlite database",
            ["sqlite"],
            ["sqlite database", "repo:x/y"],
        ):
            targeted.investigate([ROW], {"research_queries": queries})
        worker.assert_not_called()
        targeted.investigate([ROW], dict(CONFIG, owner="PRIVATE-77"))
        worker.assert_called_once()
        options = worker.call_args.kwargs
        self.assertEqual(json.loads(options["input"]), "sqlite database locked")
        self.assertNotIn("PRIVATE", str(worker.call_args))
        self.assertEqual(options["env"], {})
        self.assertLessEqual(options["timeout"], 10)

    @patch("http.client.HTTPSConnection")
    def test_search_returns_bounded_public_change_descriptions(self, connect):
        import targeted

        connection = connect.return_value
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 200
        url = "https://github.com/example/sample/pull/7"
        item = dict(
            title="Fix SQLite database locked", html_url=url, body="Use a\n timeout"
        )
        items = [
            dict(item, html_url="https://localhost/"),
            dict(item, body=None),
            item,
            item,
        ]
        response.read.return_value = json.dumps({"items": items}).encode()
        query = CONFIG["research_queries"][1]
        self.assertEqual(
            targeted._search(query),
            [dict(title=item["title"], url=url, summary="Use a timeout")],
        )
        self.assertEqual(connect.call_args.args, ("api.github.com",))
        self.assertLessEqual(connect.call_args.kwargs["timeout"], 5)
        path = urlsplit(connection.request.call_args.args[1])
        self.assertEqual(path.path, "/search/issues")
        self.assertEqual(
            parse_qs(path.query)["q"], [query + " in:title is:pr is:merged"]
        )
        self.assertLessEqual(response.read.call_args.args[0], 262145)
        response.status = 403
        self.assertEqual(targeted._search(query), [])
