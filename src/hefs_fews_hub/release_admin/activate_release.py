"""Activate or roll back to an approved published release."""

import argparse
import hashlib
import sys
import tempfile
from pathlib import Path

from hefs_fews_hub.dashboard_funcs import package_prefix
from . import schema
from .storage import AdminError, AwsStore


def activate(store, rfc, version, *, dry_run=False):
    rfc = schema.selection(rfc)
    version = schema.version(version)
    prefix = package_prefix(rfc, "releases", version)
    manifest_data, _ = schema.required(store, prefix + "manifest.json")
    document, sha256 = schema.manifest(manifest_data, rfc, "releases", version)
    release = document.get("release")
    if not isinstance(release, dict):
        raise AdminError("Release manifest has no publication metadata.")
    candidate = release.get("candidate_id")
    schema.selection(rfc, candidate)
    if (
        document.get("status") != "released"
        or document.get("candidate_id") != candidate
        or release.get("version") != version
        or not isinstance(candidate, str)
        or not isinstance(release.get("published_at"), str) or not release["published_at"]
        or not isinstance(release.get("published_by"), str) or not release["published_by"]
    ):
        raise AdminError("Invalid release publication metadata.")
    schema.timestamp(release["published_at"])
    validation_data, _ = schema.required(store, prefix + "validation.json")
    if release.get("validation_sha256") != hashlib.sha256(validation_data).hexdigest():
        raise AdminError("Release validation snapshot checksum mismatch.")
    validation = schema.validate_record(schema.load_json(validation_data, "validation"), rfc, candidate, sha256)
    if validation["approved"] is not True:
        raise AdminError("Release was not approved.")
    if prefix + "config.zip" not in store.list_keys(prefix + "config.zip"):
        raise AdminError("Release config.zip is missing.")
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "config.zip"
        if store.download(prefix + "config.zip", archive, missing_ok=True) is None:
            raise AdminError("Release config.zip is missing.")
        if schema.digest(archive) != sha256:
            raise AdminError("Release config.zip SHA-256 mismatch.")
    key = f"configs/{rfc}/latest.json"
    existing = store.read(key, missing_ok=True)
    if existing is None:
        history = []
        previous = None
        etag = None
    else:
        data, etag = existing
        latest = schema.load_json(data, "activation")
        history = latest.get("history")
        previous = latest.get("active_version")
        if (
            type(latest.get("schema_version")) is not int or latest.get("schema_version") != 1
            or latest.get("rfc") != rfc
            or not isinstance(history, list) or not history
            or not isinstance(previous, str) or not isinstance(history[-1], dict)
            or history[-1].get("version") != previous
        ):
            raise AdminError("Invalid activation history.")
        schema.version(previous)
        preceding = None
        for item in history:
            if (
                not isinstance(item, dict) or item.get("previous_version") != preceding
                or not isinstance(item.get("activated_by"), str) or not item["activated_by"]
            ):
                raise AdminError("Invalid activation history.")
            preceding = schema.version(item.get("version"))
            schema.timestamp(item.get("activated_at"))
        if any(latest.get(field) != history[-1].get(field) for field in (
            "previous_version", "activated_at", "activated_by"
        )):
            raise AdminError("Activation summary does not match its history.")
    event = {
        "version": version, "previous_version": previous,
        "activated_at": schema.now(), "activated_by": store.identity(),
    }
    latest = {
        "schema_version": 1, "rfc": rfc, "active_version": version,
        "previous_version": previous, "activated_at": event["activated_at"],
        "activated_by": event["activated_by"], "history": [*history, event],
    }
    if not dry_run:
        store.put(key, schema.encode(latest), etag=etag)
    return latest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rfc", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = activate(AwsStore(), **vars(args))
    except AdminError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(schema.encode(result).decode(), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
