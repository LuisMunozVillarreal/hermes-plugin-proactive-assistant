import base64
from datetime import datetime, timezone
import io
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
import zipfile

import commitment_mail as mail


def stamp(day):
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()


NOW = stamp("2030-12-28")


class Mail(unittest.TestCase):
    def test_redaction_preserves_calendar_time_but_not_ids(self):
        text = mail._item(
            "calendar",
            "a",
            "2031-01-06T13:00:00+00:00 Meeting BBF231Z "
            "tracking: G12AB3Z number +44 1234 123456 AB1 2CD",
            NOW,
        )["text"]
        self.assertIn("2031-01-06T13:00", text)
        self.assertNotRegex(text, "BBF231Z|G12AB3Z|123456|AB1 2CD")

    def test_recruiter_and_calendar_attachment(self):
        def get(url, **params):
            if url == mail.MESSAGES:
                return {"messages": [{"id": "a"}]} if "interview" in params["q"] else {}
            schedule = b"DTSTART:20310204T120000Z\nSUMMARY:Interview"
            return dict(
                internalDate=str(int((NOW - 8 * 86400) * 1000)),
                payload=dict(
                    mimeType="text/calendar",
                    body={"data": base64.urlsafe_b64encode(schedule).decode()},
                ),
            )

        (row,) = mail._gmail(get, NOW)
        self.assertIn("2031-02-04 12:00", row["text"])
        self.assertIn("Interview", row["text"])

    def test_match_cancellation_without_leaking_codes_or_suppressing_replacement(self):
        messages = [
            "Booking cancelled Confirmation number: 1122334455 PIN code: 4321",
            "Booking confirmed 1122334455 old",
            "Booking confirmed 9988776655 replacement",
            "Order dispatched yesterday",
            "Delivered: order 123456789",
        ]

        def get(url, **params):
            if url == mail.MESSAGES:
                return {"messages": [{"id": str(i)} for i in range(len(messages))]}
            i = int(url.split("/")[-1])
            return dict(
                threadId=str(i),
                internalDate=str(int((NOW - 3 * 86400) * 1000)),
                payload=dict(headers=[dict(name="Subject", value=messages[i])]),
                snippet="12 January 2031" if i < 3 else "arriving tomorrow",
            )

        rows = list(mail._gmail(get, NOW))
        self.assertEqual(len(rows), 2)
        self.assertIn("replacement", str(rows))
        self.assertNotRegex(str(rows), "old|4321|1122334455|9988776655")

    def test_redact(self):
        text = mail._item(
            "gmail",
            "id",
            "PIN code: 4321 booking reference ABCD12Z order #445-2234567-1234567 "
            "token=secretvalue ref: ZZ1234X 12 January 2031 18:00",
            NOW,
        )["text"]
        self.assertIn("12 January 2031 18:00", text)
        self.assertNotRegex(text, "4321|ABCD12Z|445|secretvalue|ZZ1234X")

    def test_seasonal_query_and_cutoff(self):
        queries = [q for q, _ in mail._queries(NOW)]
        self.assertTrue(
            any(
                "January" in q and "December" not in q and "subject:booking" in q
                for q in queries
            )
        )
        body = (
            "6 January 2031 delivery "
            + ("x " * 220 + "6 January 2031 ") * 8
            + "Cut-off 22:00. 20 martinis"
        )

        def get(url, **params):
            if url == mail.MESSAGES:
                return {"messages": [{"id": "message"}]}
            return dict(internalDate=str(int(NOW * 1000)), snippet=body)

        (row,) = mail._gmail(get, NOW)
        self.assertEqual(row["expires"], stamp("2031-01-07"))
        self.assertIn("Cut-off 22:00", row["text"])

    def test_read_budget(self):
        from unittest.mock import MagicMock

        session = MagicMock()
        response = session.get.return_value.__enter__.return_value
        response.iter_content.return_value = [b'{"items":', b"[]}"]
        get = mail._reader(session, budget=15)
        self.assertEqual(get(mail.MESSAGES, q="booking"), {"items": []})
        self.assertEqual(get(mail.MESSAGES), {})
        self.assertEqual(get(mail.MESSAGES), {})
        self.assertEqual(session.get.call_count, 2)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

    def test_old_return_and_cancellation(self):
        sent = stamp("2030-09-03")

        def msg(subject, body, thread):
            return dict(
                threadId=thread,
                internalDate=str(int(sent * 1000)),
                payload=dict(
                    headers=[dict(name="Subject", value=subject)],
                    mimeType="text/plain",
                    body=dict(data=base64.urlsafe_b64encode(body.encode()).decode()),
                ),
            )

        messages = {
            "one": msg(
                "Flight booking reference: XQ42ZZ",
                "18 Dec 2030 " + "x " * 1500 + " Return 10 Jan 2031 16:55",
                "a",
            ),
            "two": msg("Booking confirmation", "Stay 2 February 2031", "b"),
            "three": msg("Booking cancelled", "Stay 2 February 2031", "b"),
            "four": msg("Flight booking", "18 Dec 2030", "c"),
            "five": msg(
                "Delivery on 31 December", "Cut-off 30 December 2030, PIN: 1357", "d"
            ),
        }

        def get(url, **params):
            if url == mail.MESSAGES:
                return {"messages": [{"id": key} for key in messages]}
            return messages[url.split("/")[-1]]

        rows = list(mail._gmail(get, NOW))
        self.assertEqual(len(rows), 3)
        self.assertNotRegex(str(rows), "1357|XQ42ZZ|Booking confirmation")
        self.assertIn("Cut-off 30 December", str(rows))
        self.assertIn("cancelled", str(rows))
        (flight,) = [r for r in rows if "Return" in r["text"]]
        self.assertIn("10 Jan 2031 16:55", flight["text"])
        self.assertEqual(flight["expires"], stamp("2031-01-11"))

    def test_nested_attachments(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as doc:
            doc.writestr("word/document.xml", "<doc><p><t>assessment</t></p></doc>")

        def get(url, **params):
            self.assertTrue(url.endswith("/attachments/doc"))
            return {"data": base64.urlsafe_b64encode(buf.getvalue()).decode()}

        def part(kind, text):
            return dict(
                mimeType=kind, body=dict(data=base64.urlsafe_b64encode(text).decode())
            )

        payload = dict(
            parts=[
                dict(
                    parts=[
                        part("text/plain", b"details"),
                        part("text/html", b"<style>hide</style><p>arriving</p>"),
                    ]
                ),
                dict(
                    filename="a.docx",
                    body=dict(attachmentId="doc", size=len(buf.getvalue())),
                ),
                part(
                    "text/calendar",
                    b"UID:private\nDTSTART:20310102T140000Z\nSUMMARY:call",
                ),
                part("application/pdf", b"fake"),
                dict(filename="huge.txt", body=dict(attachmentId="big", size=10000000)),
            ]
        )
        with patch(
            "commitment_mail.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, b"ticket"),
        ):
            text = " ".join(mail._parts(get, "m", payload))
        for token in (
            "assessment",
            "details",
            "arriving",
            "2031-01-02",
            "call",
            "ticket",
        ):
            self.assertIn(token, text)
        self.assertNotRegex(text, "private|hide")

    def test_calendar(self):
        def get(url, **params):
            self.assertEqual(
                params["calendarId"] if "calendarId" in params else url.split("/")[-2],
                "primary",
            )
            self.assertGreater(
                datetime.fromisoformat(params["timeMax"]).timestamp(), NOW + 60 * 86400
            )
            event = dict(
                id="sensitive",
                summary="Interview me@example.test https://example.test/token",
                start={"date": "2031-07-01"},
                end={"date": "2031-07-02"},
            )
            return dict(
                timeZone="Europe/London",
                items=[event, dict(event, status="cancelled", id="c")],
            )

        rows = list(mail._calendar(get, NOW))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["expires"], stamp("2031-07-02") - 3600)
        self.assertIn("Interview", rows[0]["text"])
        self.assertNotRegex(str(rows), "sensitive|example|token")

    @patch("commitment_mail.subprocess.run")
    def test_opt_in_and_timeout(self, run):
        home = Path("/synthetic")
        for cfg in ({}, {"gmail": True}, {"google_workspace": True, "gmail": 1}):
            self.assertEqual(mail.collect_mail(home, cfg, NOW), [])
        run.assert_not_called()
        run.side_effect = subprocess.TimeoutExpired("synthetic", 1)
        self.assertEqual(
            mail.collect_mail(home, dict(google_workspace=True, gmail=True), NOW), []
        )
        self.assertLessEqual(run.call_args.kwargs["timeout"], 60)
