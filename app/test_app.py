"""Unit tests for the order API. Run: python -m unittest discover -s app -v
SNS is mocked, so the tests need no AWS account and no credentials."""
import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

os.environ.setdefault("TOPIC_ARN", "arn:aws:sns:us-east-1:000000000000:test-orders")
os.environ.setdefault("APP_VERSION", "test-sha")

with mock.patch("boto3.client") as fake_client:
    fake_client.return_value.publish.return_value = {"MessageId": "m-1"}
    import app  # noqa: E402


class OrderApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def call(self, path, method="GET", headers=None, with_headers=False):
        req = urllib.request.Request(self.base + path, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                out = r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            out = e.code, e.read().decode(), dict(e.headers)
        return out if with_headers else out[:2]

    def setUp(self):
        app.sns.publish.reset_mock()
        app.sns.publish.side_effect = None

    def test_health_returns_200(self):
        status, body = self.call("/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, "ok")

    def test_root_reports_version(self):
        status, body = self.call("/")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["version"], "test-sha")

    def test_post_order_publishes_event_with_given_id(self):
        status, body = self.call("/orders?id=order-42", method="POST")
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)["eventId"], "order-42")
        sent = json.loads(app.sns.publish.call_args.kwargs["Message"])
        self.assertEqual(sent["eventId"], "order-42")
        self.assertEqual(sent["type"], "OrderCreated")

    def test_post_order_generates_id_when_missing(self):
        status, body = self.call("/orders", method="POST")
        self.assertEqual(status, 202)
        self.assertTrue(json.loads(body)["eventId"])

    def test_unknown_path_is_404(self):
        self.assertEqual(self.call("/nope")[0], 404)
        self.assertEqual(self.call("/nope", method="POST")[0], 404)
        app.sns.publish.assert_not_called()

    # ---------- Practice 8: correlation id, structured logs, EMF ----------
    def test_correlation_id_is_echoed_and_sent_to_sns(self):
        status, _, headers = self.call("/orders", method="POST",
                                       headers={"X-Correlation-Id": "cid-123"}, with_headers=True)
        self.assertEqual(status, 202)
        self.assertEqual(headers["X-Correlation-Id"], "cid-123")
        attrs = app.sns.publish.call_args.kwargs["MessageAttributes"]
        self.assertEqual(attrs["correlationId"]["StringValue"], "cid-123")

    def test_correlation_id_is_generated_when_missing(self):
        _, _, headers = self.call("/", with_headers=True)
        self.assertTrue(headers["X-Correlation-Id"])

    def test_sns_failure_returns_500_and_logs_emf_error(self):
        app.sns.publish.side_effect = RuntimeError("sns down")
        with mock.patch("builtins.print") as out:
            status, body = self.call("/orders", method="POST")
        self.assertEqual(status, 500)
        self.assertIn("correlationId", json.loads(body))
        line = json.loads(out.call_args.args[0])
        self.assertEqual(line["level"], "ERROR")
        self.assertEqual(line["errorType"], "RuntimeError")
        self.assertEqual(line["Errors5xx"], 1)
        self.assertEqual(line["_aws"]["CloudWatchMetrics"][0]["Namespace"], "CAD/Orders")
        self.assertLessEqual(len(line["_aws"]["CloudWatchMetrics"][0]["Dimensions"][0]), 2)

    def test_health_is_not_logged(self):
        with mock.patch("builtins.print") as out:
            self.call("/health")
        out.assert_not_called()


if __name__ == "__main__":
    unittest.main()
