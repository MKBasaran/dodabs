"""Small HTTP clients with per-attempt tracing and bounded, safe retries."""

import datetime
import email.utils
import http.client
import json
import math
import re
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path


class Trace:
    """Append and flush schema-v2 records, scrubbing known credential values."""

    def __init__(self, path, turn, agent, secrets=()):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.turn = int(turn)
        self.agent = str(agent)
        self.secrets = []
        self.add_secrets(*secrets)

    def add_secrets(self, *secrets):
        self.secrets = sorted(set(self.secrets) | {
            secret for secret in secrets if isinstance(secret, str) and secret
        }, key=len, reverse=True)

    def redact(self, value):
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTED]")
            return value
        if isinstance(value, dict):
            return {
                self.redact(str(key)): (
                    "[REDACTED]"
                    if str(key).lower() in {
                        "authorization", "tools_token", "model_api_key"
                    }
                    else self.redact(item)
                )
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.redact(item) for item in value]
        return value

    def write(self, record_type, **fields):
        record = dict(fields)
        record.update(
            v=2,
            ts=datetime.datetime.now(datetime.timezone.utc).isoformat(
                timespec="milliseconds"
            ).replace("+00:00", "Z"),
            turn=self.turn,
            agent=self.agent,
            type=record_type,
        )
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(self.redact(record), ensure_ascii=False) + "\n")
            handle.flush()


class HttpError(Exception):
    """A remote failure; status 0 denotes a connection/transport failure."""

    def __init__(self, status, message, call_id=None, retry_after=None, http_status=None):
        self.status = status
        self.message = message
        self.call_id = call_id
        self.retry_after = retry_after
        self.http_status = http_status if http_status is not None else (status or None)
        super().__init__("HTTP {}: {}".format(status, message))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward the supplied bearer credential.
        return None


class _RequestDeadline(TimeoutError):
    pass


@contextmanager
def _total_deadline(seconds):
    """Interrupt connect, headers, body reads and decoding at a total deadline.

    The course container is Linux and the agent calls HTTP on its main thread.
    Unlike a socket inactivity timeout, this also stops a slowly dripping body.
    Refuse unsupported callers instead of silently abandoning the time bound.
    """
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "setitimer"):
        raise RuntimeError("HTTP total deadlines require the Unix main thread")
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()

    def expired(_signum, _frame):
        raise _RequestDeadline("Request exceeded its total time limit")

    signal.signal(signal.SIGALRM, expired)
    duration = min(seconds, previous_timer[0]) if previous_timer[0] else seconds
    signal.setitimer(signal.ITIMER_REAL, duration)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            remaining = max(0.000001, previous_timer[0] - (time.monotonic() - started))
            signal.setitimer(signal.ITIMER_REAL, remaining, previous_timer[1])


def _load_json(raw):
    def invalid_constant(_value):
        raise ValueError("Non-finite JSON number")

    value = json.loads(raw.decode("utf-8"), parse_constant=invalid_constant)
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 64:
            raise ValueError("JSON nesting exceeds 64 levels")
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return value


def _retry_after(headers):
    value = headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except (TypeError, ValueError):
        try:
            date = email.utils.parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=datetime.timezone.utc)
            return max(0.0, date.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None


def _shorten(value, limit=500):
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "... [truncated; {} characters]".format(len(value))
    if isinstance(value, dict):
        return {key: _shorten(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_shorten(item, limit) for item in value]
    return value


def _tokens(value):
    return value if type(value) is int and value >= 0 else 0


class Client:
    """Blocking clients with a shared turn deadline and at most two retries."""

    def __init__(self, trace, deadline, tools_url, tools_token, model_base_url,
                 model_api_key, model_name):
        self.trace = trace
        self.trace.add_secrets(tools_token, model_api_key)
        self.deadline = deadline
        self.tools_url = self._base_url(tools_url)
        self.tools_token = tools_token
        self.model_base_url = self._base_url(model_base_url)
        self.model_api_key = model_api_key
        self.model_name = model_name
        self.parallel_tool_calls_supported = True
        if (not isinstance(model_name, str) or not model_name.strip()
                or self.trace.redact(model_name) != model_name):
            raise ValueError("Model name must be nonempty text without credentials")
        for token in (tools_token, model_api_key):
            if not isinstance(token, str) or not token or any(ord(char) < 33 or ord(char) > 126 for char in token):
                raise ValueError("Bearer credentials must be nonempty ASCII tokens without whitespace")
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )

    @staticmethod
    def _base_url(value):
        try:
            parsed = urllib.parse.urlsplit(value)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment or parsed.port == 0
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("Service URLs must be HTTP(S), without userinfo, query or fragment")
        return value.rstrip("/")

    def _timeout(self, kind):
        remaining = self.deadline - time.monotonic()
        if kind == "tool":
            if remaining < 120:
                raise TimeoutError("Not enough turn time for a 120-second tool timeout")
            return 120
        if remaining < 135:
            raise TimeoutError("Not enough turn time to call the model and publish a result")
        return min(90, remaining - 130)

    def _request(self, url, token, body, timeout):
        request = urllib.request.Request(
            url, data=body,
            headers={"Authorization": "Bearer " + token,
                     "Content-Type": "application/json"}, method="POST",
        )
        call_id = None
        observed_status = None
        # A file/listing response can be larger than model output. Each limit is
        # on encoded JSON bytes, accounting for escaping of UTF-8 file contents.
        response_limit = 4000000 if url.endswith("/chat/completions") else 16000000
        with _total_deadline(timeout):
            try:
                try:
                    with self.opener.open(request, timeout=timeout) as response:
                        call_id = self.trace.redact(response.headers.get("x-litellm-call-id"))
                        status = response.status
                        observed_status = status
                        raw = response.read(response_limit + 1)
                        if len(raw) > response_limit:
                            raise HttpError(status, "Response exceeded the encoded JSON size limit", call_id)
                        if status != 200:
                            raise HttpError(status, "Unexpected response status", call_id)
                        try:
                            return _load_json(raw), call_id
                        except (ValueError, UnicodeError, RecursionError):
                            raise HttpError(status, "Response was not valid, bounded UTF-8 JSON", call_id)
                except urllib.error.HTTPError as error:
                    observed_status = error.code
                    call_id = self.trace.redact(error.headers.get("x-litellm-call-id"))
                    retry_after = _retry_after(error.headers)
                    try:
                        raw = error.read(65537)
                    finally:
                        error.close()
                    message = "HTTP error response was not valid, bounded JSON"
                    if len(raw) <= 65536:
                        try:
                            parsed = _load_json(raw)
                            detail = parsed.get("error") if isinstance(parsed, dict) else None
                            if isinstance(detail, str):
                                message = detail
                            elif isinstance(detail, dict):
                                code = detail.get("code")
                                message = detail.get("message", "Gateway rejected request")
                                if not isinstance(message, str):
                                    message = "Gateway rejected request"
                                if isinstance(code, str):
                                    message += " (" + code + ")"
                        except (ValueError, UnicodeError, RecursionError):
                            pass
                    raise HttpError(error.code, self.trace.redact(message)[:1000], call_id, retry_after)
            except _RequestDeadline:
                raise HttpError(0, "Request exceeded its total time limit", call_id,
                                http_status=observed_status) from None
            except (urllib.error.URLError, OSError, http.client.HTTPException):
                # Socket exception strings can contain credential-bearing URLs;
                # the type/status provides sufficient diagnostics without them.
                raise HttpError(0, "Connection failed or response was interrupted", call_id,
                                http_status=observed_status) from None

    @staticmethod
    def _budget_exhausted(error):
        message = error.message.lower().replace("_", " ").replace("-", " ")
        return error.status == 402 or (
            any(term in message for term in ("budget", "quota")) and any(word in message for word in (
                "exceed", "exhaust", "spent", "limit", "insufficient", "reached"
            ))
        ) or any(term in message for term in (
            "insufficient quota", "quota exceeded", "quota exhausted",
            "insufficient credits", "credit balance", "billing hard limit",
            "spend limit",
        ))

    def _can_retry(self, error, kind, name):
        if kind == "model" and self._budget_exhausted(error):
            return False
        if error.status == 429:
            return True  # Server contract: this request did not execute.
        if kind == "tool" and name in {"comment", "claim_issue"}:
            return False
        return error.status == 0 or 500 <= error.status < 600

    def _wait_retry(self, attempt, kind, retry_after=None):
        delay = max(2 ** attempt, retry_after or 0)
        minimum = 120 if kind == "tool" else 135
        if delay > 30 or self.deadline - time.monotonic() < delay + minimum:
            return False
        time.sleep(delay)
        return True

    @staticmethod
    def _validate_tool_result(name, result, call_id):
        def strings(value):
            return isinstance(value, list) and all(isinstance(item, str) for item in value)

        valid = False
        if name in {"list_issues", "list_prs"}:
            valid = isinstance(result, list)
            for item in result if valid else []:
                if not isinstance(item, dict) or type(item.get("id")) is not int:
                    valid = False
                    break
                if not isinstance(item.get("title"), str):
                    valid = False
                    break
                if name == "list_issues":
                    if (not isinstance(item.get("body"), str) or "assignee" not in item
                            or (item["assignee"] is not None and not isinstance(item["assignee"], str))):
                        valid = False
                        break
                elif not isinstance(item.get("author"), str) or not strings(item.get("files_changed")):
                    valid = False
                    break
        elif isinstance(result, dict):
            if name == "list_files":
                valid = strings(result.get("paths")) and len(result["paths"]) <= 10000
            elif name == "read_file":
                contents = result.get("contents")
                try:
                    valid = isinstance(contents, str) and len(contents.encode("utf-8")) <= 1000000
                except UnicodeError:
                    valid = False
            elif name in {"open_pr", "create_issue"}:
                number = result.get("pr_id" if name == "open_pr" else "id")
                valid = type(number) is int and number > 0
            elif name in {"claim_issue", "write_file", "review_pr", "comment"}:
                valid = result.get("status") == "ok"
        if not valid:
            raise HttpError(200, "Tool response did not match the " + name + " schema", call_id)

    @staticmethod
    def _validate_model_result(result, call_id):
        def invalid(message):
            raise HttpError(200, "Invalid model response: " + message, call_id)

        if not isinstance(result, dict):
            invalid("expected an object")
        choices = result.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            invalid("expected a nonempty choices array")
        message = choices[0].get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            invalid("expected an assistant message")
        if message.get("content") is not None and not isinstance(message["content"], str):
            invalid("assistant content must be text or null")
        calls = message.get("tool_calls")
        if calls is None:
            return
        if not isinstance(calls, list):
            invalid("tool_calls must be an array")
        seen = set()
        for call in calls:
            if not isinstance(call, dict) or call.get("type") != "function":
                invalid("expected a function tool call")
            identifier = call.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in seen:
                invalid("tool call IDs must be nonempty and unique")
            seen.add(identifier)
            function = call.get("function")
            if not isinstance(function, dict):
                invalid("tool call has no function object")
            if not isinstance(function.get("name"), str) or not function["name"]:
                invalid("function name must be nonempty text")
            if not isinstance(function.get("arguments"), str):
                invalid("function arguments must be a JSON string")
            # Invalid JSON/argument schemas are repairable by the agent loop;
            # only the message envelope is validated at this boundary.

    def tool(self, name, args):
        if not isinstance(name, str) or re.fullmatch(r"[a-z_][a-z0-9_]{0,63}", name) is None:
            raise ValueError("Invalid tool name")
        if self.trace.redact(args) != args:
            raise ValueError("Tool arguments must not contain credentials")
        # Serialize only once: every retry sends byte-identical arguments.
        body = json.dumps(args, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(body) > 1000000:
            raise ValueError("Tool request exceeds the 1,000,000-byte body limit")
        for attempt in range(3):
            timeout = self._timeout("tool")
            started = time.monotonic()
            failure = None
            try:
                result, call_id = self._request(
                    self.tools_url + "/tools/" + name, self.tools_token, body, timeout
                )
                self._validate_tool_result(name, result, call_id)
                if isinstance(result, dict) and "pr_id" in result:
                    summary = "PR #{}".format(result["pr_id"])
                elif isinstance(result, dict) and isinstance(result.get("paths"), list):
                    summary = "{} files".format(len(result["paths"]))
                elif isinstance(result, dict) and "id" in result:
                    summary = "Issue #{}".format(result["id"])
                else:
                    summary = "HTTP 200"
            except HttpError as error:
                failure = error
                summary = "HTTP {}: {}".format(error.status, error.message[:300])
            self.trace.write(
                "tool_call", tool=name, args=_shorten(self.trace.redact(args)),
                ok=failure is None, result_summary=summary,
                latency_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
            if failure is None:
                return self.trace.redact(result)
            if (attempt == 2 or not self._can_retry(failure, "tool", name)
                    or not self._wait_retry(attempt, "tool", failure.retry_after)):
                raise failure

    def model(self, messages, schemas):
        payload = {"model": self.model_name, "messages": self.trace.redact(messages)}
        if schemas:
            payload.update(tools=self.trace.redact(schemas), tool_choice="auto")
            if self.parallel_tool_calls_supported:
                payload["parallel_tool_calls"] = False
        for attempt in range(3):
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(body) > 4000000:
                raise ValueError("Model request exceeds the 4,000,000-byte body limit")
            timeout = self._timeout("model")
            started = time.monotonic()
            failure = None
            call_id = None
            usage = {}
            try:
                result, call_id = self._request(
                    self.model_base_url + "/chat/completions", self.model_api_key,
                    body, timeout,
                )
                usage = (result.get("usage") or {}) if isinstance(result, dict) else {}
                if not isinstance(usage, dict):
                    usage = {}
                self._validate_model_result(result, call_id)
            except HttpError as error:
                failure = error
                call_id = error.call_id
            details = usage.get("prompt_tokens_details") or {}
            if not isinstance(details, dict):
                details = {}
            fields = {
                "model": self.model_name,
                "prompt_tokens": _tokens(usage.get("prompt_tokens")),
                "completion_tokens": _tokens(usage.get("completion_tokens")),
                "cached_tokens": _tokens(details.get("cached_tokens")),
                "latency_ms": max(0, int((time.monotonic() - started) * 1000)),
                "gateway_call_id": call_id,
            }
            if failure is not None:
                fields.update(http_status=failure.http_status or failure.status,
                              error=failure.message[:500])
                if failure.status == 0:
                    fields["transport_error"] = True
            self.trace.write("llm_call", **fields)
            if call_id is None:
                self.trace.write("note", level="warn",
                                 message="Model response has no x-litellm-call-id header")
            if failure is None:
                return self.trace.redact(result)
            # Some compatible gateways reject this optional standard parameter.
            # Only an explicit unsupported-parameter error permits its removal;
            # native tool calling itself is never silently replaced or guessed.
            unsupported_parallel = (
                failure.status in {400, 422} and "parallel_tool_calls" in failure.message.lower()
                and any(term in failure.message.lower() for term in (
                    "unsupported", "not supported", "unknown", "unrecognized", "unexpected"
                ))
            )
            if attempt < 2 and "parallel_tool_calls" in payload and unsupported_parallel:
                del payload["parallel_tool_calls"]
                self.parallel_tool_calls_supported = False
                self.trace.write("note", level="warn",
                                 message="Gateway explicitly rejected parallel_tool_calls; retrying without this optional parameter")
                continue
            if (attempt == 2 or not self._can_retry(failure, "model", "")
                    or not self._wait_retry(attempt, "model", failure.retry_after)):
                raise failure
