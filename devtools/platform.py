# Local simulator built from TOOLS.md. This is not the university's implementation.
"""In-memory tool service with real HTTP, assignment guards, and optional model scripts."""

import fnmatch
import hashlib
import json
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


COMMON = {"list_issues", "list_prs", "list_files", "read_file"}
ALLOWED = {
    "implement": COMMON | {"claim_issue", "write_file", "open_pr"},
    "review": COMMON | {"review_pr"},
    "repair": COMMON | {"write_file", "open_pr", "comment"},
    "discover": COMMON | {"create_issue"},
}
FIELDS = {
    "list_issues": {"state": str}, "list_prs": {"state": str},
    "list_files": {"glob": str}, "read_file": {"path": str},
    "claim_issue": {"id": int}, "write_file": {"path": str, "contents": str},
    "open_pr": {"branch": str, "title": str, "body": str},
    "review_pr": {"pr_id": int, "verdict": str, "comment": str},
    "comment": {"target": str, "body": str},
    "create_issue": {"request_id": str, "title": str, "body": str},
}


class PlatformError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def checked_path(path):
    if not isinstance(path, str) or not path or len(path) > 1024:
        raise PlatformError(400, "Invalid repository path")
    if any(c in path for c in "*?[]\\") or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise PlatformError(400, "Invalid path characters")
    if any(part in ("", ".", "..", ".git") for part in path.split("/")):
        raise PlatformError(400, "Invalid path segment")
    return path


def full_glob(path, pattern):
    """Match path segments, including zero segments for ** (Python 3.8 compatible)."""
    parts, patterns = path.split("/"), pattern.split("/")

    def match(i, j):
        if j == len(patterns):
            return i == len(parts)
        if patterns[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return (i < len(parts) and fnmatch.fnmatchcase(parts[i], patterns[j])
                and match(i + 1, j + 1))

    return match(0, 0)


def validate_tool_messages(messages):
    """Require every assistant tool call to have exactly one result before next turn."""
    if not isinstance(messages, list):
        raise PlatformError(400, "messages must be an array")
    pending = set()
    seen = set()
    for message in messages:
        if not isinstance(message, dict):
            raise PlatformError(400, "Each message must be an object")
        if message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                raise PlatformError(400, "Tool result is missing a matching call or is duplicated")
            pending.remove(call_id)
            continue
        if pending:
            raise PlatformError(400, "Every assistant tool call needs a result before another message")
        if message.get("role") == "assistant":
            calls = message.get("tool_calls") or []
            if not isinstance(calls, list):
                raise PlatformError(400, "tool_calls must be an array")
            for call in calls:
                if not isinstance(call, dict):
                    raise PlatformError(400, "Each tool call must be an object")
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id or call_id in seen:
                    raise PlatformError(400, "Tool call IDs must be unique nonempty strings")
                pending.add(call_id)
                seen.add(call_id)
    if pending:
        raise PlatformError(400, "Model request has unanswered assistant tool calls")


class LocalPlatform:
    """One turn's server state. A script is optional; live mode supplies none.

    Public state: files is the assigned view; staged are writes; published is the
    full replacement proposal or None. tool_events contain status metadata only.
    """

    def __init__(self, task, files, tool_token, model_name=None, model_key=None,
                 script=None, existing_issues=None):
        self.task = task
        self.files = dict(files)
        self.tool_token = tool_token
        self.model_name = model_name
        self.model_key = model_key
        self.script = list(script) if script is not None else None
        self.existing_issues = list(existing_issues or [])
        self.staged = {}
        self.published = None
        self.publication = None
        self.review = None
        self.comments = []
        self.created = []
        self.tool_events = []
        self.model_events = []
        self._issue_ids = {}
        self._lock = threading.Lock()
        self.server = None
        self.thread = None

    def _validate(self, name, args):
        if name not in FIELDS:
            raise PlatformError(404, "Unknown tool")
        if name not in ALLOWED[self.task["role"]]:
            raise PlatformError(403, "Tool is not permitted for this assignment")
        spec = FIELDS[name]
        if not isinstance(args, dict) or set(args) != set(spec):
            raise PlatformError(400, "Arguments must contain exactly: " + ", ".join(spec))
        for key, expected in spec.items():
            if type(args[key]) is not expected:
                raise PlatformError(400, "Wrong argument type: " + key)
            if expected is str and len(args[key].encode("utf-8")) > 100000:
                raise PlatformError(400, "String argument exceeds 100000 UTF-8 bytes")
        if "path" in args:
            checked_path(args["path"])

    def execute(self, name, args):
        """Apply a tool request; raise PlatformError for a contract error."""
        self._validate(name, args)
        view = dict(self.files, **self.staged)
        if name == "list_issues":
            if args["state"] not in ("open", "closed", "all"):
                raise PlatformError(400, "Invalid issue state")
            return [] if args["state"] == "closed" else self.existing_issues + [
                {"id": item["id"], "title": item["title"], "body": item["body"],
                 "assignee": None} for item in self.created]
        if name == "list_prs":
            if args["state"] not in ("open", "closed", "merged", "all"):
                raise PlatformError(400, "Invalid PR state")
            pr = self.task.get("pr")
            if not pr or args["state"] in ("closed", "merged"):
                return []
            author = "local-agent" if self.task["role"] == "repair" else "another-student-group"
            return [{"id": pr["id"], "author": author, "title": pr["title"],
                     "files_changed": pr["files_changed"]}]
        if name == "list_files":
            return {"paths": sorted(path for path in view if full_glob(path, args["glob"]))}
        if name == "read_file":
            if args["path"] not in view:
                raise PlatformError(404, "File does not exist in this turn's view")
            return {"contents": view[args["path"]]}
        if name == "claim_issue":
            if args["id"] != self.task["issue"]["id"]:
                raise PlatformError(403, "Only the assigned issue may be claimed")
            raise PlatformError(409, "Assigned issue is already claimed by this agent")
        if name == "write_file":
            if self.publication is not None:
                raise PlatformError(409, "This turn already published")
            view[args["path"]] = args["contents"]
            if len(view) > 10000 or sum(len(s.encode("utf-8")) for s in view.values()) > 10000000:
                raise PlatformError(400, "Repository size limit exceeded")
            self.staged[args["path"]] = args["contents"]
            return {"status": "ok"}
        if name == "open_pr":
            if args["branch"] != self.task["publish_branch"]:
                raise PlatformError(403, "Use the assigned publish_branch unchanged")
            if self.publication is not None:
                if args != self.publication:
                    raise PlatformError(409, "Already published with different arguments")
                return {"pr_id": 27}
            if not any(self.files.get(path) != value for path, value in self.staged.items()):
                raise PlatformError(409, "Nothing staged or staged files change nothing")
            self.published, self.publication = view, dict(args)
            return {"pr_id": 27}
        if name == "review_pr":
            if args["pr_id"] != self.task["pr"]["id"]:
                raise PlatformError(403, "Only the assigned PR may be reviewed")
            if args["verdict"] not in ("approve", "request_changes"):
                raise PlatformError(400, "Invalid review verdict")
            if self.review and self.review != args:
                raise PlatformError(409, "This turn already recorded a review")
            self.review = dict(args)
            return {"status": "ok"}
        if name == "comment":
            if args["target"] != "pr:" + str(self.task["pr"]["id"]):
                raise PlatformError(403, "Only the assigned repair PR may be commented on")
            self.comments.append(dict(args))
            return {"status": "ok"}
        if name == "create_issue":
            request_id = args["request_id"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", request_id):
                raise PlatformError(400, "Invalid request_id")
            if not args["title"].strip() or len(args["title"]) > 255 or not args["body"].strip():
                raise PlatformError(400, "Issue needs a nonblank title and body")
            if len(args["body"].encode("utf-8")) > 90000:
                raise PlatformError(400, "Issue body exceeds 90000 UTF-8 bytes")
            if request_id in self._issue_ids:
                previous = self._issue_ids[request_id]
                if any(previous[key] != args[key] for key in args):
                    raise PlatformError(409, "request_id was used with different contents")
                return {"id": previous["id"]}
            challenge = self.task["challenge"]
            limit = min(challenge["remaining_issues"], challenge["max_issues_per_agent"])
            if len(self.created) >= limit:
                raise PlatformError(403, "Discovery allowance exhausted")
            item = dict(args, id=50 + len(self.created))
            self._issue_ids[request_id] = item
            self.created.append(item)
            return {"id": item["id"]}
        raise PlatformError(404, "Unknown tool")

    def _scripted_model(self, payload):
        if self.script is None:
            raise PlatformError(404, "No scripted model enabled; live mode uses your gateway")
        if not isinstance(payload, dict):
            raise PlatformError(400, "Model request must be a JSON object")
        if payload.get("model") != self.model_name:
            raise PlatformError(400, "The supplied MODEL_NAME was not used")
        validate_tool_messages(payload.get("messages"))
        request_number = len(self.model_events) + 1
        reply = self.script.pop(0) if self.script else "Done."
        if isinstance(reply, str):
            message = {"role": "assistant", "content": reply}
        else:
            actions = reply if isinstance(reply, list) else [reply]
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_%d_%d" % (request_number, index), "type": "function",
                 "function": {"name": item["name"], "arguments": json.dumps(item["args"])}}
                for index, item in enumerate(actions)]}
        call_id = "local-scripted-%d" % request_number
        self.model_events.append({"request": request_number, "status": 200,
                                  "gateway_call_id": call_id, "mode": "scripted"})
        return {"id": call_id, "model": self.model_name, "object": "chat.completion",
                "choices": [{"index": 0, "message": message,
                             "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                          "prompt_tokens_details": {"cached_tokens": 0}}}, call_id

    def handle(self, path, authorization, payload):
        """Return HTTP status, JSON body, optional model call ID; no credential logging."""
        with self._lock:
            if path == "/v1/chat/completions":
                if authorization != "Bearer " + str(self.model_key):
                    return 401, {"error": "Invalid local model token"}, None
                try:
                    result, call_id = self._scripted_model(payload)
                    return 200, result, call_id
                except PlatformError as error:
                    call_id = "local-scripted-error-%d" % (len(self.model_events) + 1)
                    self.model_events.append({"request": len(self.model_events) + 1, "status": error.status,
                                              "gateway_call_id": call_id, "mode": "scripted"})
                    return error.status, {"error": str(error)}, call_id
            if not path.startswith("/tools/"):
                return 404, {"error": "Unknown endpoint"}, None
            name = path[len("/tools/"):]
            status, result = 200, None
            try:
                if authorization != "Bearer " + self.tool_token:
                    raise PlatformError(401, "Invalid tool token")
                result = self.execute(name, payload)
            except PlatformError as error:
                status, result = error.status, {"error": str(error)}
            self.tool_events.append({
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "tool": name, "status": status,
                "argument_fields": sorted(payload) if isinstance(payload, dict) else [],
                "arguments_sha256": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
            })
            return status, result, None

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server.server_port

    def __enter__(self):
        platform = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                call_id = None
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 0 or length > 1000000:
                        raise PlatformError(400, "Request body exceeds limit")
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    status, result, call_id = platform.handle(
                        self.path, self.headers.get("Authorization"), payload)
                except (ValueError, UnicodeError):
                    status, result = 400, {"error": "Invalid JSON request"}
                except PlatformError as error:
                    status, result = error.status, {"error": str(error)}
                encoded = json.dumps(result).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                if call_id:
                    self.send_header("x-litellm-call-id", call_id)
                self.end_headers()
                self.wfile.write(encoded)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
