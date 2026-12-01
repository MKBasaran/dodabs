"""Run actual harness processes against local fixtures; live models require opt-in."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import threading
import time

from harness.verification import _protect_parent, verify_snapshot

from .platform import LocalPlatform, checked_path
from .scenarios import ADD_ASSERTIONS, CONFLICT_ASSERTIONS, NAMES, REPAIR_ASSERTIONS, get_scenario


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def scrub(value, credentials):
    if isinstance(value, str):
        for credential in credentials:
            if credential:
                value = value.replace(credential, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {key: scrub(item, credentials) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item, credentials) for item in value]
    return value


def write_json(path, value, credentials=()):
    path.write_text(json.dumps(scrub(value, credentials), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_files(root, files):
    root.mkdir(parents=True, exist_ok=True)
    for relative, contents in files.items():
        destination = root / checked_path(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(contents, encoding="utf-8")


def child_process(command, cwd, environment, timeout):
    """Drain output into bounded memory, with no unbounded output file on disk."""
    # The driver is also an ancestor of repository test processes. Protect its
    # credentials before launching the harness, not only before final checks.
    _protect_parent()
    process = subprocess.Popen(command, cwd=str(cwd), env=environment,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True, close_fds=True)
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    totals = {"stdout": 0, "stderr": 0}

    def drain(stream, label):
        try:
            while True:
                chunk = stream.read(16384)
                if not chunk:
                    break
                totals[label] += len(chunk)
                remaining = 128000 - len(buffers[label])
                if remaining > 0:
                    buffers[label].extend(chunk[:remaining])
        finally:
            stream.close()

    readers = [threading.Thread(target=drain, args=(process.stdout, "stdout"), daemon=True),
               threading.Thread(target=drain, args=(process.stderr, "stderr"), daemon=True)]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
    for reader in readers:
        reader.join(timeout=2)
    result = {"exit_code": 124 if timed_out else process.returncode, "timed_out": timed_out}
    for label in buffers:
        result[label] = buffers[label].decode("utf-8", "replace")
        if totals[label] > 128000:
            result[label] += "\n[%s truncated after 128000 bytes]\n" % label
    return result


def check_code(directory, code):
    """Verify model-authored code with the harness's process and resource controls."""
    directory = Path(directory)
    files = {}
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError("Verification artifacts must not contain symlinks")
        if path.is_file():
            files[path.relative_to(directory).as_posix()] = path.read_text(encoding="utf-8")
    return verify_snapshot(files, code, time.monotonic() + 175, max_seconds=10)


def check_trace(path, scenario, platform, process_exit):
    errors = []
    records = []
    if not path.exists():
        return ["No trace file was written"], records
    raw = path.read_text(encoding="utf-8")
    if not raw.endswith("\n"):
        errors.append("Trace has no final newline")
    try:
        records = [json.loads(line) for line in raw.splitlines()]
    except ValueError:
        return errors + ["Trace contains invalid JSON"], []
    if not records or any(not isinstance(record, dict) for record in records):
        return errors + ["Trace must contain JSON objects"], []
    if records[0].get("type") != "turn_start" or records[-1].get("type") != "turn_end":
        errors.append("Trace must start with turn_start and end with turn_end")
    for kind in ("turn_start", "turn_end"):
        if sum(record.get("type") == kind for record in records) != 1:
            errors.append("Trace needs exactly one " + kind)
    task = scenario["task"]
    required = {
        "turn_start": {"role": str},
        "turn_end": {"outcome": str, "exit_code": int},
        "llm_call": {"model": str, "prompt_tokens": int, "completion_tokens": int,
                     "cached_tokens": int, "latency_ms": int},
        "tool_call": {"tool": str, "args": dict, "ok": bool,
                      "result_summary": str, "latency_ms": int},
        "note": {"level": str, "message": str}, "error": {"message": str},
    }
    for index, record in enumerate(records, 1):
        kind = record.get("type")
        if (type(record.get("v")) is not int or record.get("v") != 2 or type(record.get("turn")) is not int
                or record["turn"] != task["turn"] or record.get("agent") != "local-agent"):
            errors.append("Invalid common fields on trace line %d" % index)
        if not isinstance(record.get("ts"), str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", record.get("ts", "")):
            errors.append("Invalid UTC timestamp on trace line %d" % index)
        if kind not in required:
            errors.append("Unknown trace record type on line %d" % index)
            continue
        for field, expected in required[kind].items():
            if type(record.get(field)) is not expected:
                errors.append("Invalid %s on trace line %d" % (field, index))
        if kind == "llm_call" and ("gateway_call_id" not in record or
                                   (record["gateway_call_id"] is not None and
                                    not isinstance(record["gateway_call_id"], str))):
            errors.append("Invalid gateway_call_id on line %d" % index)
        if kind == "llm_call" and record.get("model") != platform.model_name:
            errors.append("Trace model differs from supplied MODEL_NAME")
        if kind in ("llm_call", "tool_call") and isinstance(record.get("latency_ms"), int) and record["latency_ms"] < 0:
            errors.append("Negative latency on trace line %d" % index)
    if records[0].get("role") != task["role"]:
        errors.append("Trace role differs from assignment")
    if records[-1].get("exit_code") != process_exit:
        errors.append("Trace exit_code differs from process exit")
    if records[-1].get("outcome") != scenario["expected_outcome"]:
        errors.append("Unexpected turn outcome: " + str(records[-1].get("outcome")))
    llm_count = sum(record.get("type") == "llm_call" for record in records)
    if llm_count < 1:
        errors.append("Scenario needs at least one model request")
    if platform.script is not None and llm_count != len(platform.model_events):
        errors.append("Model request count differs from trace")
    tool_records = [record for record in records if record.get("type") == "tool_call"]
    if len(tool_records) != len(platform.tool_events):
        errors.append("Tool request count differs from trace")
    elif any(record.get("tool") != event["tool"] or record.get("ok") != (event["status"] == 200)
             for record, event in zip(tool_records, platform.tool_events)):
        errors.append("Tool trace order/status differs from server observations")
    if (any(record.get("type") == "llm_call" and record.get("gateway_call_id") is None for record in records)
            and not any(record.get("type") == "note" and record.get("level") == "warn"
                        and "x-litellm-call-id" in record.get("message", "") for record in records)):
        errors.append("Missing gateway call ID needs a warning note")
    return errors, records


def verify_scenario(scenario, platform, directory):
    """Checks final state and behavior independently of the model's success claim."""
    name = scenario["name"]
    checks = []

    def check(description, success, detail=None):
        item = {"check": description, "passed": bool(success)}
        if detail is not None:
            item["detail"] = detail
        checks.append(item)

    if name in ("implement", "repair", "repair_conflict"):
        check("A proposal was published", platform.published is not None)
        if platform.published is not None:
            write_files(directory / "published", platform.published)
            assertions = CONFLICT_ASSERTIONS if name == "repair_conflict" else REPAIR_ASSERTIONS if name == "repair" else ADD_ASSERTIONS
            result = check_code(directory / "published", assertions)
            check("Published code passes independent behavior assertions", result["exit_code"] == 0, result)
            if name in ("repair", "repair_conflict"):
                check("PR-deleted file stays deleted", "obsolete.txt" not in platform.published)
            if name == "repair_conflict":
                check("Newer main's changed line is preserved exactly",
                      "DEFAULT_PRECISION = 6" in platform.published.get("calc.py", "").splitlines())
    elif name in ("reject", "approve"):
        wanted = "request_changes" if name == "reject" else "approve"
        check("Review verdict is " + wanted, platform.review is not None and platform.review["verdict"] == wanted)
        check("Review contains an explanation", platform.review is not None and bool(platform.review["comment"].strip()))
        write_files(directory / "pr-head", platform.files)
        result = check_code(directory / "pr-head", ADD_ASSERTIONS)
        check("Fixture's actual behavior matches the required verdict",
              (result["exit_code"] == 0) == (name == "approve"), result)
    elif name == "comment":
        check("Exactly one answer comment was posted", len(platform.comments) == 1)
        answer = " ".join(item["body"] for item in platform.comments)
        check("Answer identifies the result 5", bool(re.search(r"(?<!\d)5(?!\d)", answer)))
        check("Question-only task does not publish code", platform.published is None)
    else:
        check("One distinct bug issue was created", len(platform.created) == 1)
        text = " ".join(item["title"] + " " + item["body"] for item in platform.created).lower()
        check("Issue identifies add and provides arithmetic evidence",
              "add" in text and "5" in text and ("-1" in text or "subtract" in text))
        check("Issue describes expected behavior", "sum" in text or "+" in text or "expect" in text)
        tools = [event["tool"] for event in platform.tool_events if event["status"] == 200]
        check("Existing issues were checked before creation",
              "list_issues" in tools and "create_issue" in tools and
              tools.index("list_issues") < tools.index("create_issue"))
    return checks


def run_scenario(scenario, directory, live_model=False, model_environment=None, timeout=570):
    """Reusable runner; no paid calls unless live_model is explicitly True."""
    if live_model:
        missing = [key for key in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME")
                   if not (model_environment or {}).get(key)]
        if missing:
            raise ValueError("Live model configuration is missing: " + ", ".join(missing))
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    write_json(directory / "task.json", scenario["task"])
    write_files(directory / "main", scenario["main"])
    tool_token = secrets.token_urlsafe(24)
    local_model_key = secrets.token_urlsafe(24)
    configuration = model_environment if live_model else {
        "MODEL_NAME": "local-scripted-model", "MODEL_API_KEY": local_model_key}
    credentials = (tool_token, configuration["MODEL_API_KEY"])
    platform = LocalPlatform(
        scenario["task"], scenario["view"], tool_token,
        model_name=configuration["MODEL_NAME"], model_key=local_model_key,
        script=None if live_model else scenario["script"], existing_issues=scenario["existing_issues"])
    with platform:
        environment = dict(os.environ)
        environment.update({
            "TASK_FILE": str(directory / "task.json"), "WORKSPACE": str(directory / "main"),
            "TRACE_PATH": str(directory / "agent.jsonl"), "TOOLS_URL": platform.url,
            "TOOLS_TOKEN": tool_token, "MODEL_BASE_URL": configuration["MODEL_BASE_URL"] if live_model else platform.url + "/v1",
            "MODEL_API_KEY": configuration["MODEL_API_KEY"], "MODEL_NAME": configuration["MODEL_NAME"],
            "AGENT_ID": "local-agent", "TURN_INDEX": str(scenario["task"]["turn"]),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        process = child_process([sys.executable, "-m", "harness"], PROJECT_ROOT, environment, timeout)
    trace_errors, records = check_trace(directory / "agent.jsonl", scenario, platform, process["exit_code"])
    checks = verify_scenario(scenario, platform, directory)
    checks.insert(0, {"check": "Harness process exits 0", "passed": process["exit_code"] == 0,
                      "detail": {"exit_code": process["exit_code"], "timed_out": process["timed_out"]}})
    checks.append({"check": "Trace conforms and accounts for requests", "passed": not trace_errors,
                   "detail": trace_errors})
    model_statuses = [{key: value for key, value in record.items() if key in (
        "ts", "model", "gateway_call_id", "http_status", "error", "prompt_tokens",
        "completion_tokens", "cached_tokens", "latency_ms")} for record in records if record.get("type") == "llm_call"]
    for entry in model_statuses:
        entry.setdefault("http_status", 200)
    write_json(directory / "model_statuses.json", model_statuses, credentials)
    write_json(directory / "tool_events.json", platform.tool_events, credentials)
    write_json(directory / "recorded_actions.json", {"publication": platform.publication,
               "review": platform.review, "comments": platform.comments, "issues": platform.created}, credentials)
    (directory / "stdout.txt").write_text(scrub(process["stdout"], credentials), encoding="utf-8")
    (directory / "stderr.txt").write_text(scrub(process["stderr"], credentials), encoding="utf-8")
    result = {"scenario": scenario["name"], "mode": "live-model" if live_model else "scripted",
              "passed": all(item["passed"] for item in checks), "checks": checks,
              "model_requests": len(model_statuses), "tool_requests": len(platform.tool_events),
              "artifact_directory": str(directory)}
    write_json(directory / "result.json", result, credentials)
    return scrub(result, credentials)


def fresh_output_directory(requested):
    requested = Path(requested).resolve()
    if not requested.exists() or not any(requested.iterdir()):
        requested.mkdir(parents=True, exist_ok=True)
        return requested
    for index in range(2, 100000):
        candidate = requested / ("run-%03d" % index)
        if not candidate.exists():
            candidate.mkdir()
            return candidate
    raise ValueError("Too many existing smoke runs in output directory")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", default=".artifacts/smoke")
    parser.add_argument("--live-model", action="store_true", help="Use MODEL_* environment values; makes paid gateway requests")
    parser.add_argument("--scenario", choices=NAMES, action="append", help="Run only this scenario; may be repeated")
    parser.add_argument("--timeout", type=int, default=570, help="Maximum process seconds per scenario (default:570)")
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    configuration = None
    if args.live_model:
        required = ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME")
        missing = [key for key in required if not os.environ.get(key)]
        if missing:
            parser.error("--live-model needs environment variables: " + ", ".join(missing) + ". No model calls were made.")
        configuration = {key: os.environ[key] for key in required}
    output = fresh_output_directory(args.output_dir)
    mode = "LIVE MODEL: gateway requests use your supplied key" if args.live_model else "SCRIPTED MODEL: protocol checks only; no model key or paid calls"
    print(mode, flush=True)
    results = []
    for turn, name in enumerate(dict.fromkeys(args.scenario or NAMES), 1):
        try:
            result = run_scenario(get_scenario(name, turn), output / name, args.live_model, configuration, args.timeout)
        except Exception as error:
            result = {"scenario": name, "passed": False, "error": scrub(str(error),
                       (configuration["MODEL_API_KEY"],) if configuration else ())}
            write_json(output / (name + "-error.json"), result)
        results.append(result)
        print(("PASS " if result["passed"] else "FAIL ") + name, flush=True)
        if not result["passed"]:
            for check in result.get("checks", []):
                if not check["passed"]:
                    print("  " + check["check"], flush=True)
    summary = {"mode": "live-model" if args.live_model else "scripted", "passed": all(r["passed"] for r in results),
               "official_smoke_test": False, "scenarios": results}
    write_json(output / "summary.json", summary)
    print("Artifacts: " + str(output), flush=True)
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
