"""Probe uncertain mutations and hostile model actions without network access."""

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.agent import Agent
from harness.transport import HttpError, Trace


BAD = "def add(a, b):\n    return a - b\n"
GOOD = "def add(a, b):\n    return a + b\n"
README = "add(a, b) must return the sum.\n"


def assignment(role):
    issue = {"id": 42, "title": "Fix addition", "body": "Return a + b."}
    task = {"role": role, "turn": 3, "main_sha": "1" * 40,
            "publish_branch": "group-22/turn-3"}
    if role == "implement":
        task["issue"] = issue
    elif role in {"review", "repair"}:
        task["pr"] = {"id": 14, "title": "Fix addition", "body": "Fix arithmetic.",
                      "head_sha": "2" * 40, "files_changed": ["calc.py"],
                      "reviews": [], "source_issue": issue}
    else:
        task["challenge"] = {"id": 1, "title": "Find bugs", "body": "Match the README.",
                             "remaining_issues": 2, "max_issues_per_agent": 2}
    return task


def model_action(name, args, identifier="call-1"):
    return {"choices": [{"message": {"role": "assistant", "content": None,
             "tool_calls": [{"id": identifier, "type": "function", "function": {
                 "name": name, "arguments": json.dumps(args)}}]}}]}


def final_text():
    return {"choices": [{"message": {"role": "assistant", "content": "Done."}}]}


class RecordingClient:
    """Simulate a server that can apply a write before its response is lost.

    This sits above Client's HTTP/schema boundary; transport tests cover that
    boundary separately. Each raised HttpError represents exhausted HTTP retries.
    """

    def __init__(self):
        self.files = {"calc.py": BAD, "README.md": README}
        self.calls = []
        self.failures = {}
        self.published = None
        self.reviewed = None
        self.comments = []
        self.model_script = []
        self.model_requests = []
        self.claim_error = HttpError(409, "Issue already claimed")
        self.unreadable = set()

    def fail_next(self, name, status=0, apply=False):
        self.failures.setdefault(name, []).append((HttpError(status, "Response uncertain"), apply))

    def tool(self, name, args):
        self.calls.append((name, copy.deepcopy(args)))
        queued = self.failures.get(name, [])
        failure, apply = queued.pop(0) if queued else (None, False)
        if failure is not None and not apply:
            raise failure
        if name in {"list_issues", "list_prs"}:
            result = []
        elif name == "list_files":
            result = {"paths": sorted(self.files)}
        elif name == "read_file":
            if args["path"] not in self.files:
                raise HttpError(404, "Missing file")
            if args["path"] in self.unreadable:
                raise HttpError(400, "Only UTF-8 text files can be read")
            result = {"contents": self.files[args["path"]]}
        elif name == "claim_issue":
            raise self.claim_error
        elif name == "write_file":
            self.files[args["path"]] = args["contents"]
            result = {"status": "ok"}
        elif name == "open_pr":
            if self.published is not None and self.published != args:
                raise AssertionError("Agent changed an uncertain publication payload")
            self.published = copy.deepcopy(args)
            result = {"pr_id": 101}
        elif name == "review_pr":
            if self.reviewed is not None and self.reviewed != args:
                raise AssertionError("Agent changed an uncertain review payload")
            self.reviewed = copy.deepcopy(args)
            result = {"status": "ok"}
        elif name == "comment":
            self.comments.append(copy.deepcopy(args))
            result = {"status": "ok"}
        elif name == "create_issue":
            result = {"id": 51}
        else:
            raise AssertionError("Unexpected remote tool " + name)
        if failure is not None:
            raise failure
        return result

    def model(self, messages, schemas):
        self.model_requests.append(copy.deepcopy(messages))
        result = self.model_script.pop(0) if self.model_script else final_text()
        if isinstance(result, Exception):
            raise result
        return result

    def count(self, name):
        return sum(call[0] == name for call in self.calls)


class AgentAdversarialTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agent-ledger-test-")
        self.addCleanup(self.directory.cleanup)
        self.workspace = Path(self.directory.name) / "work"
        self.workspace.mkdir()
        (self.workspace / "calc.py").write_text(BAD, encoding="utf-8")
        self.trace = Trace(Path(self.directory.name) / "trace.jsonl", 3, "group-22",
                           ["secret-must-not-reach-context"])

    def agent(self, role="implement"):
        client = RecordingClient()
        agent = Agent(assignment(role), client, self.trace, self.workspace,
                      time.monotonic() + 540)
        return agent, client

    @staticmethod
    def publication(agent):
        return {"branch": agent.task["publish_branch"], "title": "Fix addition",
                "body": "Addition now returns the sum."}

    def test_uncertain_publication_freezes_arguments_and_edits_until_identical_confirmation(self):
        agent, client = self.agent()
        publication = self.publication(agent)
        client.fail_next("open_pr", status=0, apply=True)
        with self.assertRaises(HttpError):
            agent.tool("open_pr", publication)
        self.assertFalse(agent.published)
        self.assertEqual(agent.outcome(), "no_action")
        for changed in (dict(publication, title="Reworded title"), dict(publication, body="Reworded body")):
            with self.assertRaises(ValueError):
                agent.tool("open_pr", changed)
        with self.assertRaises(ValueError):
            agent.tool("write_file", {"path": "calc.py", "contents": GOOD})
        self.assertEqual(client.count("open_pr"), 1)
        self.assertEqual(client.count("write_file"), 0)
        confirmed = agent.tool("open_pr", publication)
        self.assertEqual(confirmed, {"pr_id": 101})
        self.assertEqual(agent.outcome(), "pr_opened")
        self.assertEqual(agent.tool("open_pr", dict(publication)), confirmed)
        self.assertEqual(client.count("open_pr"), 2)
        with self.assertRaises(ValueError):
            agent.tool("write_file", {"path": "calc.py", "contents": GOOD})

    def test_uncertain_review_cannot_flip_verdict_or_reword_comment(self):
        for status in (0, 200, 500):
            with self.subTest(status=status):
                agent, client = self.agent("review")
                original = {"pr_id": 14, "verdict": "request_changes", "comment": "Addition subtracts."}
                client.fail_next("review_pr", status=status, apply=True)
                with self.assertRaises(HttpError):
                    agent.tool("review_pr", original)
                for changed in (dict(original, verdict="approve"), dict(original, comment="Changed explanation")):
                    with self.assertRaises(ValueError):
                        agent.tool("review_pr", changed)
                self.assertEqual(client.count("review_pr"), 1)
                agent.tool("review_pr", original)
                self.assertEqual(agent.outcome(), "review_submitted")
                self.assertEqual(client.count("review_pr"), 2)

    def test_uncertain_comment_blocks_identical_and_reworded_duplicates(self):
        agent, client = self.agent("repair")
        original = {"target": "pr:14", "body": "The answer is 5."}
        client.fail_next("comment", status=500, apply=True)
        with self.assertRaises(HttpError):
            agent.tool("comment", original)
        for candidate in (original, dict(original, body="Five is the answer.")):
            with self.assertRaises(ValueError):
                agent.tool("comment", candidate)
        self.assertEqual(client.comments, [original])
        self.assertEqual(client.count("comment"), 1)
        self.assertEqual(agent.comments, 0)

    def test_confirmed_identical_comment_is_reused_without_reposting(self):
        agent, client = self.agent("repair")
        args = {"target": "pr:14", "body": "The answer is 5."}
        first = agent.tool("comment", args)
        self.assertEqual(agent.tool("comment", dict(args)), first)
        self.assertEqual(client.comments, [args])
        self.assertEqual(agent.comments, 1)
        self.assertEqual(client.count("comment"), 1)

    def test_pending_write_prevents_publication_until_identical_write_is_confirmed(self):
        agent, client = self.agent()
        agent.tool("read_file", {"path": "calc.py"})
        client.fail_next("write_file", status=200, apply=True)
        write = {"path": "calc.py", "contents": GOOD}
        with self.assertRaises(HttpError):
            agent.tool("write_file", write)
        self.assertEqual(client.files["calc.py"], GOOD)
        with self.assertRaises(ValueError):
            agent.tool("open_pr", self.publication(agent))
        with self.assertRaises(ValueError):
            agent.tool("write_file", dict(write, contents="Different proposal"))
        self.assertEqual(client.count("open_pr"), 0)
        agent.tool("write_file", write)
        self.assertEqual(agent.file_cache["calc.py"], GOOD)
        self.assertFalse(agent.pending_actions)
        agent.tool("open_pr", self.publication(agent))
        self.assertEqual(agent.outcome(), "pr_opened")

    def test_pending_write_cannot_generate_test_evidence_from_stale_cached_contents(self):
        agent, client = self.agent("repair")
        agent.tool("read_file", {"path": "calc.py"})
        client.fail_next("write_file", status=0, apply=True)
        with self.assertRaises(HttpError):
            agent.tool("write_file", {"path": "calc.py", "contents": GOOD})
        self.assertEqual(client.files["calc.py"], GOOD)
        # A re-read must consult the server after an uncertain write, rather
        # than present the pre-write cached file as current evidence.
        self.assertEqual(agent.tool("read_file", {"path": "calc.py"})["contents"], GOOD)
        with patch("harness.agent.verify_snapshot") as verify:
            with self.assertRaises(ValueError):
                agent.tool("run_tests", {"code": "assert addition_is_correct"})
        verify.assert_not_called()

    def test_confirmed_writes_update_cached_pr_snapshot_and_new_file_list(self):
        agent, client = self.agent("repair")
        client.files["preserved.txt"] = "Original PR contribution.\n"
        agent.tool("list_files", {"glob": "**/*"})
        agent.tool("read_file", {"path": "calc.py"})
        agent.tool("write_file", {"path": "calc.py", "contents": GOOD})
        agent.tool("write_file", {"path": "test_added.py", "contents": "assert 2 + 3 == 5\n"})
        expected = dict(client.files)
        reads_before = client.count("read_file")
        observed = {}

        def verify(snapshot, code, deadline):
            observed.update(snapshot)
            self.assertEqual(code, "assert something")
            return {"exit_code": 0, "stdout": "Verified", "stderr": ""}

        with patch("harness.agent.verify_snapshot", side_effect=verify):
            result = agent.tool("run_tests", {"code": "assert something"})
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(observed, expected)
        # Only the README and preserved PR file needed remote reads; staged files were cached.
        self.assertEqual(client.count("read_file") - reads_before, 2)
        self.assertEqual(agent.tool("read_main_file", {"path": "calc.py"})["contents"], BAD)
        self.assertEqual(agent.tool("read_file", {"path": "calc.py"})["contents"], GOOD)

    def test_model_tool_schemas_omit_additional_properties_but_arguments_stay_exact(self):
        # Some Gemini backends behind LiteLLM reject additionalProperties in tool
        # schemas. Exact fields are enforced locally instead.
        from harness.agent import LOCAL, TOOLS
        for schema in list(TOOLS.values()) + list(LOCAL.values()):
            self.assertNotIn("additionalProperties", json.dumps(schema))
        agent, client = self.agent()
        for args in ({"path": "calc.py", "contents": GOOD, "extra": "x"}, {"path": "calc.py"}):
            with self.assertRaises(ValueError):
                agent.tool("write_file", args)
        self.assertEqual(client.calls, [])

    def test_forbidden_roles_targets_and_paths_never_reach_remote_client(self):
        agent, client = self.agent("review")
        with self.assertRaises(ValueError):
            agent.tool("write_file", {"path": "calc.py", "contents": GOOD})
        with self.assertRaises(ValueError):
            agent.tool("review_pr", {"pr_id": 15, "verdict": "approve", "comment": "Wrong target"})
        with self.assertRaises(ValueError):
            agent.tool("review_pr", {"pr_id": True, "verdict": "approve", "comment": "Wrong type"})
        for path in ("../escape.py", "/absolute.py", "a//b", "a/./b", ".git/config", "a\\b", "a?.py", "a\x00b"):
            with self.subTest(path=repr(path)):
                with self.assertRaises(ValueError):
                    agent.tool("read_file", {"path": path})
        self.assertEqual(client.calls, [])
        repair, repair_client = self.agent("repair")
        with self.assertRaises(ValueError):
            repair.tool("comment", {"target": "pr:15", "body": "Wrong target"})
        self.assertEqual(repair_client.calls, [])

    def test_main_read_cannot_follow_symlink_outside_checkout(self):
        outside = Path(self.directory.name) / "outside.py"
        outside.write_text("private contents", encoding="utf-8")
        (self.workspace / "linked.py").symlink_to(outside)
        agent, client = self.agent("repair")
        with self.assertRaises(ValueError):
            agent.tool("read_main_file", {"path": "linked.py"})
        self.assertEqual(client.calls, [])

    def test_malformed_model_envelope_gets_two_clean_corrections_then_can_succeed(self):
        agent, client = self.agent("review")
        client.model_script = [
            HttpError(200, "raw invalid secret-must-not-reach-context"),
            HttpError(200, "duplicate tool ID from rejected response"),
            model_action("review_pr", {"pr_id": 14, "verdict": "request_changes", "comment": "Addition subtracts."}),
        ]
        self.assertEqual(agent.run(), "review_submitted")
        self.assertEqual(len(client.model_requests), 3)
        for request in client.model_requests:
            self.assertTrue(all(message["role"] in {"system", "user"} for message in request))
            rendered = json.dumps(request)
            self.assertNotIn("raw invalid", rendered)
            self.assertNotIn("secret-must-not-reach-context", rendered)
            self.assertNotIn("duplicate tool ID from rejected response", rendered)
        self.assertEqual(client.count("review_pr"), 1)

    def test_malformed_model_correction_attempts_are_bounded(self):
        agent, client = self.agent("review")
        client.model_script = [HttpError(200, "Invalid assistant envelope")] * 5
        with self.assertRaises(HttpError):
            agent.run()
        self.assertEqual(len(client.model_requests), 3)
        self.assertEqual(client.count("review_pr"), 0)

    def test_question_finish_requires_confirmed_comment(self):
        agent, client = self.agent("repair")
        agent.task["pr"]["body"] = "Question only: what should add(2, 3) return?"
        with self.assertRaises(ValueError):
            agent.tool("finish", {"reason": "Question only."})
        agent.tool("comment", {"target": "pr:14", "body": "It should return 5."})
        result = agent.tool("finish", {"reason": "The question-only assignment has been answered."})
        self.assertEqual(result["outcome"], "no_action")
        self.assertTrue(agent.finished)
        self.assertEqual(client.count("open_pr"), 0)

    def test_finish_cannot_discard_staged_changes_or_uncertain_mutations(self):
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                agent, client = self.agent("repair")
                agent.tool("comment", {"target": "pr:14", "body": "The answer is 5."})
                if uncertain:
                    client.fail_next("write_file", status=500, apply=True)
                    with self.assertRaises(HttpError):
                        agent.tool("write_file", {"path": "calc.py", "contents": GOOD})
                else:
                    agent.tool("write_file", {"path": "calc.py", "contents": GOOD})
                with self.assertRaises(ValueError):
                    agent.tool("finish", {"reason": "Pretend this was question-only."})
                self.assertFalse(agent.finished)

    def test_comment_and_final_text_end_as_no_action_after_publication_nudges(self):
        # The server's records decide completion (Contract rule 1). A confirmed
        # comment with nothing staged ends cleanly as no_action instead of
        # turning a possibly answered question into a crashed turn.
        agent, client = self.agent("repair")
        client.model_script = [
            model_action("comment", {"target": "pr:14", "body": "I will fix the arithmetic."}),
            final_text(), final_text(), final_text(),
        ]
        self.assertEqual(agent.run(), "no_action")
        self.assertEqual(len(client.model_requests), 4)  # two publication nudges were sent
        self.assertEqual(agent.comments, 1)
        self.assertEqual(client.count("open_pr"), 0)

    def test_repair_with_staged_edits_and_no_publication_still_fails(self):
        agent, client = self.agent("repair")
        client.model_script = [
            model_action("comment", {"target": "pr:14", "body": "Fixing."}),
            model_action("write_file", {"path": "calc.py", "contents": GOOD}),
            final_text(), final_text(), final_text(),
        ]
        with self.assertRaises(RuntimeError):
            agent.run()
        self.assertEqual(client.count("open_pr"), 0)

    def test_claim_conflict_is_expected_whatever_its_wording(self):
        # TOOLS.md specifies the 409 status for an existing claim, not its text.
        for text in ("Issue already claimed", "Conflict", "Issue 42 is already assigned", ""):
            with self.subTest(text=text):
                agent, client = self.agent()
                client.claim_error = HttpError(409, text)
                client.model_script = [model_action("write_file", {"path": "calc.py", "contents": GOOD}),
                                       model_action("open_pr", self.publication(agent), "call-2")]
                self.assertEqual(agent.run(), "pr_opened")
                self.assertEqual(client.count("claim_issue"), 1)

    def test_other_claim_failures_do_not_prevent_the_turn(self):
        for status in (403, 404, 500):
            with self.subTest(status=status):
                agent, client = self.agent()
                client.claim_error = HttpError(status, "Unexpected claim response")
                client.model_script = [model_action("write_file", {"path": "calc.py", "contents": GOOD}),
                                       model_action("open_pr", self.publication(agent), "call-2")]
                self.assertEqual(agent.run(), "pr_opened")

    def test_unreadable_or_failed_context_reads_do_not_abort_before_the_model(self):
        agent, client = self.agent("review")
        client.files["assets/logo.png"] = "binary placeholder"
        client.unreadable = {"assets/logo.png"}
        client.fail_next("list_prs", status=500)
        client.model_script = [model_action("review_pr", {"pr_id": 14, "verdict": "request_changes",
                                                          "comment": "Addition subtracts."})]
        self.assertEqual(agent.run(), "review_submitted")
        context = json.loads(client.model_requests[0][1]["content"])["initial_tool_results"]
        self.assertIn("error", context["prefetched_files"]["assets/logo.png"])
        self.assertIn("error", context["list_prs"])
        self.assertEqual(context["prefetched_files"]["calc.py"]["contents"], BAD)

    def test_undecodable_main_file_does_not_abort_repair_context(self):
        (self.workspace / "calc.py").write_bytes(b"\xff\xfe not utf-8")
        agent, client = self.agent("repair")
        client.model_script = [model_action("write_file", {"path": "calc.py", "contents": GOOD}),
                               model_action("open_pr", self.publication(agent), "call-2")]
        self.assertEqual(agent.run(), "pr_opened")
        context = json.loads(client.model_requests[0][1]["content"])["initial_tool_results"]
        self.assertIn("error", context["main_files_for_repair_comparison"]["calc.py"])

    def test_read_only_409_ends_the_turn_whatever_its_wording(self):
        # TOOLS.md: for read-only tools, a changed assigned revision is the only
        # documented 409. End the turn instead of spending model calls.
        for name in ("list_issues", "list_prs", "list_files", "read_file"):
            with self.subTest(tool=name):
                agent, client = self.agent("review")
                client.failures[name] = [(HttpError(409, "Assigned commit is no longer current"), False)]
                with self.assertRaisesRegex(RuntimeError, "revision changed"):
                    agent.run()
                self.assertEqual(client.model_requests, [])

    def test_claim_409_is_not_mistaken_for_a_changed_revision(self):
        agent, client = self.agent()
        client.claim_error = HttpError(409, "Assigned commit is no longer current")
        client.model_script = [model_action("write_file", {"path": "calc.py", "contents": GOOD}),
                               model_action("open_pr", self.publication(agent), "call-2")]
        self.assertEqual(agent.run(), "pr_opened")

    def test_expired_token_during_context_reads_still_ends_the_turn(self):
        agent, client = self.agent("review")
        client.fail_next("list_prs", status=401)
        with self.assertRaisesRegex(RuntimeError, "authentication failed"):
            agent.run()
        self.assertEqual(client.model_requests, [])

    def test_expired_platform_token_ends_turn_without_wasting_model_calls(self):
        agent, client = self.agent()
        client.fail_next("list_issues", status=401)
        with self.assertRaisesRegex(RuntimeError, "authentication failed"):
            agent.run()
        self.assertEqual(client.count("list_issues"), 1)
        self.assertEqual(client.model_requests, [])

    def test_repair_prompt_distinguishes_new_main_pr_head_and_stale_reviews(self):
        agent, client = self.agent("repair")
        client.files["calc.py"] = GOOD
        current = {"state": "REQUEST_CHANGES", "commit_id": "2" * 40, "body": "Current feedback"}
        agent.task["pr"]["reviews"] = [current, {"state": "REQUEST_CHANGES", "commit_id": "0" * 40, "body": "Stale feedback"}]
        client.model_script = [model_action("open_pr", self.publication(agent))]
        self.assertEqual(agent.run(), "pr_opened")
        context = json.loads(client.model_requests[0][1]["content"])["initial_tool_results"]
        self.assertEqual(context["prefetched_files"]["calc.py"]["contents"], GOOD)
        self.assertEqual(context["main_files_for_repair_comparison"]["calc.py"]["contents"], BAD)
        self.assertEqual(context["current_head_reviews"], [current])


if __name__ == "__main__":
    unittest.main()
