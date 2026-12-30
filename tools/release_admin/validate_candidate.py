"""Record staging test evidence or explicit procedural approval."""

import argparse
import sys

from hefs_fews_hub.dashboard_funcs import package_prefix
from . import schema
from .storage import AdminError, AwsStore


def record_validation(
    store, rfc, candidate, *, result=None, category=None, results=None, notes="", approve=False, dry_run=False,
):
    """Append one change; `results` records several categories in a single write."""
    if candidate is None:
        raise AdminError("Candidate ID is required.")
    rfc = schema.selection(rfc, candidate)
    if not isinstance(notes, str) or (
        approve and (result is not None or category is not None or results is not None)
    ):
        raise AdminError("Approval cannot be combined with a test result.")
    if results is not None:
        if (
            result is not None or category is not None or not results
            or any(name not in schema.CATEGORIES or value not in schema.RESULTS for name, value in results.items())
        ):
            raise AdminError("Provide valid test categories and results.")
    elif not approve and (result not in schema.RESULTS or (category is None and result != "pending")):
        raise AdminError("Provide a test category and result, or an overall pending note.")
    if category is not None and category not in schema.CATEGORIES:
        raise AdminError("Unknown test category.")
    prefix = package_prefix(rfc, "staging", candidate)
    manifest_data, _ = schema.required(store, prefix + "manifest.json")
    _, sha256 = schema.manifest(manifest_data, rfc, "staging", candidate)
    if prefix + "config.zip" not in store.list_keys(prefix + "config.zip"):
        raise AdminError("Candidate config.zip is missing.")
    existing = store.read(prefix + "validation.json", missing_ok=True)
    if existing is None:
        record = {
            "schema_version": 1, "rfc": rfc, "candidate_id": candidate,
            "artifact_sha256": sha256, "history": [], "tests": {},
            "approved": False, "approval": None,
        }
        etag = None
    else:
        data, etag = existing
        record = schema.validate_record(schema.load_json(data, "validation"), rfc, candidate, sha256)
    actor = store.identity()
    event = {"timestamp": schema.now(), "actor": actor, "notes": notes}
    if approve:
        if any(record["tests"].get(name) != "passed" for name in schema.CATEGORIES):
            raise AdminError("All five acceptance categories must pass before approval.")
        event["type"] = "approval"
        record["approved"] = True
        record["approval"] = {"actor": actor, "timestamp": event["timestamp"], "notes": notes}
        record["history"].append(event)
    else:
        changes = results if results is not None else {category: result}
        for name, value in changes.items():
            entry = {**event, "type": "test" if name else "note", "result": value}
            if name:
                entry["category"] = name
                record["tests"][name] = value
            record["history"].append(entry)
        record["approved"] = False
        record["approval"] = None
    schema.validate_record(record, rfc, candidate, sha256)
    if not dry_run:
        store.put(prefix + "validation.json", schema.encode(record), etag=etag)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rfc", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--category", choices=schema.CATEGORIES)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--result", choices=schema.RESULTS)
    group.add_argument("--approve", action="store_true")
    parser.add_argument("--notes", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = record_validation(AwsStore(), **vars(args))
    except AdminError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(schema.encode(result).decode(), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
