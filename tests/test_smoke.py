# These are mocks, not the official smoke test.
"""Exercise the actual entrypoint against local HTTP services, without API keys."""

import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ROOT = Path(__file__).resolve().parents[1]
MODEL = "model-name-supplied-by-platform"
TOOL_KEY = "local-tool-secret-not-a-real-key"
MODEL_KEY = "local-model-secret-not-a-real-key"
BAD_CODE = "def add(a, b):\n    return a - b\n"
GOOD_CODE = "def add(a, b):\n    return a + b\n"
MAIN_FILES = {"calc.py": BAD_CODE, "README.md": "add(a, b) returns a + b.\n"}
ISSUE = {"id": 42, "title": "Fix addition", "body": "add(a, b) must return a + b."}
PR = {
    "id": 14,
    "title": "Fix addition",
    "body": "Fixes issue 42.",
    "head_sha": "2" * 40,
    "files_changed": ["calc.py", "preserved.txt"],
    "reviews": [],
    "source_issue": ISSUE,
    "instructions": "Publish complete repaired proposal against main.",
}
COMMON = {"list_issues", "list_prs", "list_files", "read_file"}
ALLOWED = {
    "implement": COMMON | {"claim_issue", "write_file", "open_pr"},
    "review": COMMON | {"review_pr"},
    "repair": COMMON | {"write_file", "open_pr", "comment"},
    "discover": COMMON | {"create_issue"},
}
FIELDS = {
    "list_issues": {"state"}, "list_prs": {"state"}, "list_files": {"glob"},
    "read_file": {"path"}, "claim_issue": {"id"},
    "write_file": {"path", "contents"}, "open_pr": {"branch", "title", "body"},
    "review_pr": {"pr_id", "verdict", "comment"},
    "comment": {"target", "body"}, "create_issue": {"request_id", "title", "body"},
}


def action(name, **args):
    return {"name": name, "arguments": json.dumps(args)}


def assignment(role):
    result = {"turn": 3, "role": role, "main_sha": "1" * 40,
              "publish_branch": "student-group-22/weekly-03/turn-3"}
    if role == "implement":
        result["issue"] = copy.deepcopy(ISSUE)
    elif role in ("review", "repair"):
        result["pr"] = copy.deepcopy(PR)
    else:
        result["challenge"] = {"id": 1, "title": "Find arithmetic bugs",
                               "body": "Match the README.", "max_issues_per_agent": 2,
                               "remaining_issues": 2}
    return result


class FakePlatform:
    """Strict subset of the supplied protocol, with deterministic model replies."""

    def __init__(self, task, script, files=None, model_failures=None, tool_failures=None):
        self.task = task
        self.script = list(script)
        self.files = dict(MAIN_FILES if files is None else files)
        self.staged = {}
        self.published = None
        self.verdict = None
        self.comments = []
        self.issues = []
        self.requests = []
        self.model_requests = []
        self.violations = []
        self.model_failures = list(model_failures or [])
        self.tool_failures = {k: list(v) for k, v in (tool_failures or {}).items()}
        platform = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length))
                try:
                    status, result, call_id = platform.handle(
                        self.path, self.headers.get("Authorization"), payload)
                except Exception as exc:
                    platform.violations.append(str(exc))
                    status, result, call_id = 400, {"error": str(exc)}, None
                if status == 0:
                    # The server may have applied the write before disconnecting.
                    self.close_connection = True
                    return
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

    @property
    def url(self):
        return "http://127.0.0.1:%s" % self.server.server_port

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def handle(self, path, authorization, payload):
        if path == "/v1/chat/completions":
            assert authorization == "Bearer " + MODEL_KEY, "wrong model authorization"
            assert payload["model"] == MODEL, "hardcoded or missing model name"
            encoded = json.dumps(payload)
            assert TOOL_KEY not in encoded and MODEL_KEY not in encoded, "key sent to model"
            self.model_requests.append(payload)
            call_id = "fake-call-%d" % len(self.model_requests)
            if self.model_failures:
                status, error = self.model_failures.pop(0)
                return status, {"error": {"message": error}}, call_id
            names = {item["function"]["name"] for item in payload.get("tools", [])}
            assert ALLOWED[self.task["role"]] <= names, "missing allowed tool schema"
            assert not (set(FIELDS) - ALLOWED[self.task["role"]]) & names, "forbidden tool schema"
            reply = self.script.pop(0) if self.script else "Done."
            if isinstance(reply, str):
                message = {"role": "assistant", "content": reply}
                finish_reason = "stop"
            else:
                actions = reply if isinstance(reply, list) else [reply]
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_%d_%d" % (len(self.model_requests), index),
                     "type": "function", "function": item}
                    for index, item in enumerate(actions)
                ]}
                finish_reason = "tool_calls"
            return 200, {
                "id": "completion-%d" % len(self.model_requests), "object": "chat.completion",
                "model": MODEL, "choices": [{"index": 0, "message": message,
                                               "finish_reason": finish_reason}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10,
                          "prompt_tokens_details": {"cached_tokens": 5}},
            }, call_id

        assert path.startswith("/tools/"), "unknown endpoint " + path
        name = path.split("/")[-1]
        assert authorization == "Bearer " + TOOL_KEY, "wrong tool authorization"
        assert name in ALLOWED[self.task["role"]], "forbidden tool " + name
        assert set(payload) == FIELDS[name], "wrong fields for " + name
        self.requests.append((name, copy.deepcopy(payload)))
        failures = self.tool_failures.get(name, [])
        if failures:
            status, error = failures.pop(0)
            return status, {"error": error}, None
        if name == "list_issues":
            if self.task["role"] == "discover":
                result = [{"id": 41, "title": "Fix documentation spelling",
                           "body": "Correct the greeting typo.", "assignee": None}]
            else:
                result = [dict(ISSUE, assignee="student-group-22")]
        elif name == "list_prs":
            result = [{"id": 14, "author": "another-group", "title": "Fix addition",
                       "files_changed": PR["files_changed"]}]
        elif name == "list_files":
            result = {"paths": sorted(set(self.files) | set(self.staged))}
        elif name == "read_file":
            path = payload["path"]
            if path not in self.staged and path not in self.files:
                return 404, {"error": "File not found"}, None
            result = {"contents": self.staged.get(path, self.files.get(path))}
        elif name == "claim_issue":
            assert payload["id"] == self.task["issue"]["id"], "wrong assigned issue"
            return 409, {"error": "Issue already claimed"}, None
        elif name == "write_file":
            assert self.published is None, "write after publication"
            self.staged[payload["path"]] = payload["contents"]
            result = {"status": "ok"}
        elif name == "open_pr":
            assert payload["branch"] == self.task["publish_branch"], "wrong publish branch"
            if not any(self.files.get(p) != text for p, text in self.staged.items()):
                return 409, {"error": "Nothing staged or staged files change nothing"}, None
            self.published = dict(self.files, **self.staged)
            result = {"pr_id": 27}
        elif name == "review_pr":
            assert payload["pr_id"] == self.task["pr"]["id"], "wrong reviewed PR"
            assert payload["verdict"] in ("approve", "request_changes"), "bad verdict"
            self.verdict = payload["verdict"]
            result = {"status": "ok"}
        elif name == "comment":
            assert payload["target"] == "pr:%d" % self.task["pr"]["id"], "wrong comment target"
            self.comments.append(payload["body"])
            result = {"status": "ok"}
        elif name == "create_issue":
            assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", payload["request_id"])
            self.issues.append(payload)
            result = {"id": 50 + len(self.issues)}
        return 200, result, None


class OfflineSmokeTests(unittest.TestCase):
    def run_agent(self, platform, expected_outcome, expect_success=True):
        with tempfile.TemporaryDirectory(prefix="harness-test-") as temp:
            directory = Path(temp)
            workspace = directory / "work"
            workspace.mkdir()
            for name, contents in MAIN_FILES.items():
                (workspace / name).write_text(contents, encoding="utf-8")
            task_path = directory / "task.json"
            task_path.write_text(json.dumps(platform.task), encoding="utf-8")
            trace_path = directory / "trace.jsonl"
            env = dict(os.environ, TASK_FILE=str(task_path), WORKSPACE=str(workspace),
                       TRACE_PATH=str(trace_path), TOOLS_URL=platform.url, TOOLS_TOKEN=TOOL_KEY,
                       MODEL_BASE_URL=platform.url + "/v1", MODEL_API_KEY=MODEL_KEY,
                       MODEL_NAME=MODEL, AGENT_ID="student-group-22", TURN_INDEX="3",
                       PYTHONDONTWRITEBYTECODE="1")
            completed = subprocess.run([sys.executable, "-m", "harness"], cwd=str(ROOT),
                                       env=env, capture_output=True, text=True, timeout=30)
            diagnostic = completed.stdout + completed.stderr
            if expect_success:
                self.assertEqual(completed.returncode, 0, diagnostic)
            else:
                self.assertNotEqual(completed.returncode, 0, diagnostic)
            self.assertEqual(platform.violations, [], diagnostic)
            raw_trace = trace_path.read_text(encoding="utf-8")
            self.assertTrue(raw_trace.endswith("\n"))
            for secret in (TOOL_KEY, MODEL_KEY):
                self.assertNotIn(secret, raw_trace + diagnostic)
            records = [json.loads(line) for line in raw_trace.splitlines()]
            self.check_trace(records, platform, expected_outcome, completed.returncode)
            self.assertEqual((workspace / "calc.py").read_text(), BAD_CODE,
                             "agent must leave read-only main checkout unchanged")
            return records

    def check_trace(self, records, platform, outcome, exit_code):
        self.assertEqual(records[0]["type"], "turn_start")
        self.assertEqual(records[0]["role"], platform.task["role"])
        self.assertEqual(records[-1]["type"], "turn_end")
        self.assertEqual(records[-1]["outcome"], outcome)
        self.assertEqual(records[-1]["exit_code"], exit_code)
        for kind in ("turn_start", "turn_end"):
            self.assertEqual(sum(r["type"] == kind for r in records), 1)
        for record in records:
            self.assertEqual(record["v"], 2)
            self.assertEqual(record["turn"], 3)
            self.assertEqual(record["agent"], "student-group-22")
            self.assertRegex(record["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
            if record["type"] in ("tool_call", "llm_call"):
                self.assertIsInstance(record["latency_ms"], int)
            if record["type"] == "tool_call":
                self.assertIn(record["tool"], FIELDS)
                self.assertIsInstance(record["args"], dict)
                self.assertIsInstance(record["ok"], bool)
                self.assertIsInstance(record["result_summary"], str)
            elif record["type"] == "llm_call":
                self.assertEqual(record["model"], MODEL)
                for field in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                    self.assertIsInstance(record[field], int)
                self.assertRegex(record["gateway_call_id"], r"^fake-call-\d+$")
        llm_records = [r for r in records if r["type"] == "llm_call"]
        self.assertGreaterEqual(len(llm_records), 1)
        self.assertEqual(len(llm_records), len(platform.model_requests))
        self.assertEqual(sum(r["type"] == "tool_call" for r in records), len(platform.requests))

    def test_implement_publishes_actual_changes_and_handles_claim_conflict(self):
        task = assignment("implement")
        script = [action("read_file", path="calc.py"),
                  action("write_file", path="calc.py", contents=GOOD_CODE),
                  action("open_pr", branch=task["publish_branch"], title="Fix addition",
                         body="add(2, 3) now returns 5."), "Done."]
        with FakePlatform(task, script) as platform:
            records = self.run_agent(platform, "pr_opened")
        self.assertEqual(platform.published["calc.py"], GOOD_CODE)
        claims = [r for r in records if r["type"] == "tool_call" and r["tool"] == "claim_issue"]
        self.assertEqual(len(claims), 1)
        self.assertFalse(claims[0]["ok"])

    def test_review_rejects_bad_pr(self):
        script = [action("read_file", path="calc.py"),
                  action("review_pr", pr_id=14, verdict="request_changes",
                         comment="add(2, 3) returns -1; expected 5."), "Done."]
        with FakePlatform(assignment("review"), script) as platform:
            self.run_agent(platform, "review_submitted")
        self.assertEqual(platform.verdict, "request_changes")

    def test_repair_keeps_original_head_changes(self):
        task = assignment("repair")
        task["pr"]["reviews"] = [{"author": "reviewer", "state": "REQUEST_CHANGES",
                                  "commit_id": "2" * 40, "body": "Addition still subtracts."}]
        files = dict(MAIN_FILES, **{"preserved.txt": "Original PR work must survive.\n"})
        script = [action("read_file", path="calc.py"),
                  action("write_file", path="calc.py", contents=GOOD_CODE),
                  action("open_pr", branch=task["publish_branch"], title="Repair addition",
                         body="Preserves original PR changes and fixes arithmetic."), "Done."]
        with FakePlatform(task, script, files=files) as platform:
            self.run_agent(platform, "pr_opened")
        self.assertEqual(platform.published["calc.py"], GOOD_CODE)
        self.assertEqual(platform.published["preserved.txt"], files["preserved.txt"])

    def test_review_approves_correct_pr_head(self):
        files = dict(MAIN_FILES, **{"calc.py": GOOD_CODE})
        script = [action("read_file", path="calc.py"),
                  action("review_pr", pr_id=14, verdict="approve",
                         comment="The PR head returns the documented sum."), "Done."]
        with FakePlatform(assignment("review"), script, files=files) as platform:
            self.run_agent(platform, "review_submitted")
        self.assertEqual(platform.verdict, "approve")

    def test_repair_can_answer_question_with_comment(self):
        task = assignment("repair")
        task["pr"]["body"] = "Question only: what should add(2, 3) return? Answer with a comment."
        script = [action("comment", target="pr:14", body="It should return 5."),
                  action("finish", reason="This assignment only asks a question; its answer comment is confirmed."), "Done."]
        with FakePlatform(task, script) as platform:
            self.run_agent(platform, "no_action")
        self.assertEqual(platform.comments, ["It should return 5."])
        self.assertIsNone(platform.published)

    def test_discovery_creates_evidence_backed_issue(self):
        script = [action("list_issues", state="all"),
                  action("read_file", path="calc.py"),
                  action("create_issue", request_id="addition-counterexample", title="Addition subtracts",
                         body="calc.py add(2,3) returns -1. README requires a sum. Accept when it returns 5."),
                  "Done."]
        with FakePlatform(assignment("discover"), script) as platform:
            self.run_agent(platform, "issues_created")
        self.assertEqual(len(platform.issues), 1)

    def test_budget_exhaustion_stops_without_retrying(self):
        with FakePlatform(assignment("implement"), [],
                          model_failures=[(402, "Model budget exceeded")]) as platform:
            records = self.run_agent(platform, "failed", expect_success=False)
        self.assertEqual(len(platform.model_requests), 1)
        calls = [r for r in records if r["type"] == "llm_call"]
        self.assertEqual(calls[0]["prompt_tokens"], 0)
        self.assertEqual(calls[0]["completion_tokens"], 0)

    def test_model_retry_is_traced_separately(self):
        script = [action("review_pr", pr_id=14, verdict="request_changes",
                         comment="The implementation subtracts instead of adding."), "Done."]
        with FakePlatform(assignment("review"), script,
                          model_failures=[(429, "Temporary rate limit")]) as platform:
            records = self.run_agent(platform, "review_submitted")
        calls = [r for r in records if r["type"] == "llm_call"]
        self.assertEqual(calls[0]["prompt_tokens"], 0)
        self.assertEqual(calls[1]["prompt_tokens"], 30)
        self.assertEqual(calls[1]["cached_tokens"], 5)

    def test_local_verification_uses_staged_pr_snapshot_without_credentials(self):
        task = assignment("repair")
        files = dict(MAIN_FILES, **{"preserved.txt": "PR-only file.\n"})
        verification = (
            "import os\n"
            "from pathlib import Path\n"
            "from calc import add\n"
            "assert add(2, 3) == 5\n"
            "assert Path('preserved.txt').read_text() == 'PR-only file.\\n'\n"
            "assert 'MODEL_API_KEY' not in os.environ\n"
            "assert 'TOOLS_TOKEN' not in os.environ\n"
            "print('snapshot and environment verified')\n"
        )
        script = [action("write_file", path="calc.py", contents=GOOD_CODE),
                  action("run_tests", code=verification),
                  action("open_pr", branch=task["publish_branch"], title="Verified repair",
                         body="Addition verified with preserved PR files."), "Done."]
        with FakePlatform(task, script, files=files) as platform:
            self.run_agent(platform, "pr_opened")
        results = []
        for request in platform.model_requests:
            for message in request["messages"]:
                if message.get("role") == "tool":
                    try:
                        result = json.loads(message.get("content", "null"))
                    except (ValueError, TypeError):
                        continue
                    if isinstance(result, dict) and "exit_code" in result:
                        results.append(result)
        self.assertTrue(results, "local verification result was not fed back to the model")
        self.assertEqual(results[0]["exit_code"], 0, results[0])
        self.assertIn("snapshot and environment verified", results[0]["stdout"])

    def test_model_claiming_success_does_not_count_as_publication(self):
        with FakePlatform(assignment("implement"), ["I fixed it."] * 8) as platform:
            self.run_agent(platform, "failed", expect_success=False)
        self.assertIsNone(platform.published)
        self.assertLessEqual(len(platform.model_requests), 4)

    def test_tool_write_retry_keeps_identical_arguments(self):
        script = [action("review_pr", pr_id=14, verdict="request_changes",
                         comment="Addition subtracts; please fix it."), "Done."]
        with FakePlatform(assignment("review"), script,
                          tool_failures={"review_pr": [(500, "Transient forge error")]}) as platform:
            records = self.run_agent(platform, "review_submitted")
        calls = [(name, args) for name, args in platform.requests if name == "review_pr"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        attempts = [r for r in records if r["type"] == "tool_call" and r["tool"] == "review_pr"]
        self.assertEqual([r["ok"] for r in attempts], [False, True])

    def test_comment_server_error_is_not_blindly_retried(self):
        script = [action("comment", target="pr:14", body="It should return 5."), "Done."]
        with FakePlatform(assignment("repair"), script,
                          tool_failures={"comment": [(500, "Comment may already exist")]}) as platform:
            self.run_agent(platform, "failed", expect_success=False)
        self.assertEqual(sum(name == "comment" for name, _ in platform.requests), 1)

    def test_model_cannot_repeat_comment_after_connection_drops(self):
        comment = action("comment", target="pr:14", body="It should return 5.")
        script = [comment, comment, "Done."]
        with FakePlatform(assignment("repair"), script,
                          tool_failures={"comment": [(0, "Connection lost after write")]}) as platform:
            self.run_agent(platform, "failed", expect_success=False)
        self.assertEqual(sum(name == "comment" for name, _ in platform.requests), 1)

    def test_batch_cannot_publish_before_model_observes_prior_tool_results(self):
        task = assignment("implement")
        script = [[action("write_file", path="calc.py", contents=GOOD_CODE),
                   action("open_pr", branch=task["publish_branch"], title="Unobserved change",
                          body="This publication must wait for tool observations.")],
                  "Done.", "Done.", "Done."]
        with FakePlatform(task, script) as platform:
            self.run_agent(platform, "failed", expect_success=False)
        self.assertIsNone(platform.published)
        self.assertFalse(any(name == "open_pr" for name, _ in platform.requests))
        self.assertEqual(platform.staged["calc.py"], GOOD_CODE)

    def test_deferred_publication_can_be_requested_after_observing_results(self):
        task = assignment("implement")
        publish = action("open_pr", branch=task["publish_branch"], title="Observed change",
                         body="Publication requested again after observing staged write.")
        script = [[action("write_file", path="calc.py", contents=GOOD_CODE), publish],
                  publish, "Done."]
        with FakePlatform(task, script) as platform:
            self.run_agent(platform, "pr_opened")
        self.assertEqual(platform.published["calc.py"], GOOD_CODE)
        self.assertEqual(sum(name == "open_pr" for name, _ in platform.requests), 1)
        self.assertGreaterEqual(len(platform.model_requests), 2)
        observations = [json.loads(message["content"])
                        for message in platform.model_requests[1]["messages"]
                        if message.get("role") == "tool"]
        self.assertTrue(any(result.get("status") == "ok" for result in observations))
        self.assertTrue(any("error" in result for result in observations),
                        "model must see that its first publication request was deferred")


if __name__ == "__main__":
    unittest.main()
