import hashlib
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hefs_fews_hub import dashboard_funcs
from hefs_fews_hub.release_admin import schema
from hefs_fews_hub.release_admin.activate_release import activate
from hefs_fews_hub.release_admin.promote_candidate import promote
from hefs_fews_hub.release_admin.storage import AdminError, AwsStore, Conflict
from hefs_fews_hub.release_admin.validate_candidate import record_validation


RFC = "abrfc"
CANDIDATE = "test-abrfc-20261224"
STAGING = f"configs/{RFC}/staging/{CANDIDATE}/"
VERSION = "2026.12.29"
RELEASE = f"configs/{RFC}/releases/{VERSION}/"
ARCHIVE = b"fixture package bytes"


def staging_manifest():
    return schema.encode({
        "schema_version": 1, "rfc": RFC, "candidate_id": CANDIDATE, "status": "staged",
        "package": {"format": "zip", "required_entries": []},
        "artifact": {"filename": "config.zip", "sha256": hashlib.sha256(ARCHIVE).hexdigest()},
        "validation": {"migration_acceptance_passed": False},
    })


class FixtureStore:
    def __init__(self):
        self.data = {STAGING + "manifest.json": staging_manifest(), STAGING + "config.zip": ARCHIVE}
        self.lock = threading.RLock()
        self.fail_key = None
        self.corrupt_download = None
        self.writes = []

    def identity(self):
        return "arn:aws:sts::123456789012:assumed-role/test/operator"

    def list_keys(self, prefix):
        with self.lock:
            return sorted(key for key in self.data if key.startswith(prefix))

    def read(self, key, missing_ok=False):
        with self.lock:
            data = self.data.get(key)
            if data is None:
                if missing_ok:
                    return None
                raise AdminError("Missing object")
            return data, hashlib.sha256(data).hexdigest()

    def download(self, key, path, missing_ok=False):
        value = self.read(key, missing_ok)
        if value is None:
            return None
        data, etag = value
        Path(path).write_bytes(b"corrupted" if self.corrupt_download == key else data)
        return etag

    def put(self, key, data, *, etag=None):
        with self.lock:
            if key == self.fail_key:
                raise AdminError("Injected interrupted upload")
            existing = self.data.get(key)
            current_etag = hashlib.sha256(existing).hexdigest() if existing is not None else None
            if (etag is None and existing is not None) or (etag is not None and current_etag != etag):
                raise Conflict("Conditional write failed")
            self.data[key] = data
            self.writes.append(key)

    def upload(self, key, path, *, etag=None):
        self.put(key, Path(path).read_bytes(), etag=etag)


def pass_tests(store):
    for category in schema.CATEGORIES:
        record_validation(store, RFC, CANDIDATE, category=category, result="passed", notes="checked")


def approve(store):
    pass_tests(store)
    record_validation(store, RFC, CANDIDATE, approve=True, notes="approved")


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.store = FixtureStore()

    def test_pending_and_failed_cannot_be_approved_and_history_is_retained(self):
        record_validation(self.store, RFC, CANDIDATE, result="pending", notes="not finished")
        for category in schema.CATEGORIES:
            record_validation(self.store, RFC, CANDIDATE, category=category, result="passed")
        record_validation(self.store, RFC, CANDIDATE, category=schema.CATEGORIES[-1], result="failed")
        with self.assertRaisesRegex(AdminError, "five"):
            record_validation(self.store, RFC, CANDIDATE, approve=True)
        data, _ = self.store.read(STAGING + "validation.json")
        record = json.loads(data)
        self.assertEqual(len(record["history"]), 7)
        self.assertFalse(record["approved"])
        self.assertEqual(record["history"][0]["actor"], self.store.identity())

    def test_retest_invalidates_approval_and_dry_run_does_not_write(self):
        approve(self.store)
        before = self.store.data.copy()
        preview = record_validation(self.store, RFC, CANDIDATE, category=schema.CATEGORIES[0], result="failed", dry_run=True)
        self.assertFalse(preview["approved"])
        self.assertEqual(before, self.store.data)
        record_validation(self.store, RFC, CANDIDATE, category=schema.CATEGORIES[0], result="failed")
        with self.assertRaisesRegex(AdminError, "approval"):
            promote(self.store, RFC, CANDIDATE, VERSION)

    def test_validation_update_detects_concurrent_write(self):
        record_validation(self.store, RFC, CANDIDATE, result="pending")
        original_put = self.store.put

        def race(key, data, *, etag=None):
            original_put(key, b"concurrent", etag=etag)
            original_put(key, data, etag=etag)

        with patch.object(self.store, "put", side_effect=race), self.assertRaises(Conflict):
            record_validation(self.store, RFC, CANDIDATE, result="pending")

    def test_invalid_missing_and_corrupt_metadata_are_rejected(self):
        for bad in (b"{}", b"{", schema.encode({"schema_version": 1, "rfc": "nwrfc"})):
            self.store.data[STAGING + "manifest.json"] = bad
            with self.subTest(bad=bad), self.assertRaises(AdminError):
                record_validation(self.store, RFC, CANDIDATE, result="pending")
        self.store.data[STAGING + "manifest.json"] = staging_manifest()
        del self.store.data[STAGING + "config.zip"]
        with self.assertRaisesRegex(AdminError, "missing"):
            record_validation(self.store, RFC, CANDIDATE, result="pending")


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.store = FixtureStore()
        approve(self.store)

    def test_publish_is_manifest_last_and_rollback_preserves_history(self):
        original = {key: value for key, value in self.store.data.items() if key.startswith(STAGING)}
        promote(self.store, RFC, CANDIDATE, VERSION)
        self.assertEqual(self.store.writes[-1], RELEASE + "manifest.json")
        self.assertEqual({key: value for key, value in self.store.data.items() if key.startswith(STAGING)}, original)
        self.assertEqual(dashboard_funcs.list_packages(RFC.upper(), "releases", self.dashboard_source()), [VERSION])
        second = "2026.12.29.1"
        promote(self.store, RFC, CANDIDATE, second)
        activate(self.store, RFC, VERSION)
        activate(self.store, RFC, second)
        result = activate(self.store, RFC, VERSION)
        self.assertEqual(result["previous_version"], second)
        self.assertEqual([item["version"] for item in result["history"]], [VERSION, second, VERSION])

    def dashboard_source(self):
        return SimpleNamespace(list_objects=lambda prefix: [
            dashboard_funcs.S3Object(key, len(self.store.data[key])) for key in self.store.list_keys(prefix)
        ])

    def test_missing_approval_and_changed_zip_do_not_publish(self):
        record_validation(self.store, RFC, CANDIDATE, category=schema.CATEGORIES[0], result="failed")
        with self.assertRaisesRegex(AdminError, "approval"):
            promote(self.store, RFC, CANDIDATE, VERSION)
        record_validation(self.store, RFC, CANDIDATE, category=schema.CATEGORIES[0], result="passed")
        record_validation(self.store, RFC, CANDIDATE, approve=True)
        self.store.data[STAGING + "config.zip"] = b"modified"
        with self.assertRaisesRegex(AdminError, "SHA-256"):
            promote(self.store, RFC, CANDIDATE, VERSION)
        self.assertEqual(self.store.list_keys(RELEASE), [])

    def test_promotion_uses_approved_snapshot_when_retest_occurs(self):
        original_upload = self.store.upload

        def retest_during_upload(key, path, *, etag=None):
            record_validation(self.store, RFC, CANDIDATE, category=schema.CATEGORIES[0], result="failed")
            return original_upload(key, path, etag=etag)

        with patch.object(self.store, "upload", side_effect=retest_during_upload):
            promote(self.store, RFC, CANDIDATE, VERSION)
        staged = json.loads(self.store.data[STAGING + "validation.json"])
        published = json.loads(self.store.data[RELEASE + "validation.json"])
        self.assertFalse(staged["approved"])
        self.assertTrue(published["approved"])
        activate(self.store, RFC, VERSION)

    def test_missing_or_malformed_validation_prevents_publication(self):
        del self.store.data[STAGING + "validation.json"]
        with self.assertRaisesRegex(AdminError, "missing"):
            promote(self.store, RFC, CANDIDATE, VERSION)
        self.store.data[STAGING + "validation.json"] = b"{}"
        with self.assertRaises(AdminError):
            promote(self.store, RFC, CANDIDATE, VERSION)

    def test_missing_staging_zip_prevents_publication(self):
        del self.store.data[STAGING + "config.zip"]
        with self.assertRaisesRegex(AdminError, "missing"):
            promote(self.store, RFC, CANDIDATE, VERSION)
        self.assertEqual(self.store.list_keys(RELEASE), [])

    def test_interruptions_and_copy_checksum_leave_release_invisible_and_reserved(self):
        for suffix in ("config.zip", "validation.json", "manifest.json"):
            with self.subTest(suffix=suffix):
                store = FixtureStore()
                approve(store)
                store.fail_key = RELEASE + suffix
                with self.assertRaises(AdminError):
                    promote(store, RFC, CANDIDATE, VERSION)
                self.assertIn(RELEASE + "reservation.json", store.data)
                self.assertNotIn(RELEASE + "manifest.json", store.data)
                source = SimpleNamespace(list_objects=lambda prefix: [
                    dashboard_funcs.S3Object(key, len(store.data[key])) for key in store.list_keys(prefix)
                ])
                with self.assertLogs(dashboard_funcs.logger, "WARNING"):
                    self.assertEqual(dashboard_funcs.list_packages(RFC.upper(), "releases", source), [])
                store.fail_key = None
                with self.assertRaisesRegex(AdminError, "already exists"):
                    promote(store, RFC, CANDIDATE, VERSION)
        self.store.corrupt_download = RELEASE + "config.zip"
        with self.assertRaisesRegex(AdminError, "SHA-256"):
            promote(self.store, RFC, CANDIDATE, VERSION)
        self.assertNotIn(RELEASE + "manifest.json", self.store.data)
        with self.assertRaises(AdminError):
            activate(self.store, RFC, VERSION)

    def test_duplicate_and_invalid_version_rejected(self):
        promote(self.store, RFC, CANDIDATE, VERSION)
        before = self.store.data.copy()
        with self.assertRaisesRegex(AdminError, "already exists"):
            promote(self.store, RFC, CANDIDATE, VERSION)
        self.assertEqual(self.store.data, before)
        for value in ("2026.02.29", "2026.12.29.0", "2026.12.29.01", "../x"):
            with self.subTest(value=value), self.assertRaises(AdminError):
                promote(self.store, RFC, CANDIDATE, value)

    def test_dry_runs_make_no_writes(self):
        before = self.store.data.copy()
        promote(self.store, RFC, CANDIDATE, VERSION, dry_run=True)
        self.assertEqual(self.store.data, before)
        promote(self.store, RFC, CANDIDATE, VERSION)
        before = self.store.data.copy()
        activate(self.store, RFC, VERSION, dry_run=True)
        self.assertEqual(self.store.data, before)

    def test_activation_rejects_tampered_snapshot_and_missing_package(self):
        promote(self.store, RFC, CANDIDATE, VERSION)
        snapshot = self.store.data[RELEASE + "validation.json"]
        self.store.data[RELEASE + "validation.json"] = b"{}"
        with self.assertRaisesRegex(AdminError, "checksum"):
            activate(self.store, RFC, VERSION)
        self.store.data[RELEASE + "validation.json"] = snapshot
        del self.store.data[RELEASE + "config.zip"]
        with self.assertRaisesRegex(AdminError, "missing"):
            activate(self.store, RFC, VERSION)

    def test_activation_rejects_changed_archive(self):
        promote(self.store, RFC, CANDIDATE, VERSION)
        self.store.data[RELEASE + "config.zip"] = b"changed"
        with self.assertRaisesRegex(AdminError, "SHA-256"):
            activate(self.store, RFC, VERSION)

    def test_activation_rejects_malformed_history(self):
        promote(self.store, RFC, CANDIDATE, VERSION)
        activate(self.store, RFC, VERSION)
        key = f"configs/{RFC}/latest.json"
        latest = json.loads(self.store.data[key])
        latest["history"][0]["previous_version"] = "2026.01.01"
        self.store.data[key] = schema.encode(latest)
        with self.assertRaisesRegex(AdminError, "history"):
            activate(self.store, RFC, VERSION)

    def test_competing_promotions_only_one_succeeds(self):
        barrier = threading.Barrier(2)
        original = self.store.list_keys

        def list_race(prefix):
            result = original(prefix)
            if prefix == RELEASE:
                barrier.wait(timeout=5)
            return result

        outcomes = []
        def run():
            try:
                promote(self.store, RFC, CANDIDATE, VERSION)
                outcomes.append("success")
            except AdminError:
                outcomes.append("conflict")

        with patch.object(self.store, "list_keys", side_effect=list_race):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
        self.assertCountEqual(outcomes, ["success", "conflict"])
        self.assertIn(RELEASE + "manifest.json", self.store.data)

    def test_competing_activations_only_one_succeeds(self):
        promote(self.store, RFC, CANDIDATE, VERSION)
        barrier = threading.Barrier(2)
        original = self.store.read
        key = f"configs/{RFC}/latest.json"

        def read_race(name, missing_ok=False):
            result = original(name, missing_ok)
            if name == key:
                barrier.wait(timeout=5)
            return result

        outcomes = []
        def run():
            try:
                activate(self.store, RFC, VERSION)
                outcomes.append("success")
            except AdminError:
                outcomes.append("conflict")

        with patch.object(self.store, "read", side_effect=read_race):
            threads = [threading.Thread(target=run) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
        self.assertCountEqual(outcomes, ["success", "conflict"])

    def test_concurrent_activation_update_does_not_replace_history(self):
        promote(self.store, RFC, CANDIDATE, VERSION)
        activate(self.store, RFC, VERSION)
        key = f"configs/{RFC}/latest.json"
        original_put = self.store.put

        def race(name, data, *, etag=None):
            competing = json.loads(self.store.data[key])
            competing["concurrent_update"] = True
            original_put(name, schema.encode(competing), etag=etag)
            original_put(name, data, etag=etag)

        with patch.object(self.store, "put", side_effect=race), self.assertRaises(Conflict):
            activate(self.store, RFC, VERSION)
        latest = json.loads(self.store.data[key])
        self.assertTrue(latest["concurrent_update"])
        self.assertEqual(len(latest["history"]), 1)


class AwsCliTests(unittest.TestCase):
    @patch("hefs_fews_hub.release_admin.storage.subprocess.run")
    def test_conditional_put_and_conflict(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        store = AwsStore("test-bucket")
        store.put("key", b"test")
        self.assertIn("--if-none-match", run.call_args.args[0])
        store.put("key", b"test", etag='"abc"')
        self.assertEqual(run.call_args.args[0][-4:-2], ["--if-match", '"abc"'])
        run.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="PreconditionFailed")
        with self.assertRaises(Conflict):
            store.put("key", b"test")

    @patch("hefs_fews_hub.release_admin.storage.subprocess.run")
    def test_multipart_completion_is_conditional(self, run):
        def response(args, **kwargs):
            operation = args[2]
            body = {
                "create-multipart-upload": {"UploadId": "upload-1"},
                "upload-part": {"ETag": '"part"'},
                "complete-multipart-upload": {},
            }[operation]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(body), stderr="")

        run.side_effect = response
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package"
            path.write_bytes(b"0123456789")
            with patch("hefs_fews_hub.release_admin.storage._SINGLE_PUT_LIMIT", 5), \
                    patch("hefs_fews_hub.release_admin.storage._MULTIPART_PART_SIZE", 3):
                AwsStore("test-bucket").upload("key", path)
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual([call[2] for call in calls], [
            "create-multipart-upload", "upload-part", "upload-part", "upload-part",
            "upload-part", "complete-multipart-upload",
        ])
        self.assertIn("--if-none-match", calls[-1])


if __name__ == "__main__":
    unittest.main()
