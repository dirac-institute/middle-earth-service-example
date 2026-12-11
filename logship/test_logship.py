"""Tests for logship.py. Standard library only:

    python3 -m unittest discover logship -v
"""

import base64
import gzip
import json
import tempfile
import threading
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import logship

ACCESS = ('203.0.113.7 - - [10/Dec/2026:12:00:00 +0000] "GET /api/hello?x=1 HTTP/1.1" '
          '200 512 "https://example.org/" "curl/8.5"')
ERROR = "[Thu Dec 10 12:00:00.123456 2026] [core:error] [pid 12:tid 34] AH00037: Symbolic link not allowed"


class Parsing(unittest.TestCase):
    def test_access_line(self):
        self.assertEqual(logship.parse_access(ACCESS), {
            "timestamp": "2026-12-10T12:00:00+00:00", "client_ip": "203.0.113.7",
            "method": "GET", "path": "/api/hello?x=1", "protocol": "HTTP/1.1",
            "status": 200, "bytes": 512,
            "referrer": "https://example.org/", "user_agent": "curl/8.5"})

    def test_dash_means_no_value(self):
        line = '203.0.113.7 - alice [10/Dec/2026:12:00:00 +0000] "HEAD / HTTP/1.1" 304 - "-" "-"'
        fields = logship.parse_access(line)
        self.assertEqual(fields["user"], "alice")
        for absent in ("bytes", "referrer", "user_agent"):
            self.assertNotIn(absent, fields)

    def test_escaped_quote_in_user_agent(self):
        line = ACCESS.replace("curl/8.5", r"Mozilla \"quoted\" agent")
        self.assertEqual(logship.parse_access(line)["user_agent"], r"Mozilla \"quoted\" agent")

    def test_request_that_sent_nothing(self):
        line = '203.0.113.7 - - [10/Dec/2026:12:00:00 +0000] "-" 408 - "-" "-"'
        fields = logship.parse_access(line)
        self.assertEqual(fields["status"], 408)
        self.assertNotIn("method", fields)

    def test_error_line(self):
        self.assertEqual(logship.parse_error(ERROR), {
            "timestamp": "2026-12-10T12:00:00.123456+00:00", "module": "core", "level": "error"})

    def test_error_line_without_module(self):
        fields = logship.parse_error("[Thu Dec 10 12:00:00.000001 2026] [:notice] [pid 1:tid 2] hi")
        self.assertEqual(fields["level"], "notice")
        self.assertNotIn("module", fields)

    def test_record_has_the_contract_fields(self):
        with mock.patch.multiple(logship, SERVICE="example", VM="example.test"):
            record = logship.make_record(ACCESS, "access", "access.2026-12-10.log")
        self.assertEqual(record["message"], ACCESS)
        self.assertEqual({k: record[k] for k in ("service", "vm", "logtype", "source", "log_file")}, {
            "service": "example", "vm": "example.test", "logtype": "access",
            "source": "live", "log_file": "access.2026-12-10.log"})

    def test_unparsable_line_is_still_a_record(self):
        record = logship.make_record("not a log line", "access", "access.2026-12-10.log")
        self.assertEqual(record["message"], "not a log line")
        self.assertEqual(record["parse_error"], "not combined format")
        self.assertIn("timestamp", record)
        self.assertNotIn("status", record)


class Shipping(unittest.TestCase):
    """ship() against a real directory, with a stand-in for the gadget."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.access = self.dir / "access.2026-12-10.log"
        self.received = []  # every record the stand-in gadget accepted

    def send(self, records):
        self.received += records

    def messages(self):
        return [r["message"] for r in self.received]

    def test_sends_only_what_is_new(self):
        self.access.write_text("one\ntwo\n")
        offsets = {}
        logship.ship(self.dir, offsets, self.send)
        with self.access.open("a") as f:
            f.write("three\n")
        logship.ship(self.dir, offsets, self.send)
        logship.ship(self.dir, offsets, self.send)  # nothing new: sends nothing
        self.assertEqual(self.messages(), ["one", "two", "three"])

    def test_unfinished_line_waits(self):
        self.access.write_text("one\ntw")
        offsets = {}
        logship.ship(self.dir, offsets, self.send)
        self.assertEqual(self.messages(), ["one"])
        with self.access.open("a") as f:
            f.write("o\n")
        logship.ship(self.dir, offsets, self.send)
        self.assertEqual(self.messages(), ["one", "two"])

    def test_failed_send_is_retried_without_loss_or_repeats(self):
        self.access.write_text("one\ntwo\n")
        offsets = {}

        def gadget_down(records):
            raise OSError("connection refused")

        with self.assertRaises(OSError):
            logship.ship(self.dir, offsets, gadget_down)
        self.assertEqual(offsets, {})
        logship.ship(self.dir, offsets, self.send)
        self.assertEqual(self.messages(), ["one", "two"])

    def test_restart_carries_on_from_the_saved_offsets(self):
        self.access.write_text("one\n")
        logship.ship(self.dir, {}, self.send)
        with self.access.open("a") as f:
            f.write("two\n")
        # A new process knows only what was saved to disk.
        logship.ship(self.dir, logship.load_offsets(self.dir), self.send)
        self.assertEqual(self.messages(), ["one", "two"])

    def test_access_and_error_files_of_several_days(self):
        self.access.write_text(ACCESS + "\n")
        (self.dir / "error.2026-12-10.log").write_text(ERROR + "\n")
        (self.dir / "access.2026-12-11.log").write_text(ACCESS + "\n")
        (self.dir / "notes.txt").write_text("not a log\n")
        logship.ship(self.dir, {}, self.send)
        self.assertEqual(sorted((r["logtype"], r["log_file"]) for r in self.received), [
            ("access", "access.2026-12-10.log"), ("access", "access.2026-12-11.log"),
            ("error", "error.2026-12-10.log")])

    def test_backlog_goes_out_in_batches(self):
        self.access.write_text("".join(f"line {i}\n" for i in range(12)))
        offsets = {}
        with mock.patch.object(logship, "MAX_BATCH_LINES", 5):
            self.assertTrue(logship.ship(self.dir, offsets, self.send))   # 5, more waiting
            self.assertTrue(logship.ship(self.dir, offsets, self.send))   # 5, more waiting
            self.assertFalse(logship.ship(self.dir, offsets, self.send))  # 2, caught up
        self.assertEqual(self.messages(), [f"line {i}" for i in range(12)])

    def test_line_over_16_kib_is_dropped(self):
        self.access.write_text("short\n" + "x" * 20000 + "\nalso short\n")
        logship.ship(self.dir, {}, self.send)
        self.assertEqual(self.messages(), ["short", "also short"])

    def test_prune_deletes_old_days_and_forgets_them(self):
        old = self.dir / "access.2026-11-01.log"
        old.write_text("old\n")
        self.access.write_text("new\n")
        offsets = {old.name: 4, self.access.name: 4}
        logship.prune(self.dir, offsets, today=date(2026, 12, 10))
        self.assertFalse(old.exists())
        self.assertTrue(self.access.exists())
        self.assertEqual(offsets, {self.access.name: 4})


class Posting(unittest.TestCase):
    """post() against a local web server standing in for the gadget's front door."""

    def setUp(self):
        test = self
        test.requests = []
        test.answer = 200

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                test.requests.append((dict(self.headers), body))
                self.send_response(test.answer)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.password_file = Path(tmp.name) / "password"
        self.password_file.write_text("s3cret\n")
        patch = mock.patch.multiple(
            logship, URL=f"http://127.0.0.1:{server.server_port}/insert/jsonline",
            SERVICE="example", VM="example.test", PASSWORD_FILE=self.password_file,
            password=None)
        patch.start()
        self.addCleanup(patch.stop)

    def test_request_is_what_the_contract_asks_for(self):
        records = [logship.make_record(ACCESS, "access", "a.log"),
                   logship.make_record(ERROR, "error", "e.log")]
        logship.post(records)
        headers, body = self.requests[0]
        self.assertEqual(headers["Authorization"],
                         "Basic " + base64.b64encode(b"example:s3cret").decode())
        self.assertEqual(headers["Content-Type"], "application/x-ndjson")
        self.assertEqual(headers["Content-Encoding"], "gzip")
        lines = gzip.decompress(body).decode().splitlines()
        self.assertEqual([json.loads(line) for line in lines], records)

    def test_refusal_is_an_error(self):
        self.answer = 401
        with self.assertRaises(OSError):
            logship.post([logship.make_record(ACCESS, "access", "a.log")])

    def sent_login(self):
        """The user:password of the last request."""
        return base64.b64decode(self.requests[-1][0]["Authorization"].split()[1]).decode()

    def test_password_file_is_not_needed_after_the_first_send(self):
        record = logship.make_record(ACCESS, "access", "a.log")
        logship.post([record])
        self.password_file.unlink()  # shire went away
        logship.post([record])
        self.assertEqual(self.sent_login(), "example:s3cret")

    def test_replaced_password_is_picked_up_after_a_401(self):
        record = logship.make_record(ACCESS, "access", "a.log")
        logship.post([record])
        self.password_file.write_text("new\n")
        self.answer = 401  # the gadget no longer takes the old one
        with self.assertRaises(OSError):
            logship.post([record])
        self.answer = 200
        logship.post([record])
        self.assertEqual(self.sent_login(), "example:new")


if __name__ == "__main__":
    unittest.main()
