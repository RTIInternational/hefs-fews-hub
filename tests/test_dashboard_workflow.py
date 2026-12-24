import asyncio
import configparser
import os
import subprocess
import threading
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from hefs_fews_hub import dashboard_funcs as core
from hefs_fews_hub.panel_dashboard import Dashboard
from tests.test_packages import PackageFixture
from tests.test_provisioning import ProvisioningFixture


class DashboardWorkflowTests(ProvisioningFixture, unittest.IsolatedAsyncioTestCase):
    def dashboard(self, channel: str = core.LEGACY_CHANNEL) -> Dashboard:
        dashboard = Dashboard(str(self.base), source=self.s3, install=partial(
            core.install_fews_standalone, fews_root=self.runtime, desktop=self.desktop, source=self.s3
        ))
        dashboard.rfc.value = "ABRFC"
        dashboard.channel.value = channel
        return dashboard

    def assert_summary(self, dashboard, rfc, count, source=None):
        source = source or f"legacy HEFS_FEWS/{rfc}/ (deprecated; removal planned {core.LEGACY_REMOVAL})"
        self.assertEqual(dashboard.status.alert_type, "success")
        self.assertEqual(dashboard.status.object, "Configuration setup completed successfully.")
        self.assertEqual(dashboard.detail.value.splitlines()[:5], [
            f"Configuration: {rfc}", f"Source: {source}", f"Local destination: {self.base / rfc}",
            f"Files verified: {count}", f"Shortcut: {self.desktop / (rfc + '.desktop')}",
        ])
        self.assertEqual(
            [line.split(":")[0] for line in dashboard.detail.value.splitlines()[5:7]],
            ["OHD plugins archive", "FEWS patch JAR"],
        )
        self.assertFalse(dashboard.launch.disabled)
        self.assertEqual(dashboard.bar.value, 100)
        self.assertEqual(dashboard.stages.object.count("**Done**"), len(core.Phase))

    async def test_provision_select_again_and_launch_through_same_dashboard(self):
        self.base = self.home / """downloads 'quoted' $special% space"""
        record = self.home / "launch.args"
        self.java.write_text('#!/bin/bash\nprintf "%s\\0" "$PWD" "$@" > "$RECORD_FILE"\n')
        dashboard = self.dashboard()
        self.assertIn(str(self.base), dashboard.storage.value)
        self.assertTrue(dashboard.launch.disabled)
        self.assertIn("Available:", dashboard.storage.value)

        for rfc, paths in (
            ("ABRFC", ["Config/region.xml", "region.properties"]),
            ("MARFC", ["Config/other.xml"]),
        ):
            dashboard.rfc.value = rfc
            self.assertTrue(dashboard.launch.disabled)
            self.assertEqual(dashboard.detail.value, "")
            await dashboard.provision()
            self.assert_summary(dashboard, rfc, len(paths) + 2)
            for name in paths:
                self.assertEqual(
                    (self.base / rfc / name).read_bytes(), self.s3.data[f"HEFS_FEWS/{rfc}/{name}"]
                )
            entry = configparser.ConfigParser(interpolation=None)
            entry.read(self.desktop / f"{rfc}.desktop")
            self.assertEqual(entry["Desktop Entry"]["Path"].replace(r"\s", " "), str(self.base / rfc))
            self.assertEqual(entry["Desktop Entry"]["Exec"], "/bin/bash ./start_fews_standalone.sh")

            with patch.dict(os.environ, {"DISPLAY": ":93", "RECORD_FILE": str(record)}):
                await dashboard.launch_ready()
            self.assertIn("confirm", dashboard.launch_status.object)
            local = self.base / rfc
            self.assertEqual(record.read_bytes().decode().split("\0")[:-1], [
                str(local), f"-Dregion.home={local}", "-Xmx100m",
                f"-splash:{self.runtime}/fews-splash.jpg", f"-Djava.library.path={self.runtime}/linux",
                f"-XX:ErrorFile={local}/jvm-error.txt", "-XX:-UsePerfData", "-cp",
                f"{self.runtime}/*", "Delft.FEWS",
            ])
        self.assertEqual(self.s3.prefixes, [
            "HEFS_FEWS/ABRFC/", core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
            "HEFS_FEWS/MARFC/", core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        ])
        self.assertEqual(set(self.s3.requests), {
              self.key, self.region_properties_key, "HEFS_FEWS/MARFC/Config/other.xml",
            core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        })
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), [core.SHARED_CACHE_DIR, "ABRFC", "MARFC"])
        self.assertEqual(sorted(p.name for p in self.desktop.iterdir()), ["ABRFC.desktop", "MARFC.desktop"])

    async def test_visible_file_progress_and_no_launch_or_second_start_while_active(self):
        dashboard = self.dashboard()
        release = threading.Event()
        original = self.s3.download
        seen = asyncio.Event()

        def wait_at_first_file(key, target):
            if key == self.key and not release.wait(5):
                raise TimeoutError
            original(key, target)

        def mark_progress(event):
            if event.new.startswith("Downloading file "):
                seen.set()

        dashboard.detail.param.watch(mark_progress, "value")
        with patch.object(self.s3, "download", side_effect=wait_at_first_file):
            operation = asyncio.create_task(dashboard.provision())
            try:
                await asyncio.wait_for(seen.wait(), timeout=5)
                self.assertRegex(dashboard.detail.value, r"Downloading file \d of 4\.")
                self.assertIn("Step 5/8", dashboard.status.object)
                self.assertIn("Downloading configuration files - **In progress**", dashboard.stages.object)
                self.assertLess(dashboard.bar.value, 100)
                self.assertTrue(dashboard.download.disabled)
                self.assertTrue(dashboard.launch.disabled)
                await dashboard.provision()
                with patch.object(core, "launch_fews") as launch:
                    await dashboard.launch_ready()
                    launch.assert_not_called()
                self.assertEqual(self.s3.prefixes, [
                    "HEFS_FEWS/ABRFC/", core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
                ])
            finally:
                release.set()
                await operation
        self.assert_summary(dashboard, "ABRFC", 4)

    async def test_failed_download_then_second_config_works_and_clears_status(self):
        dashboard = self.dashboard()
        dashboard.destination.value = str(self.base)
        self.s3.download_error = InterruptedError("not for UI")
        with self.assertLogs(core.logger, "ERROR"):
            await dashboard.provision()
        self.assertEqual(dashboard.status.alert_type, "danger")
        self.assertIn("Downloading configuration files", dashboard.status.object)
        self.assertIn("Downloading configuration files - **Failed**", dashboard.stages.object)
        self.assertTrue(dashboard.launch.disabled)
        self.assertFalse(dashboard.download.disabled)
        self.assertEqual(list(self.base.iterdir()), [])
        self.assertFalse(self.desktop.exists())

        self.s3.download_error = None
        dashboard.rfc.value = "MARFC"
        self.assertEqual(dashboard.detail.value, "")
        self.assertEqual(dashboard.destination.value, str(self.base))
        await dashboard.provision()
        self.assert_summary(dashboard, "MARFC", 3)
        self.assertEqual(set(self.s3.requests), {
            self.key, "HEFS_FEWS/MARFC/Config/other.xml",
            core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        })

    async def test_metadata_warning_is_not_unconditional_success(self):
        dashboard = self.dashboard()
        self.s3.missing_size = True
        await dashboard.provision()
        self.assertEqual(dashboard.status.alert_type, "warning")
        self.assertIn("completed with warnings", dashboard.status.object)
        self.assertIn("metadata was incomplete", dashboard.detail.value)
        self.assertIn("Estimated required: at least", dashboard.storage.value)
        self.assertFalse(dashboard.launch.disabled)

    async def test_launch_failure_does_not_change_setup_status(self):
        dashboard = self.dashboard()
        await dashboard.provision()
        with (
            patch.dict(os.environ, {"DISPLAY": ":93"}),
            patch.object(asyncio, "create_subprocess_exec", side_effect=OSError("not for UI")),
            self.assertLogs(core.logger, "ERROR"),
        ):
            await dashboard.launch_ready()
        self.assert_summary(dashboard, "ABRFC", 4)
        self.assertEqual(dashboard.launch_status.alert_type, "danger")
        self.assertIn("Could not start FEWS", dashboard.launch_status.object)
        self.assertNotIn("not for UI", dashboard.launch_status.object)

    async def test_nonzero_fews_exit_is_not_a_successful_launch(self):
        dashboard = self.dashboard()
        self.java.write_text("#!/bin/bash\nexit 17\n")
        await dashboard.provision()
        with patch.dict(os.environ, {"DISPLAY": ":93"}), self.assertLogs(core.logger, "ERROR"):
            await dashboard.launch_ready()
        self.assertEqual(dashboard.launch_status.alert_type, "danger")
        self.assertIn("FEWS exited with code 17", dashboard.launch_status.object)

    async def test_selecting_same_local_configuration_twice_reports_collision(self):
        dashboard = self.dashboard()
        await dashboard.provision()
        self.assert_summary(dashboard, "ABRFC", 4)
        with self.assertLogs(core.logger, "ERROR"):
            await dashboard.provision()
        self.assertIn("already exists", dashboard.detail.value)
        self.assertTrue(dashboard.launch.disabled)
        self.assertFalse(dashboard.download.disabled)
        self.assertEqual(self.s3.prefixes, [
            "HEFS_FEWS/ABRFC/", core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY,
        ])


class WorkflowFailureTests(ProvisioningFixture):
    def test_invalid_selection_never_lists_or_writes(self):
        with self.assertLogs(core.logger, "ERROR"), self.assertRaises(core.SetupError) as error:
            self.install("../invalid")
        self.assertEqual(error.exception.phase, core.Phase.SELECTION)
        self.assertFalse(self.base.exists())
        self.assertFalse(self.desktop.exists())
        self.assertEqual(self.s3.prefixes, [])

    def test_empty_listing_is_not_a_configuration(self):
        self.s3.data.clear()
        self.assert_failed(core.Phase.LISTING, "No configuration files")
        self.assertEqual(self.s3.requests, [])

    def test_listed_object_disappears_before_download(self):
        with patch.object(self.s3, "download_directory", side_effect=FileNotFoundError):
            self.assert_failed(core.Phase.DOWNLOAD, "Could not download the RFC configuration tree")

    def test_missing_required_local_file_prevents_shortcut(self):
        verify = core._verify_files

        def remove_then_verify(stage, files):
            (stage / "Config/region.xml").unlink()
            verify(stage, files)

        with patch.object(core, "_verify_files", side_effect=remove_then_verify):
            self.assert_failed(core.Phase.VERIFY, "Missing downloaded file: Config/region.xml")

    def test_invalid_shortcut_target_prevents_completion(self):
        self.java.unlink()
        self.assert_failed(core.Phase.SHORTCUT, "launcher is missing")

    def test_display_resolution_is_unambiguous(self):
        result = self.install()
        with (
            patch.dict(os.environ, {"DISPLAY": ""}),
            patch.object(core.shutil, "which", return_value="/usr/bin/vncserver"),
            patch.object(core.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                [], 0, stdout="TurboVNC sessions:\nX DISPLAY #\tPROCESS ID\n:2\t\t711\n",
            )
            self.assertEqual(core._launch_environment(result)["DISPLAY"], ":2")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/vncserver", "-list"])
            run.return_value.stdout += ":3\t\t712\n"
            with self.assertRaisesRegex(core.ActionableError, "Open Desktop"):
                core._launch_environment(result)

    def test_cast_outside_staging_prefix_is_rejected(self):
        for key in ("HEFS_FEWS/ABRFC/../outside.xml", "HEFS_FEWS/MARFC/Config/other.xml"):
            with self.subTest(key=key), patch.object(
                self.s3, "list_objects", return_value=[core.S3Object(key, 4)]
            ):
                self.assert_failed(core.Phase.LISTING, "invalid relative|outside the selected")
        self.assertEqual(self.s3.requests, [])
        self.assertFalse(Path(self.base, "outside.xml").exists())


class DashboardPackageTests(PackageFixture, unittest.IsolatedAsyncioTestCase):
    async def dashboard(self, rfc: str = "ABRFC", channel: str = "staging") -> Dashboard:
        dashboard = Dashboard(str(self.base), source=self.s3, install=partial(
            core.install_fews_standalone, fews_root=self.runtime, desktop=self.desktop, source=self.s3
        ))
        dashboard.rfc.value = rfc
        dashboard.channel.value = channel
        await dashboard.settle()
        return dashboard

    async def test_discovers_newest_candidate_previews_manifest_then_provisions(self):
        self.add_package(candidate="legacy-abrfc-20250101T000000Z")
        dashboard = Dashboard(str(self.base), source=self.s3, install=partial(
            core.install_fews_standalone, fews_root=self.runtime, desktop=self.desktop, source=self.s3
        ))
        dashboard.rfc.value = "ABRFC"
        await dashboard.settle()
        self.assertEqual(dashboard.channel.value, "releases")
        self.assertTrue(dashboard.download.disabled)
        dashboard.channel.value = "staging"
        self.assertTrue(dashboard.download.disabled)
        await dashboard.settle()
        self.assertEqual(dashboard.package.options, [self.candidate, "legacy-abrfc-20250101T000000Z"])
        self.assertEqual(dashboard.package.value, self.candidate)
        self.assertIn(self.candidate, dashboard.package_info.value)
        self.assertIn("config.zip size:", dashboard.package_info.value)
        self.assertFalse(dashboard.download.disabled)

        await dashboard.provision()
        self.assertEqual(dashboard.status.alert_type, "success")
        lines = dashboard.detail.value.splitlines()
        self.assertEqual(lines[0], "Configuration: ABRFC")
        self.assertIn(self.candidate, lines[1])
        self.assertEqual(lines[1], f"Source: staging/{self.candidate}")
        self.assertFalse(dashboard.launch.disabled)
        for name in core.REQUIRED_ENTRIES:
            self.assertTrue((self.base / "ABRFC" / name).exists(), name)

    async def test_empty_releases_keep_download_disabled(self):
        dashboard = await self.dashboard(channel="releases")
        self.assertEqual(dashboard.package.options, [])
        self.assertIn("No releases packages are available for ABRFC", dashboard.package_info.value)
        self.assertTrue(dashboard.download.disabled)
        await dashboard.provision()
        self.assertEqual(self.s3.requests, [])

    async def test_invalid_manifest_keeps_download_disabled(self):
        self.s3.data[self.prefix + "manifest.json"] = b"{not json"
        with self.assertLogs(core.logger, "ERROR"):
            dashboard = await self.dashboard()
        self.assertIn("manifest", dashboard.package_info.value.lower())
        self.assertTrue(dashboard.download.disabled)

    async def test_existing_configuration_requires_confirmation_then_backs_up(self):
        existing = self.base / "ABRFC"
        existing.mkdir(parents=True)
        (existing / "user-notes.txt").write_text("keep")
        dashboard = await self.dashboard()
        self.assertFalse(dashboard.replace.visible)

        with self.assertLogs(core.logger, "ERROR"):
            await dashboard.provision()
        self.assertEqual(dashboard.status.alert_type, "warning")
        self.assertIn("Confirmation required", dashboard.status.object)
        self.assertTrue(dashboard.replace.visible)
        self.assertTrue(dashboard.launch.disabled)
        self.assertEqual(self.s3.requests, [])
        self.assertFalse(dashboard.download.disabled)

        dashboard.replace.value = True
        await dashboard.provision()
        self.assertEqual(dashboard.status.alert_type, "success")
        self.assertFalse(dashboard.replace.visible)
        backups = list(self.base.glob("ABRFC.backup-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "user-notes.txt").read_text(), "keep")
        self.assertTrue(any("Previous configuration moved to" in line for line in dashboard.detail.value.splitlines()))

    async def test_switching_rfc_reuses_shared_cache_and_clears_previous_package(self):
        self.add_package(rfc="MARFC", candidate="legacy-marfc-20261224T141415Z")
        dashboard = await self.dashboard()
        await dashboard.provision()
        self.assertEqual(dashboard.status.alert_type, "success")
        dashboard.rfc.value = "MARFC"
        self.assertEqual(dashboard.detail.value, "")
        self.assertTrue(dashboard.launch.disabled)
        await dashboard.settle()
        self.assertEqual(dashboard.package.value, "legacy-marfc-20261224T141415Z")
        await dashboard.provision()
        self.assertEqual(dashboard.status.alert_type, "success")
        self.assertIn("legacy-marfc-20261224T141415Z", dashboard.detail.value)
        self.assertEqual(
            [key for key in self.s3.requests if key.startswith("shared/")],
            [core.PLUGIN_ARCHIVE_KEY, core.PATCH_JAR_KEY],
        )
        self.assertIn("reused from", dashboard.detail.value)
