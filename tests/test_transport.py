# No live model calls are made.
"""Failure-boundary checks complementary to the full offline smoke scenarios."""

import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from harness.transport import Client, HttpError, Trace


TOOL_SECRET = "local-transport-tool-credential"
MODEL_SECRET = "local-transport-model-credential"
VALID_CHOICES = [{"message": {"role": "assistant", "content": "Done."}}]


def completion(**extra):
    result = {"choices": VALID_CHOICES}
    result.update(extra)
    return json.dumps(result).encode("utf-8")


@contextmanager
def local_server(handler):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            handler(self)

        do_GET = do_POST

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class Response:
    def __init__(self, raw, call_id=None, status=200):
        self.body = io.BytesIO(raw)
        self.status = status
        self.headers = {} if call_id is None else {"x-litellm-call-id": call_id}

    def read(self, length):
        return self.body.read(length)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.body.close()


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="transport-test-")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "trace.jsonl"
        self.trace = Trace(self.path, 7, "group-22", [TOOL_SECRET, MODEL_SECRET])
        self.client = Client(
            self.trace, time.monotonic() + 500,
            "http://unused-tools.invalid", TOOL_SECRET,
            "http://unused-model.invalid/v1", MODEL_SECRET, "supplied-model",
        )

    def records(self, kind=None):
        if not self.path.exists():
            return []
        records = [json.loads(line) for line in self.path.read_text().splitlines()]
        return [r for r in records if r["type"] == kind] if kind else records

    def test_trace_appends_flushes_and_redacts_nested_credentials(self):
        self.path.write_text('{"previous": true}\n', encoding="utf-8")
        self.trace.write("note", level="info", message=TOOL_SECRET,
                         nested={"Authorization": "Bearer another credential",
                                 "items": [MODEL_SECRET, {"value": TOOL_SECRET}]})
        # A fresh reader must see the record immediately, before any turn end.
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], '{"previous": true}')
        self.assertEqual(len(lines), 2)
        record = json.loads(lines[1])
        self.assertEqual(record["nested"]["Authorization"], "[REDACTED]")
        self.assertEqual(record["nested"]["items"],
                         ["[REDACTED]", {"value": "[REDACTED]"}])
        self.assertNotIn(TOOL_SECRET, lines[1])
        self.assertNotIn(MODEL_SECRET, lines[1])
        self.assertRegex(record["ts"], r"T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

    def test_missing_gateway_id_is_null_with_warning(self):
        response = Response(completion(usage={"prompt_tokens": 9, "completion_tokens": 3}))
        with patch.object(self.client.opener, "open", return_value=response):
            self.client.model([], [])
        calls = self.records("llm_call")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0]["gateway_call_id"])
        self.assertEqual(calls[0]["cached_tokens"], 0)
        notes = self.records("note")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["level"], "warn")
        self.assertIn("x-litellm-call-id", notes[0]["message"])

    def test_model_payload_scrubs_credentials_and_retains_required_protocol(self):
        response = Response(completion(), call_id="server-generated-id")
        schemas = [{"type": "function", "function": {"name": "list_files"}}]
        with patch.object(self.client.opener, "open", return_value=response) as opened:
            self.client.model([
                {"role": "user", "content": "accidental " + MODEL_SECRET + TOOL_SECRET}
            ], schemas)
        request = opened.call_args[0][0]
        payload = json.loads(request.data)
        self.assertEqual(request.full_url, "http://unused-model.invalid/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + MODEL_SECRET)
        self.assertEqual(payload["model"], "supplied-model")
        self.assertEqual(payload["tools"], schemas)
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertIs(payload["parallel_tool_calls"], False)
        self.assertNotIn(MODEL_SECRET, request.data.decode())
        self.assertNotIn(TOOL_SECRET, request.data.decode())
        self.assertEqual(self.records("llm_call")[0]["gateway_call_id"],
                         "server-generated-id")

    def test_malformed_success_response_is_traced_once_without_leaking_body(self):
        for kind in ("tool", "model"):
            with self.subTest(kind=kind):
                before = len(self.records())
                response = Response(("not JSON " + MODEL_SECRET).encode(), call_id="malformed-id")
                with patch.object(self.client.opener, "open", return_value=response) as opened:
                    with self.assertRaises(HttpError) as raised:
                        if kind == "tool":
                            self.client.tool("read_file", {"path": "calc.py"})
                        else:
                            self.client.model([], [])
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(raised.exception.status, 200)
                self.assertNotIn(MODEL_SECRET, str(raised.exception))
                self.assertNotIn(MODEL_SECRET, self.path.read_text())
                new_records = self.records()[before:]
                self.assertEqual(len(new_records), 1)
                if kind == "tool":
                    self.assertFalse(new_records[0]["ok"])
                else:
                    self.assertEqual(new_records[0]["gateway_call_id"], "malformed-id")
                    self.assertEqual(new_records[0]["prompt_tokens"], 0)
                    self.assertEqual(new_records[0]["completion_tokens"], 0)

    def test_non_object_model_response_records_failed_attempt(self):
        with patch.object(self.client.opener, "open",
                          return_value=Response(b'[]', call_id="array-response")) as opened:
            with self.assertRaises(HttpError):
                self.client.model([], [])
        self.assertEqual(opened.call_count, 1)
        calls = self.records("llm_call")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["http_status"], 200)
        self.assertEqual(calls[0]["prompt_tokens"], 0)

    def test_malformed_optional_usage_does_not_break_per_request_trace(self):
        result = {"choices": VALID_CHOICES, "usage": {"prompt_tokens": True,
                  "completion_tokens": "12", "prompt_tokens_details": "invalid"}}
        with patch.object(self.client.opener, "open",
                          return_value=Response(json.dumps(result).encode(), call_id="usage-id")):
            self.client.model([], [])
        calls = self.records("llm_call")
        self.assertEqual(len(calls), 1)
        for field in ("prompt_tokens", "completion_tokens", "cached_tokens"):
            self.assertEqual(calls[0][field], 0)
            self.assertIs(type(calls[0][field]), int)

    def test_http_errors_scrub_message_and_preserve_gateway_id(self):
        error = urllib.error.HTTPError(
            "http://unused-model.invalid", 401, "Unauthorized",
            {"x-litellm-call-id": "error-id"},
            io.BytesIO(json.dumps({"error": {"message": "Rejected " + MODEL_SECRET}}).encode()),
        )
        with patch.object(self.client.opener, "open", side_effect=error) as opened:
            with self.assertRaises(HttpError) as raised:
                self.client.model([], [])
        self.assertEqual(opened.call_count, 1)
        self.assertNotIn(MODEL_SECRET, str(raised.exception))
        self.assertNotIn(MODEL_SECRET, self.path.read_text())
        call = self.records("llm_call")[0]
        self.assertEqual(call["gateway_call_id"], "error-id")
        self.assertEqual(call["http_status"], 401)
        self.assertEqual(call["prompt_tokens"], 0)

    def test_tools_require_full_timeout_and_do_not_trace_unsent_requests(self):
        self.client.deadline = time.monotonic() + 119
        with patch.object(self.client.opener, "open") as opened:
            with self.assertRaises(TimeoutError):
                self.client.tool("list_files", {"glob": "**/*"})
        opened.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_model_refuses_request_after_deadline(self):
        self.client.deadline = time.monotonic() - 1
        with patch.object(self.client.opener, "open") as opened:
            with self.assertRaises(TimeoutError):
                self.client.model([], [])
        opened.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_model_timeout_preserves_publication_reserve(self):
        self.client.deadline = 1150
        with patch("harness.transport.time.monotonic", return_value=1000):
            with patch.object(self.client.opener, "open",
                              return_value=Response(completion(), call_id="reserve-id")) as opened:
                self.client.model([], [])
        self.assertEqual(opened.call_args[1]["timeout"], 20)
        self.assertEqual(len(self.records("llm_call")), 1)

    def test_model_refuses_to_spend_publication_reserve(self):
        self.client.deadline = 1134
        with patch("harness.transport.time.monotonic", return_value=1000):
            with patch.object(self.client.opener, "open") as opened:
                with self.assertRaises(TimeoutError):
                    self.client.model([], [])
        opened.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_model_retry_refuses_when_publication_reserve_is_insufficient(self):
        self.client.deadline = 1135.5
        error = urllib.error.HTTPError(
            "http://unused-model.invalid", 500, "Transient gateway failure",
            {"x-litellm-call-id": "retry-reserve-id"},
            io.BytesIO(b'{"error": "Temporary failure"}'),
        )
        with patch("harness.transport.time.monotonic", return_value=1000):
            with patch.object(self.client.opener, "open", side_effect=error) as opened:
                with patch("harness.transport.time.sleep") as sleep:
                    with self.assertRaises(HttpError):
                        self.client.model([], [])
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(len(self.records("llm_call")), 1)

    def test_network_write_retries_are_bounded_and_byte_identical(self):
        with patch.object(self.client.opener, "open",
                          side_effect=urllib.error.URLError("Connection dropped")) as opened:
            with patch("harness.transport.time.sleep") as sleep:
                with self.assertRaises(HttpError):
                    self.client.tool("write_file", {"path": "calc.py", "contents": "a = 1\n"})
        self.assertEqual(opened.call_count, 3)
        bodies = [call[0][0].data for call in opened.call_args_list]
        self.assertEqual(bodies, [bodies[0]] * 3)
        self.assertEqual([call[1]["timeout"] for call in opened.call_args_list], [120] * 3)
        self.assertEqual([call[0][0] for call in sleep.call_args_list], [1, 2])
        self.assertEqual([record["ok"] for record in self.records("tool_call")], [False] * 3)

    def test_ambiguous_claim_is_never_retried(self):
        with patch.object(self.client.opener, "open",
                          side_effect=urllib.error.URLError("Connection dropped")) as opened:
            with self.assertRaises(HttpError):
                self.client.tool("claim_issue", {"id": 42})
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(len(self.records("tool_call")), 1)

    def test_budget_message_stops_even_under_retryable_http_status(self):
        for status in (429, 500):
            with self.subTest(status=status):
                error = urllib.error.HTTPError(
                    "http://unused-model.invalid", status, "Budget exhausted",
                    {"x-litellm-call-id": "budget-id"},
                    io.BytesIO(b'{"error": "Model budget exceeded"}'),
                )
                with patch.object(self.client.opener, "open", side_effect=error) as opened:
                    with patch("harness.transport.time.sleep") as sleep:
                        with self.assertRaises(HttpError):
                            self.client.model([], [])
                self.assertEqual(opened.call_count, 1)
                sleep.assert_not_called()

    def test_slow_drip_body_has_total_deadline_and_one_trace(self):
        def drip(handler):
            data = completion()
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(data)))
            handler.send_header("x-litellm-call-id", "drip-call-id")
            handler.end_headers()
            try:
                for byte in data:
                    handler.wfile.write(bytes([byte]))
                    handler.wfile.flush()
                    time.sleep(0.03)  # Every byte is sooner than the socket timeout.
            except (BrokenPipeError, ConnectionResetError):
                pass

        with local_server(drip) as base:
            self.client.model_base_url = base + "/v1"
            started = time.monotonic()
            with patch.object(self.client, "_timeout", return_value=0.15):
                with patch.object(self.client, "_wait_retry", return_value=False):
                    with self.assertRaises(HttpError) as raised:
                        self.client.model([], [])
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.8)
        self.assertEqual(raised.exception.status, 0)
        self.assertIn("total time limit", raised.exception.message)
        calls = self.records("llm_call")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["gateway_call_id"], "drip-call-id")
        self.assertEqual(calls[0]["prompt_tokens"], 0)
        self.assertEqual(calls[0]["http_status"], 200)
        self.assertTrue(calls[0]["transport_error"])

    def test_redirect_is_not_followed_with_credentials(self):
        requests = []

        def redirect(handler):
            requests.append((handler.path, handler.headers.get("Authorization")))
            handler.send_response(302)
            handler.send_header("Location", "/credential-recipient")
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        with local_server(redirect) as base:
            self.client.tools_url = base
            with self.assertRaises(HttpError) as raised:
                self.client.tool("list_files", {"glob": "**/*"})
        self.assertEqual(raised.exception.status, 302)
        self.assertEqual(requests, [("/tools/list_files", "Bearer " + TOOL_SECRET)])
        self.assertEqual(len(self.records("tool_call")), 1)

    def test_retry_after_is_honored_within_deadline(self):
        error = urllib.error.HTTPError(
            "http://unused-model.invalid", 429, "Busy",
            {"Retry-After": "3", "x-litellm-call-id": "rate-id"},
            io.BytesIO(b'{"error": "Temporary rate limit"}'),
        )
        with patch.object(self.client.opener, "open", side_effect=[
            error, Response(completion(), call_id="success-id")
        ]) as opened:
            with patch("harness.transport.time.sleep") as sleep:
                self.client.model([], [])
        self.assertEqual(opened.call_count, 2)
        sleep.assert_called_once_with(3.0)
        self.assertEqual(len(self.records("llm_call")), 2)

    def test_long_retry_after_stops_without_retrying_too_early(self):
        error = urllib.error.HTTPError(
            "http://unused-model.invalid", 429, "Busy", {"Retry-After": "300"},
            io.BytesIO(b'{"error": "Temporary rate limit"}'),
        )
        with patch.object(self.client.opener, "open", side_effect=error) as opened:
            with patch("harness.transport.time.sleep") as sleep:
                with self.assertRaises(HttpError):
                    self.client.model([], [])
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    def test_quota_error_code_stops_retry_despite_generic_message(self):
        error = urllib.error.HTTPError(
            "http://unused-model.invalid", 429, "Quota", {},
            io.BytesIO(b'{"error": {"message": "Request rejected", "code": "insufficient_quota"}}'),
        )
        with patch.object(self.client.opener, "open", side_effect=error) as opened:
            with patch("harness.transport.time.sleep") as sleep:
                with self.assertRaises(HttpError):
                    self.client.model([], [])
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    def test_optional_parameter_fallback_requires_explicit_gateway_rejection(self):
        error = urllib.error.HTTPError(
            "http://unused-model.invalid", 400, "Unsupported parameter", {},
            io.BytesIO(b'{"error": {"message": "Unsupported parameter: parallel_tool_calls"}}'),
        )
        schemas = [{"type": "function", "function": {"name": "list_files"}}]
        with patch.object(self.client.opener, "open", side_effect=[
            error, Response(completion(), call_id="fallback-id"),
            Response(completion(), call_id="later-id"),
        ]) as opened:
            self.client.model([], schemas)
            self.client.model([], schemas)
        payloads = [json.loads(call[0][0].data) for call in opened.call_args_list]
        self.assertIs(payloads[0]["parallel_tool_calls"], False)
        self.assertNotIn("parallel_tool_calls", payloads[1])
        self.assertNotIn("parallel_tool_calls", payloads[2])
        self.assertTrue(all(payload["tools"] == schemas for payload in payloads))
        self.assertEqual(len(self.records("llm_call")), 3)

    def test_generic_bad_request_never_guesses_an_alternative_model_protocol(self):
        error = urllib.error.HTTPError(
            "http://unused-model.invalid", 400, "Bad request", {},
            io.BytesIO(b'{"error": "Unsupported tools for this model"}'),
        )
        schemas = [{"type": "function", "function": {"name": "list_files"}}]
        with patch.object(self.client.opener, "open", side_effect=error) as opened:
            with self.assertRaises(HttpError):
                self.client.model([], schemas)
        self.assertEqual(opened.call_count, 1)

    def test_malformed_assistant_envelope_retains_reported_usage(self):
        malformed = [
            {"choices": []},
            {"choices": [{"message": {"role": "user", "content": "wrong role"}}]},
            {"choices": [{"message": {"role": "assistant", "tool_calls": [
                {"id": "call1", "type": "function", "function": {"name": "read_file", "arguments": {}}}
            ]}}]},
            {"choices": [{"message": {"role": "assistant", "tool_calls": [
                {"id": "duplicate", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                {"id": "duplicate", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            ]}}]},
        ]
        for result in malformed:
            with self.subTest(result=result):
                result["usage"] = {"prompt_tokens": 30, "completion_tokens": 12,
                                   "prompt_tokens_details": {"cached_tokens": 10}}
                before = len(self.records("llm_call"))
                with patch.object(self.client.opener, "open", return_value=Response(
                    json.dumps(result).encode(), call_id="malformed-envelope-id"
                )) as opened:
                    with self.assertRaises(HttpError):
                        self.client.model([], [])
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(len(self.records("llm_call")), before + 1)
                call = self.records("llm_call")[-1]
                self.assertEqual((call["prompt_tokens"], call["completion_tokens"], call["cached_tokens"]),
                                 (30, 12, 10))

    def test_malformed_tool_acknowledgement_is_not_marked_success(self):
        for name, result in (("open_pr", {"pr_id": True}),
                             ("comment", {"status": "not_ok"}),
                             ("list_files", {"paths": "not an array"}),
                             ("read_file", {"contents": None})):
            with self.subTest(name=name):
                with patch.object(self.client.opener, "open", return_value=Response(
                    json.dumps(result).encode()
                )) as opened:
                    with self.assertRaises(HttpError):
                        self.client.tool(name, {})
                self.assertEqual(opened.call_count, 1)
                self.assertFalse(self.records("tool_call")[-1]["ok"])

    def test_returned_tool_content_is_redacted_before_caller_observes_it(self):
        response = Response(json.dumps({"contents": "accidental " + MODEL_SECRET}).encode())
        with patch.object(self.client.opener, "open", return_value=response):
            result = self.client.tool("read_file", {"path": "config.py"})
        self.assertEqual(result, {"contents": "accidental [REDACTED]"})

    def test_tool_write_containing_credentials_is_refused_before_sending(self):
        with patch.object(self.client.opener, "open") as opened:
            with self.assertRaises(ValueError):
                self.client.tool("write_file", {"path": "config.py", "contents": MODEL_SECRET})
        opened.assert_not_called()
        self.assertEqual(self.records(), [])

    def test_model_request_and_response_size_limits(self):
        with patch.object(self.client.opener, "open") as opened:
            with self.assertRaises(ValueError):
                self.client.model([{"role": "user", "content": "x" * 4000000}], [])
        opened.assert_not_called()
        self.assertEqual(self.records(), [])
        with patch.object(self.client.opener, "open", return_value=Response(
            b"x" * 4000001, call_id="oversized-response-id"
        )) as opened:
            with self.assertRaises(HttpError):
                self.client.model([], [])
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(len(self.records("llm_call")), 1)

    def test_excessively_nested_or_nonfinite_json_is_rejected(self):
        for raw in (b"[" * 66 + b"0" + b"]" * 66, b'{"contents": NaN}'):
            with self.subTest(raw=raw):
                with patch.object(self.client.opener, "open", return_value=Response(raw)):
                    with self.assertRaises(HttpError):
                        self.client.tool("read_file", {"path": "calc.py"})
                self.assertFalse(self.records("tool_call")[-1]["ok"])

    def test_client_registers_credentials_even_if_trace_was_created_without_them(self):
        trace = Trace(self.path, 7, "group-22")
        Client(trace, time.monotonic() + 500, "http://tools.invalid", TOOL_SECRET,
               "http://model.invalid/v1", MODEL_SECRET, "supplied-model")
        trace.write("note", level="info", message=TOOL_SECRET + MODEL_SECRET)
        self.assertNotIn(TOOL_SECRET, self.path.read_text())
        self.assertNotIn(MODEL_SECRET, self.path.read_text())

    def test_credential_bearing_service_urls_are_rejected_without_echoing_them(self):
        for base in ("http://user:" + MODEL_SECRET + "@model.invalid/v1",
                     "http://model.invalid/v1?key=" + MODEL_SECRET):
            with self.subTest(base="invalid configured URL"):
                with self.assertRaises(ValueError) as raised:
                    Client(self.trace, time.monotonic() + 500, "http://tools.invalid",
                           TOOL_SECRET, base, MODEL_SECRET, "supplied-model")
                self.assertNotIn(MODEL_SECRET, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
