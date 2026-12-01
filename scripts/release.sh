#!/bin/sh
# Verify, push and check one image in the GitLab registry.
# No credentials are accepted as arguments. Authenticate with docker login first.
set -eu
project_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$project_root"

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    echo "Usage: sh scripts/release.sh REGISTRY_PROJECT_IMAGE [week-NN]" >&2
    echo "Copy REGISTRY_PROJECT_IMAGE from the GitLab project's Container Registry page." >&2
    exit 2
fi
image=$1
tag=${2:-week-03}
case "$image" in
    */*) ;;
    *) echo "Use the complete registry host/project image path from GitLab." >&2; exit 2 ;;
esac
case "$tag" in
    week-[0-9][0-9]) ;;
    *) echo "Tag must be week-NN (tonight: week-03)." >&2; exit 2 ;;
esac
case "$image" in
    *://*|*@*|*\ *|*/agent|*/harness)
        echo "Use the root project registry image, without protocol, tag, digest or extra agent/harness suffix." >&2
        exit 2 ;;
esac
# A registry host can contain a port; the final project path must not have a tag.
case "${image##*/}" in
    *:*) echo "Pass the root image without a tag." >&2; exit 2 ;;
esac
mkdir -p .artifacts
gate_dir=$(mktemp -d "$project_root/.artifacts/publish-check.XXXXXX")
sh scripts/check.sh "$image:$tag" "$gate_dir"
checked_id=$(python3 - "$gate_dir/image-inspect.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))[0]['Id'])
PY
)
source_sha=$(python3 - "$gate_dir/source-manifest.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))['source_sha256'])
PY
)
if [ "$(python3 scripts/source_manifest.py)" != "$source_sha" ]; then
    echo "Source changed since verification; refusing to publish a mislabeled image." >&2
    exit 1
fi
docker tag "$checked_id" "$image:$tag"
docker push "$image:$tag"
docker tag "$checked_id" "$image:source-$source_sha"
docker push "$image:source-$source_sha"
# Verify what the registry now serves for the weekly tag, not the local copy.
docker buildx imagetools inspect --raw "$image:$tag" > "$gate_dir/remote-manifest.json"
python3 scripts/manifest_check.py remote "$gate_dir/remote-manifest.json"
docker buildx imagetools inspect --format '{{json .Image}}' "$image:$tag" > "$gate_dir/remote-config.json"
python3 - "$gate_dir/remote-config.json" <<'PY'
import json, re, sys
image = json.load(open(sys.argv[1]))
configs = [image] if "architecture" in image else list(image.values())
if not configs or not all(isinstance(c, dict) and c.get("architecture") for c in configs):
    raise SystemExit("Remote image configuration is missing or malformed")
for config in configs:
    if (config.get("os"), config.get("architecture")) != ("linux", "amd64"):
        raise SystemExit("Remote image is not linux/amd64")
    if not re.fullmatch(r"[1-9][0-9]*(:[0-9]+)?", (config.get("config") or {}).get("User", "")):
        raise SystemExit("Remote image has no numeric non-root USER")
print("Remote image config: linux/amd64, numeric non-root user.")
PY
docker buildx imagetools inspect "$image:$tag" > "$gate_dir/remote-inspect.txt"
cat "$gate_dir/remote-inspect.txt"
echo "Checked local image ID: $checked_id (the registry digest above may differ by storage format)."
echo "Published and verified $image:$tag in the registry. Record the Digest above."
echo "This is not confirmation of the staff smoke test."
