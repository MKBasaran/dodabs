#!/usr/bin/env python3
"""Fingerprint the explicit image inputs, never an ancestor Git repository.
"""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def manifest():
    paths = [ROOT / name for name in ("Dockerfile", ".dockerignore", "requirements-image.txt")]
    for folder in ("harness", "tests", "devtools"):
        paths.extend((ROOT / folder).glob("*.py"))
    files = {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in sorted(paths) if path.is_file()}
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"algorithm": "sha256", "source_sha256": hashlib.sha256(canonical).hexdigest(), "files": files}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = manifest()
    print(json.dumps(result, indent=2) if args.json else result["source_sha256"])
