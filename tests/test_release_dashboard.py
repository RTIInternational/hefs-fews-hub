import json
import unittest
from unittest.mock import patch

from tools.release_admin import schema
from tools.release_admin.activate_release import activate
from tools.release_admin.rollback_release import published_versions, rollback
from tools.release_admin.storage import AdminError, AwsStore
from tools.release_dashboard.controller import ReleaseController
from tools.release_dashboard.demo import DEMO_RFC as RFC, demo_store

try:
    from tools.release_dashboard.app import ReleaseDashboard
except ImportError:
    ReleaseDashboard = None

OLD, NEW = "2026.01.15", "2026.03.02"
NEW_CANDIDATE = "demo-abrfc-march"
STAGING = f"configs/{RFC}/staging/{NEW_CANDIDATE}/"
RELEASE = f"configs/{RFC}/releases/{NEW}/"
LATEST = f"configs/{RFC}/latest.json"
PASSED = dict.fromkeys(schema.CATEGORIES, "passed")


class RollbackTests(unittest.TestCase):
    def setUp(self):
        self.store = demo_store()
        self.controller = ReleaseController(self.store)

    def test_rollback_removes_release_and_returns_candidate_to_testing(self):
        staged_zip = self.store.data[STAGING + "config.zip"]
        deleted = []
        original = self.store.delete

        def delete(key):
            deleted.append(key)
            original(key)

        with patch.object(self.store, "delete", side_effect=delete):
            result = rollback(self.store, RFC, NEW, reason="bad workflow")
        self.assertEqual(deleted[0], RELEASE + "manifest.json")
        self.assertEqual(result["restored_version"], OLD)
        self.assertEqual(self.store.list_keys(RELEASE), [RELEASE + "reservation.json"])
        self.assertEqual(published_versions(self.store, RFC), [OLD])
        snapshot = self.controller.load(RFC)
        self.assertEqual(snapshot.active, OLD)
        candidate = snapshot.candidates[NEW_CANDIDATE]
        self.assertEqual(candidate.status, "Rolled back")
        self.assertEqual(set(candidate.tests.values()), {"pending"})
        self.assertEqual(candidate.history[-1]["notes"], "bad workflow")
        self.assertEqual(self.store.data[STAGING + "config.zip"], staged_zip)
        with self.assertRaisesRegex(AdminError, "used"):
            self.controller.promote(RFC, NEW_CANDIDATE, NEW, "again")
        self.controller.commit(RFC, NEW_CANDIDATE, PASSED, "retested")
        self.controller.promote(RFC, NEW_CANDIDATE, "2026.03.02.1", "fixed")
        self.assertEqual(self.controller.load(RFC).active, "2026.03.02.1")

    def test_only_newest_release_and_dry_run_writes_nothing(self):
        before = self.store.data.copy()
        with self.assertRaisesRegex(AdminError, "newest"):
            rollback(self.store, RFC, OLD, reason="no")
        rollback(self.store, RFC, NEW, reason="preview", dry_run=True)
        self.assertEqual(self.store.data, before)

    def test_bad_previous_release_or_staging_copy_stops_before_any_change(self):
        for key in (f"configs/{RFC}/releases/{OLD}/config.zip", STAGING + "config.zip"):
            with self.subTest(key=key):
                store = demo_store()
                store.data[key] = b"damaged"
                before = store.data.copy()
                with self.assertRaisesRegex(AdminError, "SHA-256"):
                    rollback(store, RFC, NEW, reason="broken")
                self.assertEqual(store.data, before)

    def test_only_release_can_be_rolled_back(self):
        rollback(self.store, RFC, NEW, reason="one")
        result = rollback(self.store, RFC, OLD, reason="two")
        self.assertIsNone(result["restored_version"])
        snapshot = self.controller.load(RFC)
        self.assertEqual((snapshot.releases, snapshot.active), ([], None))
        # A history that passed through "no active release" still accepts activations.
        self.controller.commit(RFC, NEW_CANDIDATE, PASSED, "retested")
        self.controller.promote(RFC, NEW_CANDIDATE, "2026.04.01", "back")
        self.assertEqual(activate(self.store, RFC, "2026.04.01", dry_run=True)["previous_version"], "2026.04.01")

    def test_interrupted_rollback_can_be_finished(self):
        for failing in ("manifest.json", "config.zip"):
            with self.subTest(failing=failing):
                store = demo_store()
                original = store.delete

                def delete(key):
                    if key == RELEASE + failing:
                        raise AdminError("interrupted")
                    original(key)

                with patch.object(store, "delete", side_effect=delete), self.assertRaises(AdminError):
                    rollback(store, RFC, NEW, reason="broken")
                controller = ReleaseController(store)
                self.assertEqual(controller.load(RFC).unfinished, [NEW])
                with self.assertRaisesRegex(AdminError, "rolled back" if failing == "manifest.json" else "missing"):
                    activate(store, RFC, NEW)
                rollback(store, RFC, NEW, reason="finish")
                self.assertEqual(controller.load(RFC).unfinished, [])
                self.assertEqual(store.list_keys(RELEASE), [RELEASE + "reservation.json"])
                self.assertEqual(len(json.loads(store.data[LATEST])["history"]), 3)

    def test_rollback_retry_after_pointer_failure_resets_candidate_once(self):
        original = self.store.put

        def put(key, data, *, etag=None):
            if key == LATEST:
                raise AdminError("interrupted")
            original(key, data, etag=etag)

        with patch.object(self.store, "put", side_effect=put), self.assertRaises(AdminError):
            rollback(self.store, RFC, NEW, reason="broken")
        self.assertIn(RELEASE + "manifest.json", self.store.data)
        rollback(self.store, RFC, NEW, reason="broken")
        history = json.loads(self.store.data[STAGING + "validation.json"])["history"]
        self.assertEqual([item["type"] for item in history].count("rollback"), 1)

    @patch("tools.release_admin.storage.subprocess.run")
    def test_aws_delete_targets_one_object(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = ""
        AwsStore("test-bucket").delete("some/key")
        self.assertEqual(
            run.call_args.args[0][:7],
            ["aws", "s3api", "delete-object", "--bucket", "test-bucket", "--key", "some/key"],
        )


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.store = demo_store()
        self.controller = ReleaseController(self.store)
        self.candidate = "demo-abrfc-new"

    def test_commit_is_one_write_and_needs_message_and_change(self):
        for changes, message in ((PASSED, " "), ({}, "nothing"), (PASSED, "x" * 201)):
            with self.subTest(message=message[:10]), self.assertRaises(AdminError):
                self.controller.commit(RFC, self.candidate, changes, message)
        with patch.object(self.store, "put", wraps=self.store.put) as put:
            self.controller.commit(RFC, self.candidate, PASSED, "all good")
        self.assertEqual(put.call_count, 1)
        self.assertEqual(self.controller.load(RFC).candidates[self.candidate].status, "Ready")

    def test_promote_requires_passing_tests_and_newer_version(self):
        before = self.store.data.copy()
        with self.assertRaisesRegex(AdminError, "five"):
            self.controller.promote(RFC, self.candidate, "2099.01.01", "early")
        with self.assertRaisesRegex(AdminError, "newer"):
            self.controller.promote(RFC, self.candidate, "2026.02.01", "old")
        self.assertEqual(self.store.data, before)

    def test_activation_failure_reports_published_release(self):
        self.controller.commit(RFC, self.candidate, PASSED, "all good")
        version = self.controller.suggest_version(RFC)
        with patch("tools.release_dashboard.controller.activate", side_effect=AdminError("boom")):
            with self.assertRaisesRegex(AdminError, "published.*activation failed"):
                self.controller.promote(RFC, self.candidate, version, "ship")
        snapshot = self.controller.load(RFC)
        self.assertEqual((snapshot.releases[0][0], snapshot.active), (version, NEW))
        self.controller.activate(RFC, version)
        self.assertEqual(self.controller.load(RFC).active, version)


@unittest.skipIf(ReleaseDashboard is None, "Panel is not installed")
class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = demo_store()
        self.ui = ReleaseDashboard(ReleaseController(self.store), demo=True)
        self.ui.view()
        await self.ui.refresh()

    async def test_rollback_needs_reason_and_second_click(self):
        before = self.store.data.copy()
        self.ui.ask_rollback()
        self.assertIsNone(self.ui.pending_action)
        self.ui.reason.value = "bad output"
        self.ui.ask_rollback()
        self.assertEqual(self.store.data, before)
        self.ui.cancel()
        await self.ui.confirm()
        self.assertEqual(self.store.data, before)
        self.ui.ask_rollback()
        await self.ui.confirm()
        self.assertEqual(published_versions(self.store, RFC), [OLD])
        self.assertEqual(self.ui.alert.alert_type, "success")

    async def test_test_commit_and_promote_flow(self):
        self.ui.candidate.value = "demo-abrfc-new"
        self.assertTrue(self.ui.promote_button.disabled)
        for widget in self.ui.results.values():
            widget.value = "passed"
        await self.ui.commit()
        self.assertEqual(self.ui.results["fews_startup"].value, "passed")
        self.ui.message.value = "all tests passed"
        await self.ui.commit()
        self.assertFalse(self.ui.promote_button.disabled)
        self.ui.promote_message.value = "ship it"
        version = self.ui.version.value
        self.ui.ask_promote()
        self.assertNotIn(version, published_versions(self.store, RFC))
        await self.ui.confirm()
        self.assertEqual(self.ui.snapshot.active, version)
        self.assertEqual(self.ui.selected.status, "Released")


if __name__ == "__main__":
    unittest.main()
