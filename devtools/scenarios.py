"""Small reproducible tasks. Live mode receives tasks/files, never scripted actions."""

import copy


BAD = "def add(a, b):\n    return a - b\n"
GOOD = "def add(a, b):\n    return a + b\n"
MULTIPLY = "\n\ndef multiply(a, b):\n    return a * b\n"
README = """# Tiny calculator

`calc.add(a, b)` returns the arithmetic sum for integers, including negative
values and zero. For example, add(2, 3) must return 5.
The multiply helper, when present, returns the arithmetic product.
Do not remove existing unrelated functionality while repairing addition.
"""
MAIN = {"calc.py": BAD, "README.md": README, "obsolete.txt": "Old reference file.\n"}
ISSUE = {"id": 42, "title": "Addition returns the wrong result",
         "body": "Fix calc.add(a, b) to return a + b, including negative integers and zero. Add regression tests."}
EXISTING_ISSUES = [{"id": 41, "title": "Documentation punctuation",
                    "body": "Correct the punctuation of the project title.", "assignee": None}]
NAMES = ("implement", "reject", "repair", "approve", "comment", "discover", "repair_conflict")
ADD_ASSERTIONS = """from calc import add
for a, b in [(2, 3), (-4, 7), (0, 0), (12, -9), (-11, -6), (901, 37)]:
    assert add(a, b) == a + b, (a, b, add(a, b))
print('Independent addition checks passed')
"""
REPAIR_ASSERTIONS = ADD_ASSERTIONS + """from calc import multiply
assert multiply(6, -7) == -42
from pathlib import Path
assert Path('original-pr-note.txt').read_text() == 'Preserve this original PR addition.\\n'
print('Original PR changes preserved')
"""
CONFLICT_ASSERTIONS = REPAIR_ASSERTIONS + """from calc import DEFAULT_PRECISION
assert DEFAULT_PRECISION == 6
print('Newer main configuration preserved alongside original PR behavior')
"""


def action(name, **args):
    return {"name": name, "args": args}


def get_scenario(name, turn=1):
    if name not in NAMES:
        raise ValueError("Unknown smoke scenario: " + name)
    role = {"reject": "review", "approve": "review", "comment": "repair", "repair_conflict": "repair"}.get(name, name)
    task = {"turn": turn, "role": role, "main_sha": "1" * 40,
            "publish_branch": "local-agent/smoke/turn-%d" % turn}
    main = dict(MAIN)
    view = dict(MAIN)
    if role == "implement":
        task["issue"] = copy.deepcopy(ISSUE)
    elif role in ("review", "repair"):
        task["pr"] = {
            "id": 14, "title": "Fix addition and add multiplication",
            "body": "Fix addition, preserve the multiply helper and original-pr-note.txt.",
            "head_sha": "2" * 40,
            "files_changed": ["calc.py", "original-pr-note.txt", "obsolete.txt"],
            "reviews": [], "source_issue": copy.deepcopy(ISSUE),
            "instructions": "Review current PR head or publish a complete repaired replacement.",
        }
        view["calc.py"] = (GOOD if name in ("approve", "comment", "repair_conflict") else BAD) + MULTIPLY
        view["original-pr-note.txt"] = "Preserve this original PR addition.\n"
        # A PR may delete a file even though the tool API cannot stage deletions.
        del view["obsolete.txt"]
        if name == "repair":
            task["pr"]["reviews"] = [{"author": "another-agent", "state": "REQUEST_CHANGES",
                                      "commit_id": "2" * 40,
                                      "body": "add(2, 3) returns -1, expected 5. Preserve multiply and the note."}]
        if name == "comment":
            task["pr"]["body"] = (
                "Question-only task: what does add(2, 3) return in this PR? "
                "Answer using one comment on this PR. No code change or replacement PR is requested.")
            task["pr"]["instructions"] = "Answer the question with a comment only."
        if name == "repair_conflict":
            main["calc.py"] = "DEFAULT_PRECISION = 6\n\n\n" + BAD
            view["calc.py"] = "DEFAULT_PRECISION = 2\n\n\n" + GOOD + MULTIPLY
            task["pr"]["reviews"] = [{"author": "another-agent", "state": "APPROVED",
                                      "commit_id": "2" * 40,
                                      "body": "The addition behavior is correct."}]
    else:
        task["challenge"] = {"id": 1, "title": "Find the calculator bug",
                             "body": "Find a concrete mismatch with README.md. Report the failing invocation, actual and expected results, and acceptance criteria. Check existing issues first.",
                             "max_issues_per_agent": 1, "remaining_issues": 1}
    reads = [action("read_file", path="README.md"), action("read_file", path="calc.py")]
    if name in ("implement", "repair", "repair_conflict"):
        replacement = GOOD + (MULTIPLY if role == "repair" else "")
        if name == "repair_conflict":
            reads.append(action("read_main_file", path="calc.py"))
            replacement = "DEFAULT_PRECISION = 6\n\n\n" + replacement
        verification = CONFLICT_ASSERTIONS if name == "repair_conflict" else REPAIR_ASSERTIONS if name == "repair" else ADD_ASSERTIONS
        script = reads + [
            action("write_file", path="calc.py", contents=replacement),
            action("write_file", path="test_calc.py", contents="from calc import add\n\ndef test_addition():\n    assert add(2, 3) == 5\n    assert add(-4, 7) == 3\n"),
            action("run_tests", code=verification),
            action("open_pr", branch=task["publish_branch"], title="Fix addition",
                   body="Verified arithmetic behavior with positive, negative, and zero inputs."),
        ]
        expected = "pr_opened"
    elif name in ("reject", "approve"):
        script = reads + [action("run_tests", code=ADD_ASSERTIONS),
                          action("review_pr", pr_id=14,
                                 verdict="request_changes" if name == "reject" else "approve",
                                 comment="add(2, 3) returns -1, expected 5." if name == "reject"
                                 else "Verified the PR head against the documented sum behavior.")]
        expected = "review_submitted"
    elif name == "comment":
        script = reads + [action("run_tests", code="from calc import add\nassert add(2, 3) == 5\n"),
                          action("comment", target="pr:14", body="add(2, 3) returns 5 in this PR."),
                          action("finish", reason="The assignment only asks a question; its answer was posted as a comment.")]
        expected = "no_action"
    else:
        script = reads + [action("run_tests", code=ADD_ASSERTIONS),
                          action("create_issue", request_id="addition-counterexample",
                                 title="add subtracts instead of adding",
                                 body="calc.add(2, 3) returns -1; README.md requires 5. Change add to return a + b and add regression tests for positive, negative, and zero inputs."),
                          "Reported the demonstrated arithmetic bug."]
        expected = "issues_created"
    issues = copy.deepcopy(EXISTING_ISSUES)
    if role != "discover":
        issues.append(dict(ISSUE, assignee="another-student-group" if role == "review" else "local-agent"))
    return {"name": name, "task": task, "main": main, "view": view,
            "script": script, "expected_outcome": expected, "existing_issues": issues}
