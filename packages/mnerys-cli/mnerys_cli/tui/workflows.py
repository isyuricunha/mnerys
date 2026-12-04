"""Owner-scoped workflow summaries from the same passive Gateway view as CLI."""

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label

from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.widgets import strip_control


class WorkflowListScreen(ModalScreen[None]):
    """Read an explicitly selected workflow filter without running or editing tasks."""

    BINDINGS = [
        Binding("a", "show_active", "Active", show=False),
        Binding("p", "show_paused", "Paused", show=False),
        Binding("r", "refresh", "Refresh", show=False),
        Binding("escape", "close", "Close", priority=True, show=False),
    ]
    _LIMIT = 20
    _WORKER_GROUP = "workflow-list"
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
        self._generation = 0
        self._loading = False
        self._leaving = False

    def compose(self):
        with Vertical(id="workflow-list-panel"):
            yield Label("Saved workflows · read-only", markup=False)
            yield Label("", markup=False, id="workflow-list-notice")
            with VerticalScroll(id="workflow-list-body", can_focus=True):
                yield Label("", markup=False, id="workflow-list-rows")
            yield Label("A active · P paused · R refresh · ↑↓ scroll · Esc close", markup=False)

    def on_mount(self) -> None:
        self.query_one("#workflow-list-body", VerticalScroll).focus()
        self._request_list(self._status)

    def action_show_active(self) -> None:
        self._request_list("active")

    def action_show_paused(self) -> None:
        self._request_list("paused")

    def action_refresh(self) -> None:
        self._request_list(self._status)

    def action_close(self) -> None:
        self._leaving = True
        self.workers.cancel_group(self, self._WORKER_GROUP)
        self.dismiss(None)

    def _request_list(self, status: str) -> None:
        if self._leaving or (self._loading and status == self._status):
            return
        self._status = status
        self._loading = True
        self._generation += 1
        self.query_one("#workflow-list-rows", Label).update("")
        self.query_one("#workflow-list-notice", Label).update(f"Loading {status} workflows…")
        self.run_worker(self._load_list(status, self._generation), group=self._WORKER_GROUP, exclusive=True)

    def _current(self, generation: int) -> bool:
        return self.is_mounted and not self._leaving and generation == self._generation

    async def _load_list(self, status: str, generation: int) -> None:
        try:
            page = await self.client.workflow_list(status=status, limit=self._LIMIT)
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
        lines = []
        for row in rows:
            identifier = " ".join(strip_control(row["id"]).split())
            name = " ".join(strip_control(row["name"] or identifier).split())
            next_run = None
            if status == "active" and row["next_run"]:
                next_run = " ".join(strip_control(row["next_run"]).split())
            line = f"{name} · {identifier}" if name != identifier else identifier
            lines.append(f"{line} · next {next_run}" if next_run else line)
        self.query_one("#workflow-list-rows", Label).update("\n".join(lines))
        self.query_one("#workflow-list-body", VerticalScroll).scroll_home(animate=False)
        noun = "workflow" if len(rows) == 1 else "workflows"
        notice = f"Showing {len(rows)} {status} {noun}." if rows else f"No {status} workflows."
        if page["has_more"]:
            notice += " More matches exist; showing the most recent."
        self.query_one("#workflow-list-notice", Label).update(notice)
