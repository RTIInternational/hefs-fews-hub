import io
import os
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hefs_fews_hub import dashboard_funcs as core


def plugin_archive(entries=None) -> bytes:
    entries = entries or {"ohdPlugins/hefsplugins.jar": b"new plugins"}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class FakeS3:
    def __init__(self, data: dict[str, bytes]):
        self.data = data
        self.prefixes: list[str] = []
        self.directory_requests: list[str] = []
        self.requests: list[str] = []
        self.reads: list[str] = []
        self.read_error: Exception | None = None
        self.missing_size = False
        self.list_error: Exception | None = None
        self.download_error: Exception | None = None
        self.active_downloads = 0
        self.max_active_downloads = 0
        self._download_lock = threading.Lock()

    def list_objects(self, prefix: str) -> list[core.S3Object]:
        self.prefixes.append(prefix)
        if self.list_error:
            raise self.list_error
        return [
            core.S3Object(key, None if self.missing_size else len(content))
            for key, content in self.data.items() if key.startswith(prefix)
        ]

    def read(self, key: str) -> bytes:
        self.reads.append(key)
        if self.read_error:
            raise self.read_error
        return self.data[key]

    def download(self, key: str, target: Path) -> None:
        self.requests.append(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._download_lock:
            self.active_downloads += 1
            self.max_active_downloads = max(self.max_active_downloads, self.active_downloads)
        try:
            if self.download_error:
                target.write_bytes(b"partial")
                raise self.download_error
            target.write_bytes(self.data[key])
        finally:
            with self._download_lock:
                self.active_downloads -= 1

    def download_directory(self, prefix: str, target: Path, on_file=None) -> None:
        self.directory_requests.append(prefix)
        for key in self.data:
            if not key.startswith(prefix) or key.endswith("/"):
                continue
            relative = Path(key[len(prefix):])
            if (
                relative == Path(core.PATCH_JAR_NAME)
                or relative == core.PLUGINS_DIR
                or core.PLUGINS_DIR in relative.parents
                or relative == core.OHD_MODEL_LINK
                or core.OHD_MODEL_LINK in relative.parents
            ):
                continue
            self.download(key, target / relative)
            if on_file is not None:
                on_file(core.display_filename(relative) or "a configuration file")


class ProvisioningFixture(unittest.TestCase):
    def setUp(self) -> None:
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.home = Path(work.name)
        self.base = self.home / "downloads"
        self.desktop = self.home / "Desktop"
        self.runtime = self.home / "FEWS runtime"
        self.java = self.runtime / "linux/jre/bin/java"
        self.java.parent.mkdir(parents=True)
        self.java.write_text("#!/bin/bash\nexit 0\n")
        self.java.chmod(0o700)
        for name in ("fews-splash.jpg", "Delft_FEWS.jar"):
            (self.runtime / name).touch()
        self.key = "HEFS_FEWS/ABRFC/Config/region.xml"
        self.region_properties_key = "HEFS_FEWS/ABRFC/region.properties"
        self.old_ohd_key = "HEFS_FEWS/ABRFC/Models/ohd/old-plugin.jar"
        self.old_plugins_key = "HEFS_FEWS/ABRFC/ohdPlugins/old-plugin.jar"
        self.old_patch_key = f"HEFS_FEWS/ABRFC/{core.PATCH_JAR_NAME}"
        self.s3 = FakeS3({
            self.key: b"<region/>",
            self.region_properties_key: b"local=true",
            self.old_ohd_key: b"old linked plugins",
            self.old_plugins_key: b"old root plugins",
            self.old_patch_key: b"old patch",
            "HEFS_FEWS/MARFC/Config/other.xml": b"<other/>",
            core.PLUGIN_ARCHIVE_KEY: plugin_archive(),
            core.PATCH_JAR_KEY: b"new FEWS patch",
        })
        self.events: list[core.Progress] = []
        disk_usage = patch.object(core.shutil, "disk_usage", return_value=SimpleNamespace(free=10**10))
        self.addCleanup(disk_usage.stop)
        disk_usage.start()

    def install(self, rfc: str = "ABRFC") -> core.SetupResult:
        return core.install_fews_standalone(
            str(self.base), rfc, source=self.s3, fews_root=self.runtime,
            desktop=self.desktop, report=self.events.append,
        )

    def assert_failed(self, phase: core.Phase, detail: str) -> core.SetupError:
        with self.assertLogs(core.logger, "ERROR"), self.assertRaisesRegex(core.SetupError, detail) as failure:
            self.install()
        self.assertEqual(failure.exception.phase, phase)
        self.assertNotIn(core.Phase.COMPLETE, [event.phase for event in self.events])
        self.assertFalse((self.desktop / "ABRFC.desktop").exists())
        self.assertFalse((self.base / "ABRFC").exists())
        self.assertFalse(list(self.base.glob(".hefs-*")))
        return failure.exception


class ProvisioningTests(ProvisioningFixture):
    def test_phase_order_file_counts_and_summary(self):
        from itertools import groupby

        def report(event: core.Progress):
            self.events.append(event)
            if event.phase is core.Phase.COMPLETE:
                shortcut = self.desktop / "ABRFC.desktop"
                self.assertTrue(shortcut.is_file())
                self.assertEqual((self.base / "ABRFC/Config/region.xml").read_bytes(), b"<region/>")

        result = core.install_fews_standalone(
            str(self.base), "ABRFC", source=self.s3, fews_root=self.runtime,
            desktop=self.desktop, report=report,
        )
        self.assertEqual([phase for phase, _ in groupby(event.phase for event in self.events)], list(core.Phase))
        downloads = [event for event in self.events if event.file_number]
        self.assertEqual([(event.file_number, event.total) for event in downloads], [
            (number, 4) for number in range(1, 5)
        ])
        self.assertEqual({event.filename for event in downloads}, {
            "Config/region.xml", "region.properties", "OHD plugins archive", "FEWS patch JAR",
        })
        self.assertEqual(
            (result.rfc, result.destination, result.file_count, result.shortcut, result.warnings),
            ("ABRFC", self.base / "ABRFC", 4, self.desktop / "ABRFC.desktop", ()),
        )
        region = self.base / "ABRFC"
        self.assertEqual((region / "Config/region.xml").read_bytes(), b"<region/>")
        self.assertEqual((region / core.PATCH_JAR_NAME).read_bytes(), b"new FEWS patch")
        self.assertEqual((region / "ohdPlugins/hefsplugins.jar").read_bytes(), b"new plugins")
        link = region / "Models/ohd"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), "../ohdPlugins")
        self.assertNotIn(self.old_ohd_key, self.s3.requests)
        self.assertNotIn(self.old_plugins_key, self.s3.requests)
        self.assertNotIn(self.old_patch_key, self.s3.requests)
        self.assertEqual(set(self.s3.requests), {
            self.key, self.region_properties_key, core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        })
        self.assertEqual(self.s3.prefixes, [
            "HEFS_FEWS/ABRFC/", core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        ])
        self.assertEqual(self.s3.directory_requests, ["HEFS_FEWS/ABRFC/"])
        self.assertEqual(sorted(self.base.iterdir()), [self.base / core.SHARED_CACHE_DIR, result.destination])
        self.assertEqual(list(self.desktop.iterdir()), [result.shortcut])
        self.assertTrue((region / core.PATCH_JAR_NAME).is_symlink())
        self.assertTrue((region / core.PLUGINS_DIR).is_symlink())
        self.assertEqual(result.source_label, "legacy HEFS_FEWS/ABRFC/ (deprecated; removal planned February 2027)")

    def test_listing_failure(self):
        self.s3.list_error = RuntimeError("internal failure")
        self.assert_failed(core.Phase.LISTING, "Could not list")
        self.assertEqual(self.s3.requests, [])

    def test_directory_creation_failure(self):
        with patch.object(core.tempfile, "TemporaryDirectory", side_effect=PermissionError):
            self.assert_failed(core.Phase.DIRECTORIES, "prepare")
        self.assertEqual(self.s3.requests, [])

    def test_download_failure_redacts_exception_and_cleans_partial(self):
        secrets = ("AKIAEXAMPLE123456789", "test-session-secret",
                   "https://example.invalid/?X-Amz-Signature=mocked-signature", "password=not-real")
        original = subprocess.CalledProcessError(1, secrets, stderr=" ".join(secrets))
        self.s3.download_error = original
        log = self.home / "logs" / "dashboard.log"
        core.set_up_logger(log)
        handler = next(h for h in core.logger.handlers if getattr(h, "baseFilename", None) == str(log))
        self.addCleanup(handler.close)
        self.addCleanup(core.logger.removeHandler, handler)
        with patch.object(self.s3, "download_directory", side_effect=original):
            with self.assertRaisesRegex(core.SetupError, "Could not download the RFC configuration tree") as failure:
                self.install()
        self.assertIs(failure.exception.__cause__.__cause__, original)
        text = log.read_text()
        self.assertRegex(text, r"\d{4}-\d{2}-\d{2}")
        self.assertIn("CalledProcessError (code=1)", text)
        self.assertIn("in download", text)
        for secret in secrets:
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, str(failure.exception))
            self.assertNotIn(secret, repr(self.events))
        self.assertEqual(list(self.base.iterdir()), [])
        self.assertFalse(self.desktop.exists())
        self.assertNotIn(core.Phase.COMPLETE, [event.phase for event in self.events])
        self.s3.download_error = None
        self.events.clear()
        self.assertEqual(self.install().rfc, "ABRFC")

    def test_verification_failure(self):
        def wrong_size(_key, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"")

        with patch.object(self.s3, "download", side_effect=wrong_size):
            self.assert_failed(core.Phase.VERIFY, "Config/region.xml")

    def test_missing_shared_object_fails_before_downloads(self):
        del self.s3.data[core.PLUGIN_ARCHIVE_KEY]
        self.assert_failed(core.Phase.LISTING, "Required S3 object is missing")
        self.assertEqual(self.s3.requests, [])

    def test_invalid_plugin_archive_is_rejected_and_staging_is_removed(self):
        self.s3.data[core.PLUGIN_ARCHIVE_KEY] = b"not a zip file"
        self.assert_failed(core.Phase.VERIFY, "Could not extract the OHD plugins archive")

    def test_plugin_archive_rejects_traversal_paths(self):
        self.s3.data[core.PLUGIN_ARCHIVE_KEY] = plugin_archive({
            "ohdPlugins/../../escape.txt": b"not allowed",
        })
        self.assert_failed(core.Phase.VERIFY, "archive contains an invalid path")
        self.assertFalse((self.home / "escape.txt").exists())

    def test_extraction_space_is_checked_after_download(self):
        disk_space = [SimpleNamespace(free=10**10), SimpleNamespace(free=1)]
        with patch.object(core.shutil, "disk_usage", side_effect=disk_space):
            self.assert_failed(core.Phase.VERIFY, "Insufficient free storage to extract")

    def test_ohd_link_replaces_staged_legacy_directory(self):
        region = self.home / "staged-region"
        plugins = region / core.PLUGINS_DIR
        plugins.mkdir(parents=True)
        (plugins / "new-plugin.jar").write_bytes(b"new")
        legacy = region / core.OHD_MODEL_LINK
        legacy.mkdir(parents=True)
        (legacy / "old-plugin.jar").write_bytes(b"old")

        core._install_ohd_link(region)

        self.assertTrue(legacy.is_symlink())
        self.assertEqual(os.readlink(legacy), "../ohdPlugins")
        self.assertEqual(legacy.resolve(), plugins.resolve())
        self.assertFalse((plugins / "old-plugin.jar").exists())

    def test_downloads_are_bounded_and_parallel(self):
        barrier = threading.Barrier(2)
        active = 0
        maximum = 0
        lock = threading.Lock()
        original_download = self.s3.download

        def wait_for_peer(key, target):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            try:
                barrier.wait(timeout=3)
                original_download(key, target)
            finally:
                with lock:
                    active -= 1

        with patch.object(self.s3, "download", side_effect=wait_for_peer):
            self.install()
        self.assertGreaterEqual(maximum, 2)
        self.assertLessEqual(maximum, core.DOWNLOAD_WORKERS)

    def test_shortcut_creation_failure(self):
        with patch.object(core.os, "link", side_effect=PermissionError):
            self.assert_failed(core.Phase.SHORTCUT, "create or verify")

    def test_shortcut_validation_failure(self):
        with patch.object(core, "_desktop_text", return_value="[broken]\n"), patch.object(
            core, "_validate_desktop", side_effect=core.ActionableError("Invalid desktop entry")
        ):
            self.assert_failed(core.Phase.SHORTCUT, "Invalid desktop entry")
        self.assertEqual(list(self.desktop.iterdir()), [])

    def test_existing_configuration_is_not_touched_and_matching_shortcut_is_reused(self):
        result = self.install()
        before = result.shortcut.stat()
        self.events.clear()
        requests = self.s3.requests.copy()
        with self.assertLogs(core.logger, "ERROR"), self.assertRaisesRegex(core.SetupError, "already exists"):
            self.install()
        self.assertEqual(self.s3.requests, requests)
        self.assertEqual((result.destination / "Config/region.xml").read_bytes(), b"<region/>")
        self.assertEqual(core._install_desktop(result), "reused")
        self.assertEqual(result.shortcut.stat().st_ino, before.st_ino)
        self.assertEqual(result.shortcut.stat().st_mtime_ns, before.st_mtime_ns)

    def test_existing_shortcut_is_not_overwritten(self):
        self.desktop.mkdir()
        shortcut = self.desktop / "ABRFC.desktop"
        shortcut.write_text("keep me")
        with self.assertLogs(core.logger, "ERROR"), self.assertRaisesRegex(core.SetupError, "Move the existing"):
            self.install()
        self.assertEqual(shortcut.read_text(), "keep me")
        self.assertFalse((self.base / "ABRFC").exists())

    def test_concurrent_start_is_rejected(self):
        entered = threading.Event()
        release = threading.Event()
        list_objects = self.s3.list_objects

        def wait_for_release(prefix):
            entered.set()
            self.assertTrue(release.wait(3))
            return list_objects(prefix)

        with (
            patch.object(self.s3, "list_objects", side_effect=wait_for_release),
            core.futures.ThreadPoolExecutor(max_workers=1) as pool,
        ):
            first = pool.submit(self.install)
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaisesRegex(core.SetupError, "already running"):
                    self.install("MARFC")
            finally:
                release.set()
            self.assertEqual(first.result(3).rfc, "ABRFC")
        self.assertEqual(self.s3.prefixes, [
            "HEFS_FEWS/ABRFC/", core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        ])


class DestinationTests(ProvisioningFixture):
    def test_destination_precedence_and_home_fallback(self):
        with patch.dict(os.environ, {"HOME": str(self.home), core.DESTINATION_ENV: str(self.home / "env")}):
            self.assertEqual(core.resolve_destination("~/user", "~/configured"), self.home / "user")
            self.assertEqual(core.resolve_destination("", "~/configured"), self.home / "configured")
            self.assertEqual(core.resolve_destination(), self.home / "env")
            os.environ[core.DESTINATION_ENV] = ""
            self.assertEqual(core.resolve_destination(), self.home)

    def test_settings_file(self):
        self.assertEqual(core.read_configured_destination(self.home), "")
        (self.home / "hefs_fews_dashboard.json").write_text('{"download_dir": "/data/fews"}')
        self.assertEqual(core.read_configured_destination(self.home), "/data/fews")

    def test_writable_and_creatable(self):
        self.base.mkdir()
        core.validate_destination(self.base)
        new = self.base / "new" / "nested"
        core.validate_destination(new)
        self.assertEqual(list(new.iterdir()), [])

    def test_file_instead_of_directory(self):
        self.base.touch()
        self.assert_failed(core.Phase.DESTINATION, "is a file")
        self.assertEqual(self.s3.prefixes, [])
        self.assertEqual(self.s3.requests, [])

    def test_non_writable_destination(self):
        with patch.object(core.tempfile, "TemporaryFile", side_effect=PermissionError):
            self.assert_failed(core.Phase.DESTINATION, "writable")
        self.assertEqual(self.s3.prefixes, [])
        self.assertEqual(self.s3.requests, [])

    def test_insufficient_space_blocks_transfers(self):
        with patch.object(core.shutil, "disk_usage", return_value=SimpleNamespace(free=1)):
            self.assert_failed(core.Phase.DESTINATION, "Insufficient free storage")
        storage = next(event.storage for event in self.events if event.storage)
        self.assertEqual(storage.available, 1)
        known_bytes = sum(len(self.s3.data[key]) for key in (
            self.key, self.region_properties_key, core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        ))
        self.assertEqual(storage.required, known_bytes + max(
            core.MIN_STORAGE_MARGIN, (known_bytes + 19) // 20,
        ))
        self.assertEqual(self.s3.requests, [])

    def test_space_equal_to_estimate_is_sufficient(self):
        known_bytes = sum(len(self.s3.data[key]) for key in (
            self.key, self.region_properties_key, core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        ))
        required = known_bytes + max(core.MIN_STORAGE_MARGIN, (known_bytes + 19) // 20)
        with patch.object(core.shutil, "disk_usage", return_value=SimpleNamespace(free=required)):
            self.assertEqual(self.install().file_count, 4)
        self.assertEqual(set(self.s3.requests), {
            self.key, self.region_properties_key, core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        })

    def test_unknown_metadata_reports_estimate_and_warning(self):
        self.s3.missing_size = True
        result = self.install()
        storage = next(event.storage for event in self.events if event.storage)
        self.assertIn("Estimated required: at least 64.0 MiB", storage.describe())
        self.assertIn("metadata was incomplete", result.warnings[0])
        self.assertGreater(storage.available, storage.required)


class AwsCliSourceTests(unittest.TestCase):
    @patch.object(subprocess, "run")
    def test_listing_uses_current_bucket_prefix_and_accepts_unavailable_size(self, run):
        key = "HEFS_FEWS/ABRFC/Config/region.xml"
        run.return_value.stdout = ('{"Contents": [{"Key": "' + key + '", "Size": 8}, '
                                   '{"Key": "HEFS_FEWS/ABRFC/metadata.xml"}]}').encode()
        source = core.AwsCliSource()
        self.assertEqual(source.list_objects("HEFS_FEWS/ABRFC/"), [
            core.S3Object(key, 8), core.S3Object("HEFS_FEWS/ABRFC/metadata.xml", None),
        ])
        self.assertEqual(run.call_args.args[0], [
            "aws", "s3api", "list-objects-v2", "--bucket", core.BUCKET_NAME,
            "--prefix", "HEFS_FEWS/ABRFC/", "--output", "json",
        ])
        source.download(key, Path("/local/file.part"))
        self.assertEqual(run.call_args.args[0][3], f"s3://{core.BUCKET_NAME}/{key}")
        self.assertTrue(run.call_args.kwargs["check"])

    @patch.object(subprocess, "Popen")
    def test_recursive_download_uses_one_cli_process_and_reports_files(self, popen):
        key = "HEFS_FEWS/ABRFC/Config/region.xml"
        process = SimpleNamespace(
            stdout=io.StringIO(f"download: s3://{core.BUCKET_NAME}/{key} to /local/ABRFC/Config/region.xml\n"),
            wait=lambda: 0,
        )
        popen.return_value = process
        completed: list[str] = []

        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "ABRFC"
            core.AwsCliSource().download_directory("HEFS_FEWS/ABRFC/", target, completed.append)

        command = popen.call_args.args[0]
        self.assertEqual(command[:5], [
            "aws", "s3", "cp", f"s3://{core.BUCKET_NAME}/HEFS_FEWS/ABRFC/", str(target),
        ])
        self.assertIn("--recursive", command)
        self.assertIn("--exclude", command)
        self.assertIn(core.PATCH_JAR_NAME, command)
        self.assertIn("ohdPlugins/*", command)
        self.assertIn("Models/ohd/*", command)
        self.assertEqual(completed, ["Config/region.xml"])
