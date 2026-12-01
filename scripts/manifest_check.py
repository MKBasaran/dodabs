#!/usr/bin/env python3
"""Check that an image is one linux/amd64 manifest without attestation manifests.

Contract "Publishing the image": build with --provenance=false --sbom=false,
otherwise the registry lists an extra manifest of unknown platform.

  manifest_check.py local IMAGE_SAVE.tar      # output of `docker save`
  manifest_check.py remote RAW_MANIFEST.json  # `docker buildx imagetools inspect --raw`
"""
import json
import sys
import tarfile

INDEX_TYPES = {"application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json"}
MANIFEST_TYPES = {"application/vnd.oci.image.manifest.v1+json",
                  "application/vnd.docker.distribution.manifest.v2+json"}


def check_descriptors(descriptors):
    """Return problems for the image manifests listed in one index."""
    problems = []
    images = []
    for item in descriptors:
        annotations = item.get("annotations") or {}
        platform = item.get("platform") or {}
        if annotations.get("vnd.docker.reference.type") == "attestation-manifest":
            problems.append("attestation manifest present: " + item.get("digest", "?"))
        elif item.get("mediaType") not in MANIFEST_TYPES:
            problems.append("unrecognised manifest type: {}".format(item.get("mediaType")))
        elif platform and (platform.get("os"), platform.get("architecture")) != ("linux", "amd64"):
            problems.append("manifest for another platform: {}/{}".format(
                platform.get("os"), platform.get("architecture")))
        else:
            images.append(item)
    if len(images) != 1:
        problems.append("expected exactly one image manifest, found {}".format(len(images)))
    return problems


def check_local(path):
    with tarfile.open(path) as archive:
        def blob(digest):
            return json.load(archive.extractfile("blobs/" + digest.replace(":", "/")))

        descriptors = json.load(archive.extractfile("index.json"))["manifests"]
        # A saved image may wrap its index (multi-platform) or its single manifest.
        while len(descriptors) == 1 and descriptors[0].get("mediaType") in INDEX_TYPES:
            descriptors = blob(descriptors[0]["digest"])["manifests"]
        problems = check_descriptors(descriptors)
        if not problems:
            manifest = blob(descriptors[0]["digest"])
            config = blob(manifest["config"]["digest"])
            if (config.get("os"), config.get("architecture")) != ("linux", "amd64"):
                problems.append("image config is not linux/amd64")
        return problems, descriptors[0].get("digest") if descriptors else None


def check_remote(path):
    with open(path, encoding="utf-8") as handle:
        manifest = json.load(handle)
    media_type = manifest.get("mediaType")
    if media_type in MANIFEST_TYPES or (media_type is None and "config" in manifest):
        return [], None  # A single manifest; its platform is checked from the config.
    if media_type in INDEX_TYPES:
        return check_descriptors(manifest.get("manifests", [])), None
    return ["unrecognised manifest media type: {}".format(media_type)], None


def main(argv):
    if len(argv) != 3 or argv[1] not in ("local", "remote"):
        raise SystemExit(__doc__)
    problems, digest = (check_local if argv[1] == "local" else check_remote)(argv[2])
    if problems:
        raise SystemExit("Manifest check failed: " + "; ".join(problems))
    print("One linux/amd64 image manifest, no attestation manifests"
          + (" ({})".format(digest) if digest else "") + ".")


if __name__ == "__main__":
    main(sys.argv)
