"""Withdraw the newest release and return its candidate to testing."""

import argparse
import sys
import tempfile
from pathlib import Path

from hefs_fews_hub.dashboard_funcs import package_prefix
from . import schema
from .activate_release import read_latest, release_manifest, verify_release, write_latest
from .storage import AdminError, AwsStore

# The manifest goes first: the Hub stops listing the release once it is gone.
# reservation.json stays so that the version number is never reused.
REMOVED_FILES = ("manifest.json", "config.zip", "validation.json")


def release_versions(store, rfc):
    """Map every folder under releases/ to the names of the files it holds."""
    root = f"configs/{rfc}/releases/"
    folders = {}
    for key in store.list_keys(root):
        folder, separator, name = key[len(root):].partition("/")
        if separator:
            folders.setdefault(folder, set()).add(name)
    return folders


def published_versions(store, rfc):
    """Return published versions, oldest first."""
    published = [
        folder for folder, names in release_versions(store, rfc).items()
        if {"manifest.json", "config.zip"} <= names
    ]
    for folder in published:
        schema.version(folder)
    return sorted(published, key=schema.version_key)


def _newest_and_previous(store, rfc, version):
    published = published_versions(store, rfc)
    if not published or published[-1] != version:
        raise AdminError("Only the newest published release can be rolled back.")
    return published[-2] if len(published) > 1 else None


def _reset_candidate(store, rfc, candidate, sha256, version, reason, actor, *, dry_run):
    staging = package_prefix(rfc, "staging", candidate)
    manifest_data, _ = schema.required(store, staging + "manifest.json")
    if schema.manifest(manifest_data, rfc, "staging", candidate)[1] != sha256:
        raise AdminError("Staging manifest does not match the release; nothing was removed.")
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "config.zip"
        if store.download(staging + "config.zip", archive, missing_ok=True) is None:
            raise AdminError("Staging config.zip is missing; nothing was removed.")
        if schema.digest(archive) != sha256:
            raise AdminError("Staging config.zip SHA-256 mismatch; nothing was removed.")
    data, etag = schema.required(store, staging + "validation.json")
    record = schema.validate_record(schema.load_json(data, "validation"), rfc, candidate, sha256)
    last = record["history"][-1]
    if last["type"] == "rollback" and last["version"] == version:
        return
    record["history"].append({
        "type": "rollback", "version": version, "notes": reason,
        "actor": actor, "timestamp": schema.now(),
    })
    record.update(tests={}, approved=False, approval=None)
    schema.validate_record(record, rfc, candidate, sha256)
    if not dry_run:
        store.put(staging + "validation.json", schema.encode(record), etag=etag)


def rollback(store, rfc, version, *, reason, dry_run=False):
    rfc = schema.selection(rfc)
    version = schema.version(version)
    if not isinstance(reason, str) or not reason.strip():
        raise AdminError("A rollback reason is required.")
    prefix = package_prefix(rfc, "releases", version)
    history, active, etag = read_latest(store, rfc)
    recorded = next((item for item in history if item.get("removed_version") == version), None)
    remaining = {name for name in REMOVED_FILES if prefix + name in store.list_keys(prefix)}
    if recorded:
        if not remaining:
            raise AdminError("Release has already been rolled back.")
        restored, candidate = recorded["version"], recorded.get("candidate_id")
    else:
        restored = _newest_and_previous(store, rfc, version)
        _, sha256, candidate = release_manifest(store, rfc, version)
        # Everything is verified before the first write.
        if restored is not None:
            verify_release(store, rfc, restored)
        actor = store.identity()
        if _newest_and_previous(store, rfc, version) != restored:
            raise AdminError("Releases changed during rollback; try again.")
        _reset_candidate(store, rfc, candidate, sha256, version, reason, actor, dry_run=dry_run)
        write_latest(store, rfc, history, {
            "type": "rollback", "version": restored, "previous_version": active,
            "removed_version": version, "candidate_id": candidate, "reason": reason,
            "activated_at": schema.now(), "activated_by": actor,
        }, etag, dry_run=dry_run)
    if not dry_run:
        for name in REMOVED_FILES:
            if name in remaining:
                store.delete(prefix + name)
    return {
        "rfc": rfc, "removed_version": version, "restored_version": restored,
        "candidate_id": candidate, "dry_run": dry_run,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rfc", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = rollback(AwsStore(), **vars(args))
    except AdminError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(schema.encode(result).decode(), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
