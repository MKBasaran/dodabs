#!/bin/sh
# Build one image and verify it locally. Never pushes, never calls a real model.
set -eu
project_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$project_root"
image=${1:-doda-agent:week-03}
output=${2:-.artifacts/release-check}
output=$(python3 - "$output" <<'PY'
import sys
from devtools.smoke import fresh_output_directory
print(fresh_output_directory(sys.argv[1]))
PY
)
source_sha=$(python3 scripts/source_manifest.py)
python3 scripts/source_manifest.py --json > "$output/source-manifest.json"
# Never label a local folder using a commit from an unrelated ancestor repo.
revision="source-$source_sha"
if [ -e "$project_root/.git" ]; then
    git_root=$(git rev-parse --show-toplevel)
    if [ "$git_root" = "$project_root" ] && [ -z "$(git status --porcelain --untracked-files=normal)" ]; then
        revision=$(git rev-parse HEAD)
    fi
fi
docker build --platform linux/amd64 --provenance=false --sbom=false \
    --build-arg "VCS_REF=$revision" --build-arg "SOURCE_SHA=$source_sha" -t "$image" .
docker image inspect "$image" > "$output/image-inspect.json"
image_id=$(python3 - "$output/image-inspect.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))[0]['Id'])
PY
)
python3 - "$output/image-inspect.json" "$source_sha" <<'PY'
import json, re, sys
image = json.load(open(sys.argv[1]))[0]
checks = [(image['Os'] == 'linux' and image['Architecture'] == 'amd64', 'Wrong image architecture'),
          (re.fullmatch(r'[1-9][0-9]*(:[0-9]+)?', image['Config']['User']), 'Numeric non-root USER required'),
          (image['Config']['Entrypoint'] == ['python', '-m', 'harness'], 'Wrong production entrypoint'),
          (image['Config']['Labels']['org.cs4295.source-sha256'] == sys.argv[2], 'Source fingerprint mismatch')]
for passed, message in checks:
    if not passed:
        raise SystemExit(message)
print('Image architecture, numeric user, entrypoint and source fingerprint verified.')
PY
# Provenance/SBOM attestations would appear as extra manifests in the export.
docker save -o "$output/image-save.tar" "$image_id"
python3 scripts/manifest_check.py local "$output/image-save.tar" > "$output/manifest-check.log" || {
    cat "$output/manifest-check.log"
    rm -f "$output/image-save.tar"
    exit 1
}
rm -f "$output/image-save.tar"
cat "$output/manifest-check.log"
docker run --rm -i --platform linux/amd64 --read-only --network none \
    --cap-drop ALL --security-opt no-new-privileges --entrypoint python "$image_id" -c '
import hashlib, json, pathlib, sys
manifest = json.load(sys.stdin)
for name, expected in manifest["files"].items():
    path = pathlib.Path("/app/build-inputs" if name in ("Dockerfile", ".dockerignore") else "/app") / name
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise SystemExit("Image bytes differ: " + name)
print("Every fingerprinted source file matches the actual image bytes.")
' < "$output/source-manifest.json" > "$output/image-source-check.log"
cat "$output/image-source-check.log"
docker run --rm --platform linux/amd64 --read-only --network none \
    --cap-drop ALL --security-opt no-new-privileges --cpus 1 --memory 2g \
    --tmpfs /tmp:rw,nosuid,nodev,size=256m --tmpfs /trace:rw,nosuid,nodev,size=16m \
    --entrypoint python "$image_id" -m unittest discover -s tests -v > "$output/tests.log" 2>&1 || {
        cat "$output/tests.log"
        exit 1
    }
cat "$output/tests.log"
# Local artifacts contain only synthetic fixtures and credential-redacted traces.
mkdir -p "$output/scenarios" "$output/probe/work" "$output/probe/task" "$output/probe/trace"
chmod 777 "$output/scenarios" "$output/probe/trace"
python3 - "$output/probe" <<'PY'
import json, sys
from pathlib import Path
from devtools.scenarios import get_scenario
root = Path(sys.argv[1])
scenario = get_scenario('implement')
(root / 'task/task.json').write_text(json.dumps(scenario['task']), encoding='utf-8')
for path, contents in scenario['main'].items():
    destination = root / 'work' / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(contents, encoding='utf-8')
PY
docker run --rm --platform linux/amd64 --read-only --network none \
    --cap-drop ALL --security-opt no-new-privileges --cpus 1 --memory 2g \
    --tmpfs /tmp:rw,nosuid,nodev,size=256m \
    --mount "type=bind,src=$output/scenarios,dst=/trace" \
    --entrypoint python "$image_id" -m devtools.smoke --output-dir /trace > "$output/scenarios.log" 2>&1 || {
        cat "$output/scenarios.log"
        exit 1
    }
cat "$output/scenarios.log"
docker run --rm --platform linux/amd64 --read-only --network none \
    --cap-drop ALL --security-opt no-new-privileges --cpus 1 --memory 2g \
    --tmpfs /tmp:rw,nosuid,nodev,size=256m \
    --mount "type=bind,src=$output/probe/work,dst=/work,readonly" \
    --mount "type=bind,src=$output/probe/task,dst=/task,readonly" \
    --mount "type=bind,src=$output/probe/trace,dst=/trace" \
    --entrypoint python "$image_id" -m devtools.runtime_probe > "$output/runtime-probe.log" 2>&1 || {
        cat "$output/runtime-probe.log"
        exit 1
    }
cat "$output/runtime-probe.log"
if [ "$(python3 scripts/source_manifest.py)" != "$source_sha" ]; then
    echo "Source changed while checks ran. Re-run checks before release." >&2
    exit 1
fi
echo "Checks passed. Local evidence: $output"
echo "No real model or staff tool server was used. No image was pushed."
