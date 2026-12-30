"""Panel screen for the local release dashboard."""

import asyncio
import logging
from html import escape
from itertools import groupby
from pathlib import Path

import panel as pn
import param

from hefs_fews_hub import dashboard_funcs
from tools.release_admin import schema
from tools.release_admin.storage import AdminError

from .controller import MESSAGE_LIMIT

LABELS = {
    "package_integrity": "Package integrity",
    "dashboard_download_extraction": "Dashboard download and extraction",
    "fews_startup": "FEWS startup",
    "fews_workflow_execution": "FEWS workflow execution",
    "scientific_validation": "Scientific validation",
}
logger = logging.getLogger(__name__)


def _rename(button, name):
    # Panel marks button names constant.
    with param.edit_constant(button):
        button.name = name


def history_html(history):
    """Show events recorded together as one commit, newest first."""
    commits = []
    for (when, actor, notes), events in groupby(
        history, key=lambda event: (event["timestamp"], event["actor"], event["notes"])
    ):
        changes = []
        for event in events:
            if event["type"] == "test":
                changes.append(f"{LABELS[event['category']]}: {event['result']}")
            elif event["type"] == "approval":
                changes.append("Approved for release")
            elif event["type"] == "rollback":
                changes.append(f"Rolled back {event['version']}; all tests reset to pending")
            else:
                changes.append("Testing note")
        items = "".join(f"<li>{escape(change)}</li>" for change in changes)
        commits.append(
            f"<div style='border-left:3px solid #5d6d7e;padding-left:10px;margin-bottom:12px'>"
            f"<b>{escape(notes) or '(no message)'}</b><br>"
            f"<small>{escape(actor)} · {escape(when[:19].replace('T', ' '))} UTC</small>"
            f"<ul style='margin:4px 0'>{items}</ul></div>"
        )
    return "".join(reversed(commits)) or "<i>No testing recorded yet.</i>"


class ReleaseDashboard:
    def __init__(self, controller, *, demo=False, rfc="abrfc"):
        self.controller = controller
        self.demo = demo
        self.snapshot = None
        self.busy = False
        self.loaded_tests = {}
        self.pending_action = None
        self.open_modal = self.close_modal = lambda: None

        self.rfc = pn.widgets.Select(
            name="RFC", options=[item.lower() for item in dashboard_funcs.RFC_IDS], value=rfc
        )
        self.refresh_button = pn.widgets.Button(name="Refresh")
        self.identity = pn.pane.HTML()
        self.alert = pn.pane.Alert(visible=False)
        self.spinner = pn.indicators.LoadingSpinner(value=False, size=30, visible=False)

        self.candidate = pn.widgets.Select(name="Staged candidate", options={})
        self.status = pn.pane.HTML()
        self.results = {
            category: pn.widgets.Select(name=LABELS[category], options=list(schema.RESULTS))
            for category in schema.CATEGORIES
        }
        self.message = pn.widgets.TextInput(
            name="Message", placeholder="What did you test or find?", max_length=MESSAGE_LIMIT
        )
        self.start_button = pn.widgets.Button(name="Start testing")
        self.commit_button = pn.widgets.Button(name="Commit results", button_type="primary")
        self.history = pn.pane.HTML(sizing_mode="stretch_width")

        self.version = pn.widgets.TextInput(name="Release version")
        self.promote_message = pn.widgets.TextInput(name="Release message", max_length=MESSAGE_LIMIT)
        self.promote_button = pn.widgets.Button(name="Promote to release", button_type="success")

        self.releases = pn.pane.HTML(sizing_mode="stretch_width")
        self.activate_button = pn.widgets.Button(name="Activate newest release", visible=False)
        self.reason = pn.widgets.TextInput(name="Rollback reason", max_length=MESSAGE_LIMIT)
        self.rollback_button = pn.widgets.Button(name="Rollback", button_type="danger")

        self.confirm_text = pn.pane.HTML()
        self.confirm_button = pn.widgets.Button(name="Yes", button_type="danger")
        self.cancel_button = pn.widgets.Button(name="Cancel")
        self.confirm_box = pn.Column(self.confirm_text, pn.Row(self.cancel_button, self.confirm_button))

        self.rfc.param.watch(self._rfc_changed, "value")
        self.candidate.param.watch(lambda _: self._show_candidate(), "value")
        for widget in (*self.results.values(), self.version):
            widget.param.watch(lambda _: self._sync_controls(), "value")
        self.refresh_button.on_click(self.refresh)
        self.start_button.on_click(self.start_testing)
        self.commit_button.on_click(self.commit)
        self.promote_button.on_click(self.ask_promote)
        self.activate_button.on_click(self.activate_newest)
        self.rollback_button.on_click(self.ask_rollback)
        self.confirm_button.on_click(self.confirm)
        self.cancel_button.on_click(self.cancel)
        self._sync_controls()

    @property
    def selected(self):
        return self.snapshot.candidates.get(self.candidate.value) if self.snapshot else None

    def _changes(self):
        return {
            category: widget.value for category, widget in self.results.items()
            if widget.value != self.loaded_tests.get(category)
        }

    def _rollback_target(self):
        if not self.snapshot:
            return None
        if self.snapshot.unfinished:
            return self.snapshot.unfinished[-1]
        return self.snapshot.releases[0][0] if self.snapshot.releases else None

    def _sync_controls(self):
        candidate = self.selected
        usable = not self.busy and candidate is not None and not candidate.error
        for widget in (self.rfc, self.refresh_button, self.candidate):
            widget.disabled = self.busy
        for widget in (*self.results.values(), self.message, self.version, self.promote_message):
            widget.disabled = not usable
        self.start_button.disabled = not usable or candidate.status not in ("Staged", "Rolled back")
        self.commit_button.disabled = not usable or not self._changes()
        # Uncommitted dropdown changes must not look like they are part of a release.
        promotable = usable and candidate.ready and not self._changes()
        self.promote_button.disabled = not promotable or not self.version.value.strip()
        target = self._rollback_target()
        self.rollback_button.disabled = self.busy or target is None
        self.reason.disabled = self.busy or target is None
        label = "Rollback"
        if target:
            label = f"{'Finish rollback of' if self.snapshot.unfinished else 'Rollback'} {target}"
        _rename(self.rollback_button, label)
        self.activate_button.disabled = self.busy

    def _show_candidate(self):
        candidate = self.selected
        if candidate is None:
            self.status.object = "<i>No staged candidates for this RFC.</i>"
            self.history.object = ""
            self.loaded_tests = dict.fromkeys(schema.CATEGORIES, "pending")
        else:
            released = f" as {', '.join(candidate.versions)}" if candidate.versions else ""
            error = f"<br><span style='color:#b00'>{escape(candidate.error)}</span>" if candidate.error else ""
            self.status.object = f"Status: <b>{escape(candidate.status + released)}</b>{error}"
            self.history.object = history_html(candidate.history)
            self.loaded_tests = dict(candidate.tests)
        for category, widget in self.results.items():
            widget.value = self.loaded_tests[category]
        self._sync_controls()

    def _show_releases(self):
        rows = []
        for index, (version, candidate) in enumerate(self.snapshot.releases):
            marks = [text for text, show in (
                ("default on TEEHR Hub", index == 0), ("active", version == self.snapshot.active)
            ) if show]
            rows.append(
                f"<li><b>{escape(version)}</b> from {escape(candidate or 'unknown')}"
                f"{' — ' + ', '.join(marks) if marks else ''}</li>"
            )
        self.releases.object = f"<ul>{''.join(rows)}</ul>" if rows else "<i>No published releases.</i>"
        self.activate_button.visible = bool(
            self.snapshot.releases and self.snapshot.releases[0][0] != self.snapshot.active
        )

    def _load(self, rfc):
        snapshot = self.controller.load(rfc)
        return snapshot, self.controller.suggest_version(rfc), self.controller.store.identity()

    async def _reload(self):
        previous = self.candidate.value
        self.snapshot = None
        self.releases.object = ""
        self.activate_button.visible = False
        snapshot, version, identity = await asyncio.to_thread(self._load, self.rfc.value)
        self.snapshot = snapshot
        options = {f"{item.id}  [{item.status}]": item.id for item in snapshot.candidates.values()}
        value = previous if previous in snapshot.candidates else next(iter(snapshot.candidates), None)
        self.candidate.param.update(options=options, value=value)
        self.version.value = version
        self.identity.object = (
            f"<b>Signed in as</b><br><span style='word-break:break-all'>{escape(identity)}</span>"
            f"<br><b>Bucket</b><br>{escape(self.controller.store.bucket)}"
        )
        self._show_releases()
        self._show_candidate()

    async def _run(self, action=None, success="", label="Working"):
        """Run one operation off the UI thread, then reload the current state."""
        if self.busy:
            return False
        self.busy = True
        self.spinner.param.update(value=True, visible=True)
        self.alert.param.update(object=f"{label}…", alert_type="info", visible=True)
        self._sync_controls()
        failure = None
        try:
            if action is not None:
                await asyncio.to_thread(action)
        except Exception as error:  # Shown to the user; unexpected errors are also logged.
            if not isinstance(error, AdminError):
                logger.exception("%s failed", label)
            failure = str(error) or type(error).__name__
        try:
            await self._reload()
        except Exception as error:
            if not isinstance(error, AdminError):
                logger.exception("Reload failed")
            failure = f"{failure + ' ' if failure else ''}Could not load release data: {error}"
        self.busy = False
        self.spinner.param.update(value=False, visible=False)
        if failure:
            self.alert.param.update(object=escape(failure), alert_type="danger", visible=True)
        else:
            self.alert.param.update(object=escape(success), alert_type="success", visible=bool(success))
        self._sync_controls()
        return failure is None

    async def refresh(self, _event=None):
        await self._run(label="Loading")

    async def _rfc_changed(self, _event=None):
        self.message.value = self.promote_message.value = self.reason.value = ""
        await self.refresh()

    async def start_testing(self, _event=None):
        rfc, candidate, message = self.rfc.value, self.candidate.value, self.message.value
        if await self._run(
            lambda: self.controller.start_testing(rfc, candidate, message), "Testing started.", "Saving"
        ):
            self.message.value = ""

    async def commit(self, _event=None):
        rfc, candidate, message = self.rfc.value, self.candidate.value, self.message.value
        changes = self._changes()
        if not message.strip():
            # Reloading would discard the dropdown choices.
            self.alert.param.update(object="Enter a short message.", alert_type="danger", visible=True)
            return
        if await self._run(
            lambda: self.controller.commit(rfc, candidate, changes, message), "Results committed.", "Saving"
        ):
            self.message.value = ""

    def _ask(self, html, button, action, success, label):
        self.pending_action = (action, success, label)
        self.confirm_text.object = html
        _rename(self.confirm_button, button)
        self.open_modal()

    def ask_promote(self, _event=None):
        rfc, candidate = self.rfc.value, self.candidate.value
        version, message = self.version.value.strip(), self.promote_message.value
        if not message.strip():
            self.alert.param.update(object="Enter a release message.", alert_type="danger", visible=True)
            return

        def action():
            self.controller.promote(rfc, candidate, version, message)
            self.promote_message.value = ""

        self._ask(
            f"<h3>Promote {escape(candidate)}?</h3>This approves it under your name, publishes it as "
            f"<b>{escape(version)}</b> for {escape(rfc.upper())}, and makes it the default on TEEHR Hub.",
            "Yes, promote", action, f"Release {version} is published and active.",
            "Publishing (large packages can take a while; keep this window open)",
        )

    def ask_rollback(self, _event=None):
        rfc, version, reason = self.rfc.value, self._rollback_target(), self.reason.value
        if version is None:
            return
        if not reason.strip():
            self.alert.param.update(object="Enter a rollback reason.", alert_type="danger", visible=True)
            return
        remaining = [item for item, _ in self.snapshot.releases if item != version]
        outcome = (
            f"<b>{escape(remaining[0])}</b> will become the default on TEEHR Hub."
            if remaining else "<b>TEEHR Hub will have no releases for this RFC.</b>"
        )

        def action():
            self.controller.rollback(rfc, version, reason)
            self.reason.value = ""

        self._ask(
            f"<h3>Are you sure?</h3>Rolling back {escape(rfc.upper())} <b>{escape(version)}</b> deletes its "
            f"files from releases/ and resets the candidate's tests to pending. {outcome}",
            "Yes, roll back", action, f"Release {version} was rolled back.",
            "Rolling back (the previous release is verified first)",
        )

    async def confirm(self, _event=None):
        if self.pending_action is None:
            return
        action, success, label = self.pending_action
        self.pending_action = None
        self.close_modal()
        await self._run(action, success, label)

    def cancel(self, _event=None):
        self.pending_action = None
        self.close_modal()

    async def activate_newest(self, _event=None):
        rfc, version = self.rfc.value, self.snapshot.releases[0][0]
        await self._run(
            lambda: self.controller.activate(rfc, version), f"Release {version} is active.", "Activating"
        )

    def view(self):
        banner = pn.pane.Alert(
            "DEMO — sample data in memory. Nothing is sent to AWS."
            if self.demo else "LIVE — changes are written to the production bucket.",
            alert_type="warning" if self.demo else "danger",
        )
        card = {"collapsible": False, "sizing_mode": "stretch_width"}
        main = [
            pn.Column(banner, pn.Row(self.spinner, self.alert), sizing_mode="stretch_width"),
            pn.Card(
                self.candidate, self.status, *self.results.values(), self.message,
                pn.Row(self.start_button, self.commit_button),
                title="1. Test a staged candidate", **card,
            ),
            pn.Card(
                self.version, self.promote_message, self.promote_button,
                title="2. Promote (all five tests must pass)", **card,
            ),
            pn.Card(
                self.releases, self.activate_button, self.reason, self.rollback_button,
                title="3. Releases and rollback", **card,
            ),
            pn.Card(self.history, title="Candidate history", **card),
        ]
        logo = Path(dashboard_funcs.__file__).parent / "images" / "CIROHLogo_200x200.png"
        template = pn.template.FastListTemplate(
            title="RFC Release Manager",
            logo=str(logo),
            accent="#5d6d7e",
            sidebar=[self.rfc, self.refresh_button, self.identity],
            main=main,
            main_max_width="900px",
        )
        template.modal.append(self.confirm_box)
        self.open_modal, self.close_modal = template.open_modal, template.close_modal
        return template
