import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import panel as pn
from ipyleaflet import GeoJSON, Map
from jupyter_core.paths import jupyter_config_dir
from panel.pane import IPyWidget

from hefs_fews_hub import dashboard_funcs as provisioning

pn.extension("ipywidgets", sizing_mode="stretch_width")

ASSETS = Path(__file__).parent
ACCENT_BASE_COLOR = "#5d6d7e"


class Dashboard:
    """One Panel session; the provisioning service owns no widget state."""

    def __init__(
        self, configured_dir: str = "", *, install: Callable[..., provisioning.SetupResult] | None = None,
    ):
        self.configured_dir = configured_dir
        self._install = install or provisioning.install_fews_standalone
        self._active = False
        self._ready: provisioning.SetupResult | None = None
        self.rfc = pn.widgets.Select(name="RFC configuration", options=list(provisioning.RFC_IDS), value="MARFC")
        self.destination = pn.widgets.TextInput(name="Base download directory (blank uses default)")
        self.download = pn.widgets.Button(name="Download Configs", button_type="primary")
        self.launch = pn.widgets.Button(name="Launch FEWS", disabled=True)
        self.bar = pn.indicators.Progress(visible=False, active=False, styles={"height": "15px"})
        self.status = pn.pane.Alert("Select an RFC to begin.", alert_type="light")
        self.storage = pn.widgets.TextAreaInput(name="Destination and storage", disabled=True, rows=3)
        self.detail = pn.widgets.TextAreaInput(name="Progress and setup details", disabled=True, rows=5)
        self.stages = pn.pane.Markdown()
        self.launch_status = pn.pane.Alert("", alert_type="info", visible=False)
        self.rfc.param.watch(self._inputs_changed, "value")
        self.destination.param.watch(self._inputs_changed, "value")
        self.download.on_click(self.provision)
        self.launch.on_click(self.launch_ready)
        self._inputs_changed()

    def _message(self, text: str, kind: str) -> None:
        self.status.object = text
        self.status.alert_type = kind

    def _inputs_changed(self, _event=None) -> None:
        if self._active:
            return
        self._reset()
        self._message("Ready to provision the selected RFC.", "light")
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
        if self._active:
            return
        self._inputs_changed()
        self._active = True
        self.download.disabled = self.rfc.disabled = self.destination.disabled = True
        self.bar.value = -1
        self.bar.visible = self.bar.active = True
        rfc, destination = self.rfc.value, self.destination.value or ""
        updates: asyncio.Queue[provisioning.Progress | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def report(update: provisioning.Progress) -> None:
            loop.call_soon_threadsafe(updates.put_nowait, update)

        def run() -> provisioning.SetupResult:
            try:
                return self._install(destination, rfc, configured_dir=self.configured_dir, report=report)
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
            self._message(f"Failed - {error.phase.value}.", "danger")
            self.detail.value = str(error)
            self._show_stages(current, failed=error.phase)
            self.bar.value = 0
            self.bar.visible = False
        else:
            # Do not enable launch for stale inputs, including events queued by the browser.
            if (rfc, destination) == (self.rfc.value, self.destination.value or ""):
                self._ready = result
                self.launch.disabled = False
            if result.warnings:
                self._message("Configuration setup completed with warnings.", "warning")
            else:
                self._message("Configuration setup completed successfully.", "success")
            self.detail.value = "\n".join((
                f"Configuration: {result.rfc}", f"Local destination: {result.destination}",
                f"Files verified: {result.file_count}", f"Shortcut: {result.shortcut}", *result.warnings,
            ))
            self._show_stages(provisioning.Phase.COMPLETE, done=True)
            self.bar.value = 100
        finally:
            self._active = False
            self.bar.active = False
            self.download.disabled = self.rfc.disabled = self.destination.disabled = False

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
            self.map_pane(), pn.Row(self.rfc, self.download, self.launch), self.destination,
            self.storage, self.status, self.bar, self.detail, self.launch_status, self.stages,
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
    layout = dashboard.view()
    if settings_warning:
        layout.insert(0, pn.pane.Alert(settings_warning, alert_type="warning"))
    return pn.template.FastListTemplate(
        site="HEFS-FEWS", title="Exploration System Dashboard v0.1",
        logo=str(ASSETS / "images/CIROHLogo_200x200.png"),
        header_background=ACCENT_BASE_COLOR, accent_base_color=ACCENT_BASE_COLOR, main=[layout],
    )


if pn.state.served:
    create_dashboard().servable()
