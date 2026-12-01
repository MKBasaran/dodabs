"""Checks for disposable snapshots and actual subprocess restrictions.

Linux /proc protection is tested in an independent process.
"""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from harness.verification import verify_snapshot


ROOT = Path(__file__).resolve().parents[1]


class VerificationTests(unittest.TestCase):
    def verify(self, files, code, **kwargs):
        return verify_snapshot(files, code, time.monotonic() + 220, **kwargs)

    def test_snapshot_is_exact_and_each_run_discards_mutations(self):
        files = {"package/value.py": "VALUE = 7\n", "keep.txt": "original\n"}
        first = self.verify(files, """
from pathlib import Path
from package.value import VALUE
assert VALUE == 7
assert sorted(str(p) for p in Path('.').rglob('*') if p.is_file()) == ['keep.txt', 'package/value.py']
Path('keep.txt').write_text('changed')
Path('new.txt').write_text('local-only')
print('verified')
""")
        self.assertEqual(first["exit_code"], 0, first)
        second = self.verify(files, """
from pathlib import Path
assert Path('keep.txt').read_text() == 'original\\n'
assert not Path('new.txt').exists()
print('fresh')
""")
        self.assertEqual(second, {"exit_code": 0, "stdout": "fresh\n", "stderr": ""})
        self.assertEqual(files["keep.txt"], "original\n")

    def test_rejects_paths_that_could_escape_or_change_snapshot_meaning(self):
        for path in ("../escape", "/tmp/escape", "a/../escape", "a//b", "./a",
                     "a\\b", ".git/config", "a/*", "a\x00b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.verify({path: "content"}, "print('must not run')")

    def test_subprocess_does_not_inherit_environment_or_pythonpath(self):
        secret = "verification-test-fake-secret"
        with mock.patch.dict(os.environ, {"MODEL_API_KEY": secret, "TOOLS_TOKEN": secret,
                                          "CUSTOM_SECRET": secret, "PYTHONPATH": "/bad/import/path",
                                          "HOME": "/bad/home", "PATH": "/bad/bin"}):
            result = self.verify({}, """
import os, sys
assert not {'MODEL_API_KEY', 'TOOLS_TOKEN', 'CUSTOM_SECRET', 'PYTHONPATH'} & set(os.environ)
assert os.environ['HOME'].startswith('/tmp/agent-check-')
assert '/bad/bin' not in os.environ['PATH']
assert '/bad/import/path' not in sys.path
print('clean environment')
""")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertNotIn(secret, json.dumps(result))
        self.assertIn("clean environment", result["stdout"])

    @unittest.skipUnless(sys.platform.startswith("linux") and Path("/proc/self/environ").exists(),
                         "Linux /proc credential protection")
    def test_linux_child_cannot_read_parent_initial_environment(self):
        secret = "initial-environment-fake-secret"
        worker = """
import json, time
from harness.verification import verify_snapshot
code = '''
import os
from pathlib import Path
try:
    Path('/proc/{}/environ'.format(os.getppid())).read_bytes()
except PermissionError:
    print('parent environment denied')
else:
    raise AssertionError('parent environment was readable')
'''
result = verify_snapshot({}, code, time.monotonic() + 220)
print(json.dumps(result))
raise SystemExit(result['exit_code'])
"""
        environment = dict(os.environ, MODEL_API_KEY=secret, PYTHONDONTWRITEBYTECODE="1")
        completed = subprocess.run([sys.executable, "-B", "-c", worker], cwd=str(ROOT),
                                   env=environment, capture_output=True, text=True, timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("parent environment denied", completed.stdout)
        self.assertNotIn(secret, completed.stdout + completed.stderr)

    def test_linux_protection_failure_prevents_process_start(self):
        with mock.patch("harness.verification.sys.platform", "linux"), \
                mock.patch("harness.verification.ctypes.CDLL", side_effect=OSError("unavailable")), \
                mock.patch("harness.verification.subprocess.Popen") as launch:
            with self.assertRaisesRegex(RuntimeError, "Cannot protect parent credentials"):
                self.verify({}, "print('must not run')")
        launch.assert_not_called()

    def test_timeout_kills_descendants_and_reports_timeout(self):
        with tempfile.TemporaryDirectory(prefix="verification-descendants-") as temp:
            marker = str(Path(temp) / "survived")
            grandchild = "import time; from pathlib import Path; time.sleep(1.5); Path({!r}).write_text('escaped')".format(marker)
            code = "import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', {!r}])\nprint('spawned', flush=True)\ntime.sleep(10)".format(grandchild)
            result = self.verify({}, code, max_seconds=1)
            self.assertEqual(result["exit_code"], 124, result)
            self.assertIn("spawned", result["stdout"])
            self.assertIn("timed out", result["stderr"])
            time.sleep(0.75)
            self.assertFalse(Path(marker).exists(), "descendant survived the process-group timeout")

    def test_descendants_are_killed_when_primary_exits_normally(self):
        with tempfile.TemporaryDirectory(prefix="verification-descendants-") as temp:
            marker = str(Path(temp) / "survived")
            grandchild = "import time; from pathlib import Path; time.sleep(0.5); Path({!r}).write_text('escaped')".format(marker)
            code = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', {!r}])\nprint('parent done')".format(grandchild)
            result = self.verify({}, code)
            self.assertEqual(result["exit_code"], 0, result)
            time.sleep(0.7)
            self.assertFalse(Path(marker).exists(), "descendant survived normal verification exit")

    def test_output_is_bounded_and_truncation_is_explicit(self):
        result = self.verify({}, """
import os, sys
while True:
    os.write(sys.stdout.fileno(), b'x' * 65536)
""")
        self.assertNotEqual(result["exit_code"], 0, result)
        self.assertLess(len(result["stdout"]), 13000)
        self.assertIn("stdout truncated: showing first 12000 of", result["stdout"])
        self.assertNotEqual(result["exit_code"], 124, "output limit must stop this before wall timeout")

    def test_preserves_time_for_model_and_publication(self):
        with mock.patch("harness.verification.subprocess.Popen") as launch:
            with self.assertRaises(TimeoutError):
                verify_snapshot({}, "print('too late')", time.monotonic() + 150)
        launch.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "pytest is baked into the release image")
    def test_blank_code_runs_pytest_on_supplied_snapshot(self):
        result = self.verify({"calc.py": "def add(a, b): return a + b\n",
                              "test_calc.py": "from calc import add\ndef test_add(): assert add(2, 3) == 5\n"}, "")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertIn("1 passed", result["stdout"])


if __name__ == "__main__":
    unittest.main()
