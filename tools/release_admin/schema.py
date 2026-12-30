"""Common RFC release metadata validation."""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from hefs_fews_hub import dashboard_funcs as dashboard
from .storage import AdminError


CATEGORIES = (
    "package_integrity",
    "dashboard_download_extraction",
    "fews_startup",
    "fews_workflow_execution",
    "scientific_validation",
)
RESULTS = ("pending", "passed", "failed")


def now():
    return datetime.now(timezone.utc).isoformat()


def selection(rfc, candidate=None):
    if not isinstance(rfc, str) or rfc.lower() not in {item.lower() for item in dashboard.RFC_IDS}:
        raise AdminError("Unsupported RFC.")
    if candidate is not None and (
        not isinstance(candidate, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", candidate)
        or candidate in (".", "..")
    ):
        raise AdminError("Invalid candidate ID.")
    return rfc.lower()


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}(?:\.[1-9]\d*)?", value):
        raise AdminError("Release version must use YYYY.MM.DD or YYYY.MM.DD.N.")
    try:
        datetime.strptime(value[:10], "%Y.%m.%d")
    except ValueError as error:
        raise AdminError("Release version contains an invalid date.") from error
    return value


def version_key(value):
    """Order valid versions by date, then same-day sequence number."""
    return value[:10], int(value[11:] or 0)


def timestamp(value):
    if not isinstance(value, str):
        raise AdminError("Invalid metadata timestamp.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise AdminError("Invalid metadata timestamp.") from error
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        raise AdminError("Metadata timestamps must include UTC.")
    return value


def load_json(data, name):
    try:
        result = json.loads(data)
    except (ValueError, UnicodeDecodeError) as error:
        raise AdminError(f"Invalid {name} JSON.") from error
    if not isinstance(result, dict):
        raise AdminError(f"Invalid {name}: expected an object.")
    return result


def encode(document):
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()


def manifest(data, rfc, channel, package_id):
    document = load_json(data, "manifest")
    if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        raise AdminError("Unsupported manifest schema version.")
    try:
        parsed = dashboard.parse_manifest(data, rfc.upper(), channel, package_id)
    except dashboard.ActionableError as error:
        raise AdminError(str(error)) from error
    if channel == "staging" and document.get("status") != "staged":
        raise AdminError("Candidate manifest is not staged.")
    return document, parsed.sha256


def digest(path):
    checksum = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def validate_record(record, rfc, candidate, sha256):
    if (
        type(record.get("schema_version")) is not int
        or record.get("schema_version") != 1
        or record.get("rfc") != rfc
        or record.get("candidate_id") != candidate
        or record.get("artifact_sha256") != sha256
        or not isinstance(record.get("history"), list)
    ):
        raise AdminError("Validation record does not match the candidate.")
    tests = {}
    approval = None
    for event in record["history"]:
        if not isinstance(event, dict) or not all(
            isinstance(event.get(key), str) and event[key]
            for key in ("type", "timestamp", "actor")
        ) or not isinstance(event.get("notes"), str):
            raise AdminError("Invalid validation history entry.")
        timestamp(event["timestamp"])
        if event["type"] == "test":
            category, result = event.get("category"), event.get("result")
            if category not in CATEGORIES or result not in RESULTS:
                raise AdminError("Invalid validation test entry.")
            tests[category] = result
            approval = None
        elif event["type"] == "note":
            if event.get("result") != "pending":
                raise AdminError("Invalid validation note.")
            approval = None
        elif event["type"] == "approval":
            if any(tests.get(category) != "passed" for category in CATEGORIES):
                raise AdminError("Approval precedes successful acceptance tests.")
            approval = {"actor": event["actor"], "timestamp": event["timestamp"], "notes": event["notes"]}
        elif event["type"] == "rollback":
            version(event.get("version"))
            tests = {}
            approval = None
        else:
            raise AdminError("Unknown validation event.")
    if record.get("tests") != tests or record.get("approved") is not (approval is not None) or record.get("approval") != approval:
        raise AdminError("Validation summary does not match its history.")
    return record


def required(store, key):
    result = store.read(key, missing_ok=True)
    if result is None:
        raise AdminError(f"Required S3 object is missing: {key}")
    return result
