"""Owner-scoped workflow summaries from the same passive Gateway view as CLI."""

from rich.text import Text

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label, OptionList
from textual.widgets.option_list import Option

from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.widgets import strip_control


class WorkflowListScreen(ModalScreen[None]):
    """Read an explicitly selected workflow filter without running or editing tasks."""

    BINDINGS = [
        Binding("a", "show_active", "Active", show=False),
        Binding("p", "show_paused", "Paused", show=False),
        Binding("r", "refresh", "Refresh", show=False),
        Binding("m", "load_more", "Load older workflows", show=False),
        Binding("escape", "close", "Close", priority=True, show=False),
    ]
    _STEP = 20
    _MAX_LIMIT = 100
    _WORKER_GROUP = "workflow-list"
    _KEYS = "A active · P paused · R refresh · Enter run history · ↑↓ select · Esc close"
    DEFAULT_CSS = """
    WorkflowListScreen { align: center middle; }
    WorkflowListScreen #workflow-list-panel {
        width: 90%;
        max-width: 94;
        height: 85%;
        padding: 0 1;
        border: round $primary;
        background: $surface;
    }
    WorkflowListScreen #workflow-list-body { height: 1fr; }
    WorkflowListScreen Label { width: 1fr; height: auto; }
    """

    def __init__(self, client):
        super().__init__()
        self.client = client
        self._status = "active"
        self._limit = self._STEP
        self._has_more = False
        self._generation = 0
        self._loading = False
        self._leaving = False

    def compose(self):
        with Vertical(id="workflow-list-panel"):
            yield Label("Saved workflows · read-only", markup=False)
            yield Label("", markup=False, id="workflow-list-notice")
            yield OptionList(id="workflow-list-body")
            yield Label(self._KEYS, id="workflow-list-keys", markup=False)

    def on_mount(self) -> None:
        self.query_one("#workflow-list-body", OptionList).focus()
        self._request_list(self._status)

    def action_show_active(self) -> None:
        self._request_list("active")

    def action_show_paused(self) -> None:
        self._request_list("paused")

    def action_refresh(self) -> None:
        self._request_list(self._status, limit=self._limit)

    def action_load_more(self) -> None:
        if self._has_more and self._limit < self._MAX_LIMIT:
            self._request_list(self._status, limit=min(self._limit + self._STEP, self._MAX_LIMIT))

    def action_close(self) -> None:
        self._leaving = True
        self.workers.cancel_group(self, self._WORKER_GROUP)
        self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if not self._leaving and not self._loading and event.option.id is not None:
            self.app.push_screen(
                WorkflowRunsScreen(self.client, event.option.id),
                callback=lambda _: self.query_one("#workflow-list-body", OptionList).focus(),
            )

    def _request_list(self, status: str, *, limit: int = _STEP) -> None:
        if self._leaving or (self._loading and status == self._status):
            return
        listing = self.query_one("#workflow-list-body", OptionList)
        selected_id = (
            listing.get_option_at_index(listing.highlighted).id
            if status == self._status and listing.highlighted is not None else None
        )
        self._status = status
        self._limit = limit
        self._has_more = False
        self._loading = True
        self._generation += 1
        listing.clear_options()
        self.query_one("#workflow-list-keys", Label).update(self._KEYS)
        self.query_one("#workflow-list-notice", Label).update(f"Loading {status} workflows…")
        self.run_worker(
            self._load_list(status, limit, selected_id, self._generation),
            group=self._WORKER_GROUP, exclusive=True,
        )

    def _current(self, generation: int) -> bool:
        return self.is_mounted and not self._leaving and generation == self._generation

    async def _load_list(self, status: str, limit: int, selected_id: str | None, generation: int) -> None:
        try:
            page = await self.client.workflow_list(status=status, limit=limit)
        except MnerysCliError:
            if self._current(generation):
                self.query_one("#workflow-list-notice", Label).update(
                    f"Could not confirm {status} workflows. Press R to retry.",
                )
            return
        finally:
            if self._current(generation):
                self._loading = False
        if not self._current(generation):
            return
        rows = page["workflows"]
        options = []
        for row in rows:
            identifier = " ".join(strip_control(row["id"]).split())
            name = " ".join(strip_control(row["name"] or identifier).split())
            next_run = None
            if status == "active" and row["next_run"]:
                next_run = " ".join(strip_control(row["next_run"]).split())
            line = f"{name} · {identifier}" if name != identifier else identifier
            prompt = Text(f"{line} · next {next_run}" if next_run else line)
            options.append(Option(prompt, id=row["id"]))
        listing = self.query_one("#workflow-list-body", OptionList)
        listing.add_options(options)
        if options:
            selected_index = next((index for index, row in enumerate(rows) if row["id"] == selected_id), 0)
            listing.scroll_home(animate=False)
            listing.highlighted = selected_index
        noun = "workflow" if len(rows) == 1 else "workflows"
        notice = f"Showing {len(rows)} {status} {noun}." if rows else f"No {status} workflows."
        self._has_more = page["has_more"]
        if self._has_more and limit < self._MAX_LIMIT:
            notice += " More matches exist."
            self.query_one("#workflow-list-keys", Label).update(f"{self._KEYS} · M load older")
        elif self._has_more:
            notice += f" Reached the {self._MAX_LIMIT}-workflow limit."
        self.query_one("#workflow-list-notice", Label).update(notice)


class WorkflowRunsScreen(ModalScreen[None]):
    """Read the confirmed run history for one selected workflow identity."""

    BINDINGS = [
        Binding("escape", "close", "Back", priority=True, show=False),
        Binding("r", "refresh_runs", "Refresh runs", show=False),
    ]
    _LIMIT = 20
    _WORKER_GROUP = "workflow-runs"
    DEFAULT_CSS = """
    WorkflowRunsScreen { align: center middle; }
    WorkflowRunsScreen #workflow-runs-panel {
        width: 90%;
        max-width: 94;
        height: 85%;
        padding: 0 1;
        border: round $primary;
        background: $surface;
    }
    WorkflowRunsScreen #workflow-runs-body { height: 1fr; }
    WorkflowRunsScreen Label { width: 1fr; height: auto; }
    """

    def __init__(self, client, workflow_id: str):
        super().__init__()
        self.client = client
        self.workflow_id = workflow_id
        self._loading = False
        self._leaving = False

    def compose(self):
        with Vertical(id="workflow-runs-panel"):
            yield Label(f"Saved runs · {_one_line(self.workflow_id)} · read-only", markup=False)
            yield Label("", id="workflow-runs-notice", markup=False)
            yield Label("", id="workflow-runs-schedule", markup=False)
            with VerticalScroll(id="workflow-runs-body", can_focus=True):
                yield Label("", id="workflow-runs-rows", markup=False)
            yield Label("↑↓ scroll · R refresh · Esc back", markup=False)

    def on_mount(self) -> None:
        self.query_one("#workflow-runs-body", VerticalScroll).focus()
        self.action_refresh_runs()

    def action_close(self) -> None:
        self._leaving = True
        self.workers.cancel_group(self, self._WORKER_GROUP)
        self.dismiss(None)

    def action_refresh_runs(self) -> None:
        if self._loading or self._leaving:
            return
        self._loading = True
        self.query_one("#workflow-runs-rows", Label).update("")
        self.query_one("#workflow-runs-schedule", Label).update("")
        self.query_one("#workflow-runs-notice", Label).update("Loading saved runs…")
        self.run_worker(self._load_runs(), group=self._WORKER_GROUP)

    async def _load_runs(self) -> None:
        try:
            page = await self.client.workflow_runs(self.workflow_id, limit=self._LIMIT)
        except MnerysCliError:
            if not self._leaving and self.is_mounted:
                self.query_one("#workflow-runs-notice", Label).update(
                    "Could not confirm this workflow's saved runs. Press R to retry.",
                )
            return
        finally:
            self._loading = False
        if self._leaving or not self.is_mounted:
            return
        # The current schedule is separate from historical run receipts.
        schedule = page.get("schedule_state") or {}
        summary = "Schedule: " + (schedule.get("status") or "unavailable")
        if next_run := schedule.get("next_run"):
            summary += f" · Next run: {_one_line(next_run)}"
        self.query_one("#workflow-runs-schedule", Label).update(summary)
        rows = page["runs"]
        lines = []
        for row in rows:
            status = row["status"]
            fields = [_one_line(row["id"]), _one_line(status or "unknown status")]
            if status == "queued":
                fields.append(f"Queued: {_one_line(row.get('queued_at') or row['started_at'] or 'not recorded')}")
            else:
                fields.append(f"Started: {_one_line(row['started_at'] or 'not recorded')}")
            if row["finished_at"]:
                fields.append(f"Finished: {_one_line(row['finished_at'])}")
            if row.get("stop_requested"):
                fields.append("Stop requested; waiting for the worker.")
            if row.get("worker_lease_expired"):
                fields.append("Worker lease expired; outcome unconfirmed.")
            if status == "aborted" and row.get("worker_outcome_unconfirmed") is True:
                fields.append("Worker outcome not confirmed; delivery may have occurred. Check before rerunning.")
            lines.append(" · ".join(fields))
        self.query_one("#workflow-runs-rows", Label).update("\n".join(lines))
        self.query_one("#workflow-runs-body", VerticalScroll).scroll_home(animate=False)
        noun = "run" if len(rows) == 1 else "runs"
        notice = f"Showing {len(rows)} saved {noun}." if rows else "No saved runs for this workflow."
        if page["has_more"]:
            notice += " Older runs are not shown."
        self.query_one("#workflow-runs-notice", Label).update(notice)


def _one_line(value: str) -> str:
    return " ".join(strip_control(value).split())
