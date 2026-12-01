# Simulator and CLI regression tests. All model endpoints here are local test doubles.
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

from devtools.platform import LocalPlatform, PlatformError, full_glob, validate_tool_messages
from devtools.scenarios import GOOD, MULTIPLY, NAMES, action, get_scenario
from devtools.smoke import check_code, child_process, fresh_output_directory, verify_scenario


ROOT = Path(__file__).resolve().parents[1]


def platform_for(name):
    scenario = get_scenario(name)
    return scenario, LocalPlatform(scenario["task"], scenario["view"], "test-tool-token",
                                   existing_issues=scenario["existing_issues"])


class LocalPlatformTests(unittest.TestCase):
    def assert_status(self, expected, platform, name, args):
        with self.assertRaises(PlatformError) as caught:
            platform.execute(name, args)
        self.assertEqual(caught.exception.status, expected)

    def test_role_target_path_and_exact_field_guards(self):
        _, review = platform_for("reject")
        self.assert_status(403, review, "write_file", {"path": "calc.py", "contents": GOOD})
        self.assert_status(403, review, "review_pr", {"pr_id": 99, "verdict": "approve", "comment": "Wrong target"})
        self.assert_status(400, review, "read_file", {"path": "../secret"})
        self.assert_status(400, review, "read_file", {"path": "calc.py", "extra": True})

    def test_claim_conflict_and_noop_publication(self):
        scenario, platform = platform_for("implement")
        self.assert_status(409, platform, "claim_issue", {"id": 42})
        self.assert_status(403, platform, "claim_issue", {"id": 999})
        args = {"branch": scenario["task"]["publish_branch"], "title": "No change", "body": "None"}
        self.assert_status(409, platform, "open_pr", args)
        self.assert_status(403, platform, "open_pr", dict(args, branch="wrong-branch"))

    def test_repair_uses_pr_head_preserves_files_and_replays_identical_publication(self):
        scenario, platform = platform_for("repair")
        self.assert_status(404, platform, "read_file", {"path": "obsolete.txt"})
        platform.execute("write_file", {"path": "calc.py", "contents": GOOD + MULTIPLY})
        args = {"branch": scenario["task"]["publish_branch"], "title": "Repair", "body": "Retained original PR additions"}
        result = platform.execute("open_pr", args)
        self.assertEqual(platform.execute("open_pr", args), result)
        self.assertIn("original-pr-note.txt", platform.published)
        self.assertNotIn("obsolete.txt", platform.published)
        self.assert_status(409, platform, "open_pr", dict(args, body="Different"))
        self.assert_status(409, platform, "write_file", {"path": "calc.py", "contents": GOOD})

    def test_issue_creation_is_idempotent_and_limited(self):
        _, platform = platform_for("discover")
        args = {"request_id": "add-bug", "title": "Addition bug", "body": "add(2, 3) should return5"}
        result = platform.execute("create_issue", args)
        self.assertEqual(platform.execute("create_issue", args), result)
        self.assertEqual(len(platform.created), 1)
        self.assert_status(409, platform, "create_issue", dict(args, body="Different issue"))
        self.assert_status(403, platform, "create_issue", dict(args, request_id="second-issue"))

    def test_glob_matches_zero_or_more_directories(self):
        self.assertTrue(full_glob("calc.py", "**/*.py"))
        self.assertTrue(full_glob("a/b/calc.py", "**/*.py"))
        self.assertFalse(full_glob("a/calc.py", "*.py"))
        self.assertTrue(full_glob("a/test1.py", "a/test?.py"))
        self.assertFalse(full_glob("README.md", "**/*.py"))

    def test_gateway_requires_exactly_one_result_per_assistant_tool_call(self):
        calls = {"role": "assistant", "tool_calls": [
            {"id": "call_a", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            {"id": "call_b", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}]}
        first = {"role": "tool", "tool_call_id": "call_a", "content": "{}"}
        second = {"role": "tool", "tool_call_id": "call_b", "content": "{}"}
        validate_tool_messages([calls, first, second])
        for invalid in ([calls], [calls, first], [calls, first, first], [first],
                        [calls, first, {"role": "user", "content": "Continue"}, second]):
            with self.subTest(messages=invalid), self.assertRaises(PlatformError) as caught:
                validate_tool_messages(invalid)
            self.assertEqual(caught.exception.status, 400)

    def test_conflict_fixture_requires_new_main_line_and_original_pr_behavior(self):
        scenario, platform = platform_for("repair_conflict")
        self.assertIn("DEFAULT_PRECISION = 6", scenario["main"]["calc.py"])
        self.assertIn("DEFAULT_PRECISION = 2", platform.files["calc.py"])
        platform.execute("write_file", {"path": "calc.py", "contents": "DEFAULT_PRECISION = 6\n\n\n" + GOOD + MULTIPLY})
        platform.execute("open_pr", {"branch": scenario["task"]["publish_branch"], "title": "Resolve conflict",
                                     "body": "Preserve newer main configuration and original PR behavior."})
        with tempfile.TemporaryDirectory() as temp:
            checks = verify_scenario(scenario, platform, Path(temp))
        self.assertTrue(all(item["passed"] for item in checks), checks)

    def test_http_checks_bearer_auth_and_returns_contract_shapes(self):
        _, platform = platform_for("implement")
        with platform:
            def post(token):
                request = urllib.request.Request(platform.url + "/tools/list_files",
                    data=b'{"glob":"**/*"}', headers={"Authorization": "Bearer " + token,
                    "Content-Type": "application/json"})
                return urllib.request.urlopen(request, timeout=5)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                post("wrong-token")
            self.assertEqual(caught.exception.code, 401)
            caught.exception.close()
            with post("test-tool-token") as response:
                self.assertEqual(json.load(response)["paths"], sorted(platform.files))
        self.assertEqual([event["status"] for event in platform.tool_events], [401, 200])
        self.assertNotIn("test-tool-token", json.dumps(platform.tool_events))

    def test_independent_checks_reject_wrong_published_code(self):
        scenario, platform = platform_for("implement")
        platform.execute("write_file", {"path": "calc.py", "contents": "def add(a,b):\n    return a*b\n"})
        platform.execute("open_pr", {"branch": scenario["task"]["publish_branch"], "title": "Wrong fix", "body": "Claims success"})
        with tempfile.TemporaryDirectory() as temp:
            checks = verify_scenario(scenario, platform, Path(temp))
        self.assertFalse(all(item["passed"] for item in checks))

    def test_existing_artifacts_are_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            first = fresh_output_directory(Path(temp) / "smoke")
            (first / "old-trace.txt").write_text("keep this")
            second = fresh_output_directory(Path(temp) / "smoke")
            self.assertNotEqual(first, second)
            self.assertEqual((first / "old-trace.txt").read_text(), "keep this")

    def test_published_code_checks_use_disposable_limited_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "calc.py").write_text(GOOD)
            code = (
                "import os\n"
                "assert 'MODEL_API_KEY' not in os.environ\n"
                "assert 'TOOLS_TOKEN' not in os.environ\n"
                "open('calc.py', 'w').write('modified inside temporary snapshot')\n"
                "with open('large.bin', 'wb') as stream:\n"
                "    stream.write(b'x' * (4 * 1024 * 1024))\n"
            )
            result = check_code(directory, code)
            self.assertNotEqual(result["exit_code"], 0, result)
            self.assertEqual((directory / "calc.py").read_text(), GOOD)
            self.assertFalse((directory / "large.bin").exists())

    def test_harness_output_capture_is_bounded_without_disk_spooling(self):
        code = "import sys; sys.stdout.write('x' * 4000000); sys.stderr.write('y' * 4000000)"
        result = child_process([sys.executable, "-c", code], ROOT,
                               {"PATH": os.defpath}, timeout=5)
        self.assertEqual(result["exit_code"], 0)
        for label in ("stdout", "stderr"):
            self.assertLess(len(result[label]), 129000)
            self.assertIn("truncated", result[label])


class SmokeCliTests(unittest.TestCase):
    def command(self, output, *arguments, **kwargs):
        return subprocess.run([sys.executable, "-m", "devtools.smoke", "--output-dir", str(output)] + list(arguments),
                              cwd=str(ROOT), env=kwargs.get("env"), text=True, capture_output=True, timeout=40)

    def test_default_cli_runs_all_scenarios_without_using_inherited_model_configuration(self):
        env = dict(os.environ, MODEL_BASE_URL="http://127.0.0.1:1/not-a-model",
                   MODEL_API_KEY="inherited-secret-that-must-not-be-used", MODEL_NAME="not-the-scripted-model")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "smoke"
            process = self.command(output, env=env)
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            summary = json.loads((output / "summary.json").read_text())
            self.assertTrue(summary["passed"])
            self.assertFalse(summary["official_smoke_test"])
            self.assertEqual(summary["mode"], "scripted")
            self.assertEqual([item["scenario"] for item in summary["scenarios"]], list(NAMES))
            for name in NAMES:
                directory = output / name
                for filename in ("task.json", "agent.jsonl", "tool_events.json", "model_statuses.json",
                                 "recorded_actions.json", "stdout.txt", "stderr.txt", "result.json"):
                    self.assertTrue((directory / filename).exists(), filename)
                    self.assertNotIn(env["MODEL_API_KEY"], (directory / filename).read_text())

    def test_live_mode_requires_complete_configuration_before_running(self):
        env = {key: value for key, value in os.environ.items()
               if key not in ("MODEL_API_KEY", "MODEL_BASE_URL", "MODEL_NAME")}
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "missing"
            process = self.command(output, "--live-model", env=env)
            self.assertEqual(process.returncode, 2)
            self.assertIn("MODEL_API_KEY", process.stderr)
            self.assertIn("No model calls were made", process.stderr)
            self.assertFalse(output.exists())

    def test_live_mode_uses_external_model_choices_and_detects_a_bad_decision(self):
        # A local external gateway supplies a deliberately WRONG verdict. The CLI
        # must preserve that decision and fail, not substitute its own scripted answer.
        scenario = get_scenario("reject")
        key = "external-mock-key-not-a-real-credential"
        gateway = LocalPlatform(scenario["task"], scenario["view"], "unused",
                                model_name="external-test-model", model_key=key,
                                script=[action("review_pr", pr_id=14, verdict="approve",
                                               comment="Deliberately wrong external-model decision")])
        with gateway, tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "live"
            env = dict(os.environ, MODEL_BASE_URL=gateway.url + "/v1", MODEL_API_KEY=key,
                       MODEL_NAME="external-test-model")
            process = self.command(output, "--live-model", "--scenario", "reject", env=env)
            self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
            summary = json.loads((output / "summary.json").read_text())
            self.assertEqual(summary["mode"], "live-model")
            self.assertFalse(summary["passed"])
            actions = json.loads((output / "reject" / "recorded_actions.json").read_text())
            self.assertEqual(actions["review"]["verdict"], "approve")
            self.assertEqual(len(gateway.model_events), 1)
            self.assertNotIn(key, process.stdout + process.stderr + json.dumps(summary))


if __name__ == "__main__":
    unittest.main()
