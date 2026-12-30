"""Dashboard state and actions, built on the release_admin utilities."""

from dataclasses import dataclass
from datetime import date

from hefs_fews_hub.dashboard_funcs import package_prefix
from tools.release_admin import schema
from tools.release_admin.activate_release import activate, read_latest, release_manifest
from tools.release_admin.promote_candidate import promote
from tools.release_admin.rollback_release import (
    REMOVED_FILES,
    published_versions,
    release_versions,
    rollback,
)
from tools.release_admin.storage import AdminError
from tools.release_admin.validate_candidate import record_validation

MESSAGE_LIMIT = 200


@dataclass(frozen=True)
class Candidate:
    id: str
    status: str
    tests: dict
    history: list
    versions: list
    error: str = ""

    @property
    def ready(self):
        return not self.error and all(value == "passed" for value in self.tests.values())


@dataclass(frozen=True)
class Snapshot:
    candidates: dict
    releases: list  # (version, candidate ID), newest first
    active: str | None
    unfinished: list  # rollbacks that still have files to delete


def _message(value):
    value = (value or "").strip()
    if not value:
        raise AdminError("Enter a short message.")
    if len(value) > MESSAGE_LIMIT:
        raise AdminError(f"Keep the message under {MESSAGE_LIMIT} characters.")
    return value


def _status(record, tests, versions):
    if versions:
        return "Released"
    if record is None:
        return "Staged"
    if record["history"][-1]["type"] == "rollback":
        return "Rolled back"
    if "failed" in tests.values():
        return "Failed"
    if all(value == "passed" for value in tests.values()):
        return "Ready"
    return "Testing"


class ReleaseController:
    def __init__(self, store):
        self.store = store

    def _candidate(self, rfc, candidate, versions):
        prefix = package_prefix(rfc, "staging", candidate)
        record, error = None, ""
        try:
            manifest_data, _ = schema.required(self.store, prefix + "manifest.json")
            _, sha256 = schema.manifest(manifest_data, rfc, "staging", candidate)
            existing = self.store.read(prefix + "validation.json", missing_ok=True)
            if existing is not None:
                record = schema.validate_record(
                    schema.load_json(existing[0], "validation"), rfc, candidate, sha256
                )
        except AdminError as problem:
            error = str(problem)
        tests = {name: (record or {}).get("tests", {}).get(name, "pending") for name in schema.CATEGORIES}
        status = "Invalid" if error else _status(record, tests, versions)
        return Candidate(candidate, status, tests, (record or {}).get("history", []), versions, error)

    def load(self, rfc):
        rfc = schema.selection(rfc)
        history, active, _ = read_latest(self.store, rfc)
        releases, by_candidate = [], {}
        for version in reversed(published_versions(self.store, rfc)):
            try:
                candidate = release_manifest(self.store, rfc, version)[2]
            except AdminError:
                candidate = None
            releases.append((version, candidate))
            by_candidate.setdefault(candidate, []).append(version)
        folders = release_versions(self.store, rfc)
        unfinished = [
            item["removed_version"] for item in history
            if item.get("type") == "rollback"
            and folders.get(item["removed_version"], set()) & set(REMOVED_FILES)
        ]
        root = f"configs/{rfc}/staging/"
        names = sorted({
            key[len(root):].split("/")[0] for key in self.store.list_keys(root)
            if key.endswith("/manifest.json")
        }, reverse=True)
        candidates = {name: self._candidate(rfc, name, by_candidate.get(name, [])) for name in names}
        return Snapshot(candidates, releases, active, unfinished)

    def start_testing(self, rfc, candidate, message):
        record_validation(self.store, rfc, candidate, result="pending", notes=_message(message))

    def commit(self, rfc, candidate, changes, message):
        message = _message(message)
        if not changes:
            raise AdminError("Change at least one test result before committing.")
        record_validation(self.store, rfc, candidate, results=changes, notes=message)

    def suggest_version(self, rfc):
        existing = []
        for folder in release_versions(self.store, schema.selection(rfc)):
            try:
                existing.append(schema.version(folder))
            except AdminError:
                continue
        today = date.today().strftime("%Y.%m.%d")
        if not existing:
            return today
        day, number = schema.version_key(max(existing, key=schema.version_key))
        return today if today > day else f"{day}.{number + 1}"

    def promote(self, rfc, candidate, version, message):
        """Approve, publish and activate a candidate."""
        rfc = schema.selection(rfc, candidate)
        version = schema.version((version or "").strip())
        message = _message(message)
        published = published_versions(self.store, rfc)
        if published and schema.version_key(version) <= schema.version_key(published[-1]):
            raise AdminError(f"Version must be newer than {published[-1]}.")
        if version in release_versions(self.store, rfc):
            raise AdminError("That version number has already been used; choose another.")
        record_validation(self.store, rfc, candidate, approve=True, notes=message)
        try:
            promote(self.store, rfc, candidate, version)
        except AdminError as error:
            raise AdminError(
                f"Approval was recorded, but publishing failed. Try again with a new version. {error}"
            ) from error
        try:
            activate(self.store, rfc, version)
        except AdminError as error:
            raise AdminError(
                f"Release {version} is published and visible on TEEHR Hub, but activation failed. "
                f"Use 'Activate newest release' to retry. {error}"
            ) from error

    def activate(self, rfc, version):
        activate(self.store, rfc, version)

    def rollback(self, rfc, version, reason):
        return rollback(self.store, rfc, version, reason=_message(reason))
