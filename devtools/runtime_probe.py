"""Exercise the normal entrypoint with actual /work and /task read-only mounts.

Uses a scripted model and a local simulator, never paid APIs.
"""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

from .platform import LocalPlatform
from .scenarios import get_scenario
from .smoke import check_trace, verify_scenario, write_json


def main():
    checks = {}
    checks["numeric_non_root_user"] = os.getuid() != 0
    checks["home_under_tmp"] = os.environ.get("HOME", "").startswith("/tmp/")
    for directory in ("/work", "/task", "/app"):
        if not Path(directory).is_dir():
            checks[directory + "_readonly"] = False
            continue
        path = Path(directory) / ".runtime-probe-must-not-write"
        try:
            path.write_text("unexpected write")
        except OSError:
            checks[directory + "_readonly"] = True
        else:
            checks[directory + "_readonly"] = False
            path.unlink()
    for directory in ("/tmp", "/trace"):
        path = Path(directory) / ".runtime-probe-writable"
        path.write_text("ok")
        path.unlink()
        checks[directory + "_writable"] = True
    scenario = get_scenario("implement")
    checks["mounted_task_matches_fixture"] = json.loads(Path("/task/task.json").read_text()) == scenario["task"]
    token, model_key = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    with LocalPlatform(scenario["task"], scenario["view"], token,
                       model_name="runtime-probe-scripted", model_key=model_key,
                       script=scenario["script"], existing_issues=scenario["existing_issues"]) as platform:
        env = dict(os.environ, TOOLS_URL=platform.url, TOOLS_TOKEN=token,
                   MODEL_BASE_URL=platform.url + "/v1", MODEL_API_KEY=model_key,
                   MODEL_NAME=platform.model_name, AGENT_ID="local-agent", TURN_INDEX="1")
        # Deliberately rely on the documented default paths in the actual agent.
        for key in ("WORKSPACE", "TASK_FILE", "TRACE_PATH"):
            env.pop(key, None)
        process = subprocess.run([sys.executable, "-m", "harness"], cwd="/app", env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
    checks["entrypoint_exit_zero"] = process.returncode == 0
    trace_errors, _ = check_trace(Path("/trace/agent.jsonl"), scenario, platform, process.returncode)
    checks["default_trace_path_valid"] = not trace_errors
    behavior = verify_scenario(scenario, platform, Path("/trace"))
    checks["published_behavior_correct"] = all(item["passed"] for item in behavior)
    result = {"mode": "scripted-container-contract-probe", "official_smoke_test": False,
              "passed": all(checks.values()), "checks": checks,
              "trace_errors": trace_errors, "behavior_checks": behavior}
    write_json(Path("/trace/runtime-probe.json"), result, (token, model_key))
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
