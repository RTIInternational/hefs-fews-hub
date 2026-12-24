import asyncio
import json
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import panel as pn
from ipyleaflet import GeoJSON, Map
from jupyter_core.paths import jupyter_config_dir
from panel.pane import IPyWidget

from hefs_fews_hub import dashboard_funcs as provisioning

pn.extension("ipywidgets", sizing_mode="stretch_width")

ASSETS = Path(__file__).parent
ACCENT_BASE_COLOR = "#5d6d7e"
SOURCE_OPTIONS = {
    "Releases": "releases",
    "Staging candidates": "staging",
    f"Legacy HEFS_FEWS (deprecated, removal {provisioning.LEGACY_REMOVAL})": provisioning.LEGACY_CHANNEL,
}


class Dashboard:
    """One Panel session; the provisioning service owns no widget state."""

    def __init__(
        self, configured_dir: str = "", *, install: Callable[..., provisioning.SetupResult] | None = None,
        source: provisioning.ObjectSource | None = None,
    ):
        self.configured_dir = configured_dir
        self._install = install or provisioning.install_fews_standalone
        self._source = source
        self._active = False
        self._ready: provisioning.SetupResult | None = None
        self._package_ready = False
        self._tasks: set[asyncio.Task[None]] = set()
        self.rfc = pn.widgets.Select(name="RFC configuration", options=list(provisioning.RFC_IDS), value="MARFC")
        self.channel = pn.widgets.Select(name="Configuration source", options=SOURCE_OPTIONS, value="releases")
        self.package = pn.widgets.Select(name="Package (staging candidate or release)", options=[])
        self.refresh = pn.widgets.Button(name="Refresh packages")
        self.package_info = pn.widgets.TextAreaInput(name="Selected package", disabled=True, rows=6)
        self.destination = pn.widgets.TextInput(name="Base download directory (blank uses default)")
        self.replace = pn.widgets.Checkbox(
            name="Replace the existing local RFC configuration (it is moved to a timestamped backup)",
            visible=False,
        )
        self.download = pn.widgets.Button(name="Download Configs", button_type="primary", disabled=True)
        self.launch = pn.widgets.Button(name="Launch FEWS", disabled=True)
        self.bar = pn.indicators.Progress(visible=False, active=False, styles={"height": "15px"})
        self.status = pn.pane.Alert("Select an RFC to begin.", alert_type="light")
        self.storage = pn.widgets.TextAreaInput(name="Destination and storage", disabled=True, rows=4)
        self.detail = pn.widgets.TextAreaInput(name="Progress and setup details", disabled=True, rows=7)
        self.stages = pn.pane.Markdown()
        self.launch_status = pn.pane.Alert("", alert_type="info", visible=False)
        self.rfc.param.watch(self._selection_changed, "value")
        self.channel.param.watch(self._selection_changed, "value")
        self.package.param.watch(self._package_changed, "value")
        self.destination.param.watch(self._inputs_changed, "value")
        self.refresh.on_click(self.refresh_packages)
        self.download.on_click(self.provision)
        self.launch.on_click(self.launch_ready)
        self._inputs_changed()
        self._schedule(self.refresh_packages)

    def _schedule(self, function: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Run package discovery in the background when a Panel event loop is available."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # Not served yet; create_dashboard() schedules discovery on load.
        task: asyncio.Task[None] = loop.create_task(function())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def settle(self) -> None:
        """Wait for background package discovery (used by tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks))

    def _selection(self) -> tuple[str, str, str, str]:
        package = self.package.value if self.channel.value in provisioning.PACKAGE_CHANNELS else ""
        return self.rfc.value, self.channel.value, package or "", self.destination.value or ""

    def _update_download(self) -> None:
        legacy = self.channel.value == provisioning.LEGACY_CHANNEL
        self.download.disabled = self._active or not (legacy or self._package_ready)

    def _selection_changed(self, _event=None) -> None:
        if self._active:
            return
        self._package_ready = False
        self.package.options = []
        self.package.value = None
        self._inputs_changed()
        self._schedule(self.refresh_packages)

    def _package_changed(self, _event=None) -> None:
        if self._active:
            return
        self._package_ready = False
        self._inputs_changed()
        self._schedule(self.load_manifest)

    async def refresh_packages(self, _event=None) -> None:
        if self._active:
            return
        rfc, channel = self.rfc.value, self.channel.value
        self._package_ready = False
        self._update_download()
        if channel == provisioning.LEGACY_CHANNEL:
            self.package.options = []
            self.package.disabled = self.refresh.disabled = True
            self.package_info.value = (
                f"Legacy per-file copy from HEFS_FEWS/{rfc}/. This source is deprecated and "
                f"will be removed in {provisioning.LEGACY_REMOVAL}. Prefer staging or releases."
            )
            return
        self.package.disabled = self.refresh.disabled = True
        self.package_info.value = f"Searching S3 for {channel} packages..."
        try:
            found = await asyncio.to_thread(provisioning.list_packages, rfc, channel, self._source)
        except Exception as error:  # noqa: BLE001 - background discovery must report every failure.
            if (rfc, channel) == (self.rfc.value, self.channel.value):
                provisioning.log_failure("Could not list configuration packages", error)
                self.package_info.value = (
                    str(error) if isinstance(error, provisioning.ActionableError)
                    else "Could not list packages. Check AWS access and select Refresh packages."
                )
            return
        finally:
            self.package.disabled = self.refresh.disabled = self._active
        if (rfc, channel) != (self.rfc.value, self.channel.value):
            return  # A newer selection superseded this listing.
        if not found:
            self.package.options = []
            self.package_info.value = (
                f"No {channel} packages are available for {rfc}. Choose another source or RFC."
            )
            return
        if self.package.options == found and self.package.value in found:
            await self.load_manifest()
            return
        self.package.options = found
        if self.package.value != found[0]:
            self.package.value = found[0]  # The watcher loads the manifest.
        else:
            await self.load_manifest()

    async def load_manifest(self) -> None:
        rfc, channel, package, _ = self._selection()
        if self._active or not package:
            return
        self._package_ready = False
        self._update_download()
        self.package_info.value = "Reading manifest.json..."
        try:
            info, archive = await asyncio.to_thread(
                provisioning.inspect_package, rfc, channel, package, self._source,
            )
        except Exception as error:  # noqa: BLE001 - background manifest reads must report every failure.
            if (rfc, channel, package) == self._selection()[:3]:
                provisioning.log_failure("Could not read the package manifest", error)
                self.package_info.value = (
                    str(error) if isinstance(error, provisioning.ActionableError)
                    else "Could not read the package manifest. Check AWS access and retry."
                )
            return
        if (rfc, channel, package) != self._selection()[:3]:
            return
        size = provisioning.human_size(archive.size) if archive.size is not None else "unknown"
        self.package_info.value = f"{info.describe()}\nconfig.zip size: {size}"
        self._package_ready = True
        self._update_download()

    def _message(self, text: str, kind: str) -> None:
        self.status.object = text
        self.status.alert_type = kind

    def _inputs_changed(self, _event=None) -> None:
        if self._active:
            return
        self._reset()
        self.replace.value = False
        self.replace.visible = False
        self._message("Ready to provision the selected RFC.", "light")
        self._show_destination()

    def _show_destination(self) -> None:
        try:
            path = provisioning.resolve_destination(self.destination.value or "", self.configured_dir)
        except (provisioning.ActionableError, OSError, RuntimeError, ValueError):
            self.storage.value = "Cannot resolve the destination. Enter a valid directory."
            return
        try:
            free = provisioning.human_size(provisioning.destination_free_space(path))
        except OSError:
            free = "unknown; will be checked before downloading"
        self.storage.value = f"Destination: {path}\nAvailable: {free}\nEstimated required: after S3 listing"

    def _reset(self) -> None:
        self._ready = None
        self.launch.disabled = True
        self.launch_status.visible = False
        self.launch_status.object = ""
        self.detail.value = ""
        self.bar.value = 0
        self.bar.visible = False
        self.bar.active = False
        self._update_download()
        self._show_stages()

    def _show_stages(
        self, current: provisioning.Phase | None = None, *,
        failed: provisioning.Phase | None = None, done: bool = False,
    ) -> None:
        phases = tuple(provisioning.Phase)
        current_index = phases.index(current) if current is not None else -1
        lines = []
        for index, phase in enumerate(phases):
            if phase is failed:
                status = "Failed"
            elif done or index < current_index or (failed is not None and index == current_index):
                status = "Done"
            elif index == current_index:
                status = "In progress"
            else:
                status = "Pending"
            lines.append(f"{index + 1}. {phase.value} - **{status}**")
        self.stages.object = "### Setup stages\n\n" + "\n".join(lines)

    def _show_progress(self, event: provisioning.Progress) -> None:
        phase_number = tuple(provisioning.Phase).index(event.phase) + 1
        self._message(f"In progress - Step {phase_number}/8: {event.phase.value}.", "info")
        if not event.file_number and event.storage is None:
            self._show_stages(event.phase)
        if event.storage is not None:
            self.storage.value = event.storage.describe()
        if event.file_number:
            filename = f"\n{event.filename}" if event.filename else ""
            self.detail.value = f"Downloading file {event.file_number} of {event.total}.{filename}"
            self.bar.value = (event.file_number - 1) * 100 // event.total
        else:
            self.detail.value = ""
            if event.phase is not provisioning.Phase.DOWNLOAD:
                self.bar.value = -1

    async def provision(self, _event=None) -> None:
        if self._active or self.download.disabled:
            return
        selection = self._selection()
        rfc, channel, package, destination = selection
        replace_existing = bool(self.replace.visible and self.replace.value)
        self._reset()
        self._message("Ready to provision the selected RFC.", "light")
        self._show_destination()
        self._active = True
        self._set_inputs_disabled(True)
        self.bar.value = -1
        self.bar.visible = self.bar.active = True
        updates: asyncio.Queue[provisioning.Progress | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def report(update: provisioning.Progress) -> None:
            loop.call_soon_threadsafe(updates.put_nowait, update)

        def run() -> provisioning.SetupResult:
            try:
                return self._install(
                    destination, rfc, channel=channel, package_id=package, replace_existing=replace_existing,
                    configured_dir=self.configured_dir, report=report,
                )
            finally:
                loop.call_soon_threadsafe(updates.put_nowait, None)

        operation = asyncio.create_task(asyncio.to_thread(run))
        current = provisioning.Phase.SELECTION
        try:
            while (event := await updates.get()) is not None:
                current = event.phase
                self._show_progress(event)
            result = await operation
        except provisioning.SetupError as error:
            if error.needs_confirmation:
                self._message("Confirmation required - this RFC already exists locally.", "warning")
                self.detail.value = (
                    f"{error}\nTo continue, tick the replace option and select Download Configs again."
                )
                self.replace.value = False
                self.replace.visible = True
            else:
                self._message(f"Failed - {error.phase.value}.", "danger")
                self.detail.value = str(error)
            self._show_stages(current, failed=error.phase)
            self.bar.value = 0
            self.bar.visible = False
        else:
            # Do not enable launch for stale inputs, including events queued by the browser.
            if selection == self._selection():
                self._ready = result
                self.launch.disabled = False
            if result.warnings:
                self._message("Configuration setup completed with warnings.", "warning")
            else:
                self._message("Configuration setup completed successfully.", "success")
            self.detail.value = "\n".join((
                f"Configuration: {result.rfc}", f"Source: {result.source_label}",
                f"Local destination: {result.destination}", f"Files verified: {result.file_count}",
                f"Shortcut: {result.shortcut}", *result.notes, *result.warnings,
            ))
            self.replace.value = False
            self.replace.visible = False
            self._show_stages(provisioning.Phase.COMPLETE, done=True)
            self.bar.value = 100
        finally:
            self._active = False
            self.bar.active = False
            self._set_inputs_disabled(False)

    def _set_inputs_disabled(self, disabled: bool) -> None:
        self.rfc.disabled = self.channel.disabled = self.destination.disabled = disabled
        self.replace.disabled = disabled
        packages = self.channel.value in provisioning.PACKAGE_CHANNELS
        self.package.disabled = self.refresh.disabled = disabled or not packages
        self._update_download()

    async def launch_ready(self, _event=None) -> None:
        result = self._ready
        if result is None or self.launch.disabled:
            return
        self.launch.disabled = True
        self.launch_status.visible = True
        self.launch_status.alert_type = "info"
        self.launch_status.object = "Requesting FEWS launch..."

        def started() -> None:
            if self._ready is result:
                self.launch_status.object = "FEWS process started. Confirm the selected configuration in Desktop."

        try:
            await provisioning.launch_fews(result, started)
            if self._ready is result:
                self.launch_status.object = "FEWS process exited. Check Desktop to confirm the configuration opened."
        except provisioning.ActionableError as error:
            if self._ready is result:
                self.launch_status.alert_type = "danger"
                self.launch_status.object = str(error)
        finally:
            if self._ready is result:
                self.launch.disabled = False

    def map_pane(self):
        def select_rfc(event, feature, **kwargs):
            rfc = feature["properties"].get("BASIN_ID")
            if not self._active and rfc in provisioning.RFC_IDS:
                self.rfc.value = rfc

        try:
            geojson = json.loads((ASSETS / "geo/rfc_boundaries.geojson").read_text(encoding="utf-8"))
            layer = GeoJSON(data=geojson, hover_style={"color": "red", "dashArray": "0", "fillOpacity": 0.6})
            leaflet = Map(center=(38.80, -99.14), zoom=4)
            leaflet.add(layer)
            leaflet.layout.height = "100%"
            leaflet.layout.width = "100%"
            layer.on_click(select_rfc)
            return IPyWidget(leaflet, sizing_mode="stretch_both", min_height=500)
        except (OSError, ValueError, RuntimeError) as error:
            provisioning.log_failure("Could not load the RFC map", error)
            return pn.pane.Alert("The map could not be loaded. Use the RFC dropdown instead.", alert_type="warning")

    def view(self):
        return pn.Column(
            self.map_pane(), pn.Row(self.rfc, self.channel), pn.Row(self.package, self.refresh),
            self.package_info, self.destination, self.storage, self.replace,
            pn.Row(self.download, self.launch), self.status, self.bar, self.detail, self.launch_status,
            self.stages,
        )


def create_dashboard():
    try:
        provisioning.set_up_logger(Path.home() / ".local/state/hefs-fews-hub/hefs_fews_config_panel.log")
    except OSError as error:
        provisioning.log_failure("Could not open dashboard file log; using server logging", error)
    settings_warning = ""
    try:
        configured = provisioning.read_configured_destination(Path(jupyter_config_dir()))
    except (OSError, ValueError, provisioning.ActionableError) as error:
        provisioning.log_failure("Could not read dashboard settings", error)
        configured = ""
        settings_warning = "Dashboard settings could not be read. Fix the settings file or enter a destination."
    dashboard = Dashboard(configured)
    pn.state.onload(dashboard.refresh_packages)
    layout = dashboard.view()
    if settings_warning:
        layout.insert(0, pn.pane.Alert(settings_warning, alert_type="warning"))
    return pn.template.FastListTemplate(
        site="HEFS-FEWS", title="Exploration System Dashboard v0.2",
        logo=str(ASSETS / "images/CIROHLogo_200x200.png"),
        header_background=ACCENT_BASE_COLOR, accent_base_color=ACCENT_BASE_COLOR, main=[layout],
    )


if pn.state.served:
    create_dashboard().servable()
