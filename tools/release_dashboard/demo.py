"""In-memory stand-in for S3 with sample data, for practice and tests."""

import hashlib
import threading
from pathlib import Path

from tools.release_admin import schema
from tools.release_admin.storage import AdminError, Conflict

from .controller import ReleaseController

DEMO_RFC = "abrfc"


class DemoStore:
    bucket = "demo (in memory)"

    def __init__(self):
        self.data = {}
        self.lock = threading.RLock()

    def identity(self):
        return "demo-user"

    def list_keys(self, prefix):
        with self.lock:
            return sorted(key for key in self.data if key.startswith(prefix))

    def read(self, key, missing_ok=False):
        with self.lock:
            data = self.data.get(key)
            if data is None:
                if missing_ok:
                    return None
                raise AdminError(f"Missing object: {key}")
            return data, hashlib.sha256(data).hexdigest()

    def download(self, key, path, missing_ok=False):
        value = self.read(key, missing_ok)
        if value is None:
            return None
        Path(path).write_bytes(value[0])
        return value[1]

    def put(self, key, data, *, etag=None):
        with self.lock:
            existing = self.data.get(key)
            current = hashlib.sha256(existing).hexdigest() if existing is not None else None
            if current != etag:
                raise Conflict("Conditional write failed; the object changed or already exists.")
            self.data[key] = data

    def upload(self, key, path, *, etag=None):
        self.put(key, Path(path).read_bytes(), etag=etag)

    def delete(self, key):
        with self.lock:
            self.data.pop(key, None)

    def stage(self, rfc, candidate):
        archive = f"demo package {candidate}".encode()
        prefix = f"configs/{rfc}/staging/{candidate}/"
        self.put(prefix + "config.zip", archive)
        self.put(prefix + "manifest.json", schema.encode({
            "schema_version": 1, "rfc": rfc, "candidate_id": candidate, "status": "staged",
            "package": {"format": "zip", "required_entries": []},
            "artifact": {"filename": "config.zip", "sha256": hashlib.sha256(archive).hexdigest()},
        }))


def demo_store():
    store = DemoStore()
    controller = ReleaseController(store)
    passed = dict.fromkeys(schema.CATEGORIES, "passed")
    for candidate, version in (("demo-abrfc-january", "2026.01.15"), ("demo-abrfc-march", "2026.03.02")):
        store.stage(DEMO_RFC, candidate)
        controller.commit(DEMO_RFC, candidate, passed, "All acceptance tests passed (sample)")
        controller.promote(DEMO_RFC, candidate, version, "Sample release")
    store.stage(DEMO_RFC, "demo-abrfc-new")
    return store
