import hashlib
import io
import json
import os
import stat
import subprocess
import unittest
import zipfile
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hefs_fews_hub import dashboard_funcs as core
from tests.test_provisioning import ProvisioningFixture

CONFIG_ENTRIES = {
    "Config/": None,
    "Config/RegionConfigFiles/Explorer.xml": b"<explorer/>",
    "Import/": None,
    "Import/readme.txt": b"import",
    "Models/": None,
    "Models/snow/run.sh": b"#!/bin/bash\n",
    "Models/ohd/bin/old-plugin.jar": b"old plugin from package",
    "clientConfig.xml": b"<client/>",
    "sa_global.properties": b"REGION=test",
}


def config_zip(entries=None, executable=("Models/snow/run.sh",)) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in (CONFIG_ENTRIES if entries is None else entries).items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            if content is None:
                info.external_attr = (stat.S_IFDIR | 0o755) << 16
                archive.writestr(info, b"")
            else:
                mode = 0o755 if name in executable else 0o644
                info.external_attr = (stat.S_IFREG | mode) << 16
                archive.writestr(info, content)
    return buffer.getvalue()


def manifest(rfc: str, candidate: str, archive: bytes, **changes) -> bytes:
    document = {
        "schema_version": 1, "rfc": rfc.lower(), "candidate_id": candidate, "status": "staged",
        "build": {"created_at": "2026-12-24T14:17:26+00:00"},
        "package": {"format": "zip", "required_entries": list(core.REQUIRED_ENTRIES)},
        "artifact": {"filename": "config.zip", "sha256": hashlib.sha256(archive).hexdigest()},
        "validation": {"migration_package_verified": True, "migration_acceptance_passed": True},
    }
    document.update(changes)
    return json.dumps(document).encode()


class PackageFixture(ProvisioningFixture):
    candidate = "legacy-abrfc-20261224T141415Z"

    def add_package(self, rfc="ABRFC", candidate=None, channel="staging", archive=None, **changes):
        candidate = candidate or self.candidate
        archive = config_zip() if archive is None else archive
        prefix = core.package_prefix(rfc, channel, candidate)
        self.s3.data[prefix + "config.zip"] = archive
        self.s3.data[prefix + "manifest.json"] = manifest(rfc, candidate, archive, **changes)
        return prefix

    def setUp(self) -> None:
        super().setUp()
        self.prefix = self.add_package()

    def install_package(self, rfc="ABRFC", candidate=None, channel="staging", **kwargs) -> core.SetupResult:
        return core.install_fews_standalone(
            str(self.base), rfc, channel=channel, package_id=candidate or self.candidate,
            source=self.s3, fews_root=self.runtime, desktop=self.desktop, report=self.events.append,
            **kwargs,
        )

    def assert_package_failed(self, phase: core.Phase, detail: str, **kwargs) -> core.SetupError:
        with self.assertLogs(core.logger, "ERROR"), self.assertRaisesRegex(core.SetupError, detail) as failure:
            self.install_package(**kwargs)
        self.assertEqual(failure.exception.phase, phase)
        self.assertNotIn(core.Phase.COMPLETE, [event.phase for event in self.events])
        self.assertFalse((self.base / "ABRFC").exists())
        self.assertFalse((self.desktop / "ABRFC.desktop").exists())
        self.assertFalse(list(self.base.glob(".hefs-*")))
        return failure.exception


class DiscoveryTests(PackageFixture):
    def test_lists_complete_candidates_newest_first(self):
        self.add_package(candidate="legacy-abrfc-20261225T000000Z")
        self.s3.data[core.package_prefix("ABRFC", "staging", "incomplete") + "config.zip"] = b"zip"
        self.s3.data["configs/abrfc/staging/"] = b""
        with self.assertLogs(core.logger, "WARNING"):
            found = core.list_packages("ABRFC", "staging", self.s3)
        self.assertEqual(found, ["legacy-abrfc-20261225T000000Z", self.candidate])
        self.assertEqual(self.s3.prefixes, ["configs/abrfc/staging/"])

    def test_no_releases_and_legacy_needs_no_listing(self):
        self.assertEqual(core.list_packages("ABRFC", "releases", self.s3), [])
        self.assertEqual(core.list_packages("ABRFC", "legacy", self.s3), [])
        self.assertEqual(self.s3.prefixes, ["configs/abrfc/releases/"])

    def test_invalid_selection(self):
        for args in (("abrfc", "staging"), ("ABRFC", "latest"), ("ABRFC", "../x")):
            with self.subTest(args=args), self.assertRaises(core.ActionableError):
                core.list_packages(*args, source=self.s3)
        self.assertEqual(self.s3.prefixes, [])

    def test_manifest_summary_before_download(self):
        info, archive = core.inspect_package("ABRFC", "staging", self.candidate, self.s3)
        self.assertEqual(archive.key, self.prefix + "config.zip")
        self.assertEqual(info.status, "staged")
        self.assertIn(f"Package: staging/{self.candidate}", info.describe())
        self.assertEqual(self.s3.requests, [])


class PackageInstallTests(PackageFixture):
    def test_package_provisioning_end_to_end(self):
        self.add_package(validation={"migration_package_verified": False, "previous_cloud_testing": True})
        result = self.install_package()
        self.assertEqual([phase for phase, _ in groupby(e.phase for e in self.events)], list(core.Phase))
        self.assertEqual([(e.file_number, e.total) for e in self.events if e.file_number], [(1, 3), (2, 3), (3, 3)])
        self.assertEqual(self.s3.reads, [self.prefix + "manifest.json"])
        self.assertEqual(sorted(self.s3.requests), sorted([
            self.prefix + "config.zip", core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        ]))
        region = self.base / "ABRFC"
        for entry in core.REQUIRED_ENTRIES:
            self.assertTrue((region / entry.rstrip("/")).exists(), entry)
        self.assertEqual((region / "Config/RegionConfigFiles/Explorer.xml").read_bytes(), b"<explorer/>")
        self.assertTrue(os.access(region / "Models/snow/run.sh", os.X_OK))
        self.assertFalse(os.access(region / "clientConfig.xml", os.X_OK))
        self.assertEqual(os.readlink(region / core.OHD_MODEL_LINK), "../ohdPlugins")
        self.assertEqual((region / "Models/ohd/hefsplugins.jar").read_bytes(), b"new plugins")
        self.assertFalse((region / "Models/ohd/bin/old-plugin.jar").exists())
        self.assertEqual((region / core.PATCH_JAR_NAME).read_bytes(), b"new FEWS patch")
        self.assertTrue(str((region / core.PLUGINS_DIR).resolve()).startswith(str(self.base / core.SHARED_CACHE_DIR)))
        self.assertFalse((region / "config.zip").exists())
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), [core.SHARED_CACHE_DIR, "ABRFC"])
        self.assertEqual(result.source_label, f"staging/{self.candidate}")
        self.assertEqual(result.file_count, 5 + 2)  # Models/ohd entries are replaced by shared plugins.
        self.assertEqual(result.warnings, ("Package validation not yet passed: migration_package_verified.",))
        self.assertTrue(result.shortcut.is_file())
        self.assertIn("downloaded to", result.notes[0])

    def test_shared_resources_are_reused_when_switching_rfc(self):
        self.add_package("MARFC", "marfc-1")
        first = self.install_package()
        self.events.clear()
        second = self.install_package("MARFC", "marfc-1")
        self.assertEqual(self.s3.requests.count(core.PLUGIN_ARCHIVE_KEY), 1)
        self.assertEqual(self.s3.requests.count(core.PATCH_JAR_KEY), 1)
        self.assertEqual([(e.file_number, e.total) for e in self.events if e.file_number], [(1, 1)])
        self.assertTrue(all("reused from" in note for note in second.notes))
        for name in (core.PLUGINS_DIR, Path(core.PATCH_JAR_NAME)):
            self.assertEqual((first.destination / name).resolve(), (second.destination / name).resolve())

    def test_changed_shared_object_gets_new_cache_entry_without_breaking_old_links(self):
        first = self.install_package()
        old_target = (first.destination / core.PATCH_JAR_NAME).resolve()
        self.s3.data[core.PATCH_JAR_KEY] = b"newer FEWS patch"
        self.add_package("MARFC", "marfc-1")
        second = self.install_package("MARFC", "marfc-1")
        self.assertEqual(self.s3.requests.count(core.PATCH_JAR_KEY), 2)
        self.assertEqual(old_target.read_bytes(), b"new FEWS patch")
        self.assertEqual((second.destination / core.PATCH_JAR_NAME).read_bytes(), b"newer FEWS patch")

    def test_damaged_cache_is_reported_not_deleted(self):
        self.install_package()
        entry = next((self.base / core.SHARED_CACHE_DIR / "fews").iterdir())
        (entry / core.PATCH_JAR_NAME).write_bytes(b"tampered")
        self.add_package("MARFC", "marfc-1")
        with self.assertLogs(core.logger, "ERROR"), self.assertRaisesRegex(core.SetupError, "cache .* incomplete"):
            self.install_package("MARFC", "marfc-1")
        self.assertEqual((entry / core.PATCH_JAR_NAME).read_bytes(), b"tampered")
        self.assertFalse((self.base / "MARFC").exists())

    def test_release_channel(self):
        self.add_package(candidate="1.0.0", channel="releases", candidate_id="legacy-abrfc-1", status="released")
        result = self.install_package(candidate="1.0.0", channel="releases")
        self.assertEqual(result.source_label, "releases/1.0.0")
        self.assertEqual(result.warnings, ())


class PackageFailureTests(PackageFixture):
    def test_missing_manifest_or_archive(self):
        for name in ("manifest.json", "config.zip"):
            with self.subTest(name=name):
                self.setUp()
                del self.s3.data[self.prefix + name]
                self.assert_package_failed(core.Phase.LISTING, f"no {name}")
                self.assertEqual(self.s3.requests, [])

    def test_invalid_manifests(self):
        archive = config_zip()
        cases = {
            "not valid JSON": b"{",
            "unsupported schema": manifest("ABRFC", self.candidate, archive, schema_version=2),
            "different RFC": manifest("MARFC", self.candidate, archive),
            "selected staging candidate": manifest("ABRFC", "other", archive),
            "SHA-256 checksum": manifest("ABRFC", self.candidate, archive, artifact={"filename": "config.zip"}),
            "package description": manifest(
                "ABRFC", self.candidate, archive, package={"required_entries": ["../Config/"]}
            ),
        }
        for detail, data in cases.items():
            with self.subTest(detail=detail):
                self.s3.data[self.prefix + "manifest.json"] = data
                self.events.clear()
                self.assert_package_failed(core.Phase.LISTING, detail)
        self.assertEqual(self.s3.requests, [])

    def test_manifest_read_failure_hides_details(self):
        self.s3.read_error = subprocess.CalledProcessError(1, ["aws"], stderr="AKIASECRET")
        error = self.assert_package_failed(core.Phase.LISTING, "Could not read the package manifest")
        self.assertNotIn("AKIASECRET", str(error))

    def test_checksum_mismatch_publishes_nothing(self):
        self.s3.data[self.prefix + "config.zip"] = config_zip({**CONFIG_ENTRIES, "clientConfig.xml": b"changed"})
        self.assert_package_failed(core.Phase.VERIFY, "SHA-256")
        self.assertFalse((self.base / core.SHARED_CACHE_DIR).exists())

    def test_corrupt_zip(self):
        self.add_package(archive=b"not a zip")
        self.assert_package_failed(core.Phase.VERIFY, "Could not open or extract config.zip")

    def test_missing_required_entry(self):
        entries = {k: v for k, v in CONFIG_ENTRIES.items() if not k.startswith("Import/")}
        self.add_package(archive=config_zip(entries))
        self.assert_package_failed(core.Phase.VERIFY, r"missing required entries: Import/\.")

    def test_extra_directory_level_is_rejected(self):
        self.add_package(archive=config_zip({f"nwrfc/{k}": v for k, v in CONFIG_ENTRIES.items()}))
        self.assert_package_failed(core.Phase.VERIFY, "missing required entries")

    def test_unsafe_archive_entries(self):
        link = zipfile.ZipInfo("Config/link.xml")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for name, detail in (("../escape.txt", "invalid path"), ("/abs.txt", "invalid path"), (link, "regular files")):
            with self.subTest(name=name):
                buffer = io.BytesIO(config_zip())
                with zipfile.ZipFile(buffer, "a") as archive:
                    archive.writestr(name, b"/etc/passwd")
                self.add_package(archive=buffer.getvalue())
                self.events.clear()
                self.assert_package_failed(core.Phase.VERIFY, detail)
        self.assertFalse((self.home / "escape.txt").exists())

    def test_insufficient_space_for_extraction(self):
        disk = [SimpleNamespace(free=10**10), SimpleNamespace(free=1)]
        with patch.object(core.shutil, "disk_usage", side_effect=disk):
            self.assert_package_failed(core.Phase.VERIFY, "Insufficient free storage to extract the configuration")

    def test_missing_shared_resource(self):
        del self.s3.data[core.PATCH_JAR_KEY]
        self.assert_package_failed(core.Phase.LISTING, "Required S3 object is missing")
        self.assertEqual(self.s3.requests, [])

    def test_missing_package_id(self):
        self.assert_package_failed(core.Phase.SELECTION, "Select an available configuration package", candidate=" ")
        self.assertEqual(self.s3.prefixes, [])


class ExistingConfigurationTests(PackageFixture):
    def setUp(self) -> None:
        super().setUp()
        self.existing = self.base / "ABRFC"
        (self.existing / "Config").mkdir(parents=True)
        (self.existing / "user-notes.txt").write_text("keep")

    def test_requires_confirmation_before_any_transfer(self):
        with self.assertLogs(core.logger, "ERROR"), self.assertRaisesRegex(core.SetupError, "Confirm replacement") as error:
            self.install_package()
        self.assertTrue(error.exception.needs_confirmation)
        self.assertEqual(error.exception.phase, core.Phase.DESTINATION)
        self.assertEqual(self.s3.prefixes, [])
        self.assertEqual((self.existing / "user-notes.txt").read_text(), "keep")

    def test_confirmed_replacement_moves_existing_to_backup(self):
        result = self.install_package(replace_existing=True)
        backups = list(self.base.glob("ABRFC.backup-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "user-notes.txt").read_text(), "keep")
        self.assertTrue((result.destination / "clientConfig.xml").is_file())
        self.assertFalse((result.destination / "user-notes.txt").exists())
        self.assertIn(f"Previous configuration moved to {backups[0]}", result.notes)

    def test_failed_replacement_restores_original(self):
        with (
            patch.object(core.os, "link", side_effect=PermissionError),
            self.assertLogs(core.logger, "ERROR"),
            self.assertRaises(core.SetupError),
        ):
            self.install_package(replace_existing=True)
        self.assertEqual((self.existing / "user-notes.txt").read_text(), "keep")
        self.assertEqual(list(self.base.glob("ABRFC.backup-*")), [])


class AwsCliReadOnlyTests(unittest.TestCase):
    @patch.object(subprocess, "run")
    def test_manifest_read_and_etag_listing_are_read_only(self, run):
        run.return_value.stdout = b'{"Contents": [{"Key": "shared/a.jar", "Size": 3, "ETag": "\\"abc\\""}]}'
        source = core.AwsCliSource()
        self.assertEqual(source.list_objects("shared/"), [core.S3Object("shared/a.jar", 3, '"abc"')])
        run.return_value.stdout = b"{}"
        self.assertEqual(source.read("configs/x/manifest.json"), b"{}")
        self.assertEqual(run.call_args.args[0], [
            "aws", "s3", "cp", f"s3://{core.BUCKET_NAME}/configs/x/manifest.json", "-", "--only-show-errors",
        ])
