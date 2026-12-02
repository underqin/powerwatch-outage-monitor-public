"""Pagination and retry behavior of the disposable polling example."""
import contextlib
import io
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts.poll_customer_alerts import ReadError, fetch_alerts, run


def page(items=(), cursor="next", more=False):
    return {"items": list(items), "next_cursor": cursor, "has_more": more}


class FakeClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return result


class CustomerApiPollingTests(unittest.TestCase):
    def quiet(self):
        stack = contextlib.ExitStack()
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(patch("scripts.poll_customer_alerts.time.sleep"))
        return stack

    def cursor(self, path):
        return parse_qs(urlsplit(path).query).get("cursor", [None])[0]

    def test_empty_hidden_page_still_fetches_next_page(self):
        client = FakeClient([page(cursor="hidden", more=True), page([{"id": "a"}], cursor="end")])
        self.assertEqual(fetch_alerts(client), ([{"id": "a"}], "end"))
        self.assertEqual([self.cursor(path) for path in client.paths], [None, "hidden"])

    def test_invalid_page_or_nonadvancing_cursor_is_an_error(self):
        for response in ({}, page(cursor=""), page(cursor="begin", more=True),
                         {**page(), "has_more": "false"}, {**page(), "items": ["invalid"]}):
            with self.subTest(response=response), self.assertRaises(ReadError):
                fetch_alerts(FakeClient([response]), "begin")

    def test_history_restarts_from_beginning_each_round(self):
        client = FakeClient([page(cursor="one"), page(cursor="two")])
        with self.quiet():
            self.assertEqual(run(client, mode="history", cycles=2), 0)
        self.assertEqual([self.cursor(path) for path in client.paths], [None, None])

    def test_incremental_starts_with_history_then_uses_saved_cursor(self):
        client = FakeClient([page(cursor="one"), page(cursor="two")])
        with self.quiet():
            self.assertEqual(run(client, mode="incremental", cycles=2), 0)
        self.assertEqual([self.cursor(path) for path in client.paths], [None, "one"])

    def test_page_failure_preserves_last_completed_round_cursor(self):
        client = FakeClient([page(cursor="one"), page(cursor="partial", more=True),
                             ReadError(503), page(cursor="three")])
        with self.quiet():
            self.assertEqual(run(client, mode="incremental", cycles=3), 0)
        self.assertEqual([self.cursor(path) for path in client.paths], [None, "one", "partial", "one"])

    def test_auth_or_cursor_error_stops_without_resetting_subscription(self):
        for status in (401, 403, 409):
            client = FakeClient([page(cursor="one"), ReadError(status)])
            with self.subTest(status=status), self.quiet():
                self.assertEqual(run(client, mode="incremental", cycles=3), 1)
            self.assertEqual([self.cursor(path) for path in client.paths], [None, "one"])

    def test_finite_test_failure_does_not_return_success_exit_code(self):
        for responses in ([ReadError(503), ReadError()], [page(cursor="one"), ReadError(503)]):
            client = FakeClient(responses)
            with self.subTest(responses=responses), self.quiet():
                self.assertEqual(run(client, mode="incremental", cycles=2), 1)

    def test_queries_are_five_seconds_apart_when_requests_are_fast(self):
        client = FakeClient([page(), page()])
        with contextlib.redirect_stdout(io.StringIO()), \
             patch("scripts.poll_customer_alerts.time.monotonic", side_effect=[100, 100.2, 105]), \
             patch("scripts.poll_customer_alerts.time.sleep") as sleep:
            self.assertEqual(run(client, cycles=2), 0)
        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 4.8)


if __name__ == "__main__":
    unittest.main()
