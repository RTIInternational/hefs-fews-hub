"""Publish an approved staging snapshot as an immutable release."""

import argparse
import hashlib
import sys
import tempfile
from pathlib import Path

from hefs_fews_hub.dashboard_funcs import package_prefix
from . import schema
from .storage import AdminError, AwsStore


def promote(store, rfc, candidate, version, *, dry_run=False):
    if candidate is None:
        raise AdminError("Candidate ID is required.")
    rfc = schema.selection(rfc, candidate)
    version = schema.version(version)
    staging = package_prefix(rfc, "staging", candidate)
    release = package_prefix(rfc, "releases", version)
    manifest_data, _ = schema.required(store, staging + "manifest.json")
    document, sha256 = schema.manifest(manifest_data, rfc, "staging", candidate)
    validation_data, _ = schema.required(store, staging + "validation.json")
    validation = schema.validate_record(schema.load_json(validation_data, "validation"), rfc, candidate, sha256)
    if validation["approved"] is not True:
        raise AdminError("Candidate has no current release approval.")
    if store.list_keys(release):
        raise AdminError("Release version already exists or is reserved.")
    actor = store.identity()
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "source.zip"
        copied = Path(directory) / "copied.zip"
        if store.download(staging + "config.zip", source, missing_ok=True) is None:
            raise AdminError("Candidate config.zip is missing.")
        if schema.digest(source) != sha256:
            raise AdminError("Candidate config.zip SHA-256 mismatch.")
        published = schema.now()
        document["status"] = "released"
        document["release"] = {
            "version": version,
            "candidate_id": candidate,
            "published_at": published,
            "published_by": actor,
            "validation_sha256": hashlib.sha256(validation_data).hexdigest(),
        }
        release_manifest = schema.encode(document)
        schema.manifest(release_manifest, rfc, "releases", version)
        if not dry_run:
            store.put(release + "reservation.json", schema.encode({
                "schema_version": 1, "rfc": rfc, "version": version,
                "candidate_id": candidate, "reserved_at": published, "reserved_by": actor,
            }))
            store.upload(release + "config.zip", source)
            store.put(release + "validation.json", validation_data)
            published_validation, _ = schema.required(store, release + "validation.json")
            if published_validation != validation_data:
                raise AdminError("Published validation snapshot mismatch; release is incomplete.")
            if store.download(release + "config.zip", copied, missing_ok=True) is None:
                raise AdminError("Published config.zip is missing.")
            if schema.digest(copied) != sha256:
                raise AdminError("Published config.zip SHA-256 mismatch; release is incomplete.")
            # The dashboard discovers a release as soon as its manifest exists.
            store.put(release + "manifest.json", release_manifest)
    return {"rfc": rfc, "version": version, "candidate_id": candidate, "dry_run": dry_run}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rfc", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = promote(AwsStore(), **vars(args))
    except AdminError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(schema.encode(result).decode(), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
