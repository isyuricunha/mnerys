"""Read-only account checklist; progress is not configuration readiness."""

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label

from mnerys_cli.errors import MnerysCliError


class OnboardingStatusScreen(ModalScreen[None]):
    """Read the same owner checklist as Web and CLI without changing it."""

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True, show=False),
        Binding("r", "refresh", "Refresh", show=False),
    ]
    DEFAULT_CSS = """
    OnboardingStatusScreen { align: center middle; }
    OnboardingStatusScreen #setup-panel {
        width: 90%;
        max-width: 68;
        height: 85%;
        border: round $primary;
        background: $surface;
        padding: 0 1;
    }
    OnboardingStatusScreen #setup-body { height: 1fr; }
    OnboardingStatusScreen Label { width: 1fr; height: auto; }
    """
    _STATUSES = {
        "not_started": "Not started",
        "in_progress": "In progress",
        "skipped": "Skipped",
        "completed": "Completed",
    }
    _STEPS = {
        "identity": "Identity",
        "language": "Language",
        "provider": "Provider",
        "memory": "Memory",
        "tools": "Tools",
        "telegram": "Telegram",
    }
    _WORKER = "setup-checklist"

    def __init__(self, client):
        super().__init__()
        self.client = client
        self._reading = False
        self._leaving = False

    def compose(self):
        with Vertical(id="setup-panel"):
            yield Label("Account setup checklist", markup=False)
            yield Label("", id="setup-status", markup=False)
            with VerticalScroll(id="setup-body", can_focus=True):
                yield Label("", id="setup-steps", markup=False)
                yield Label("Checklist review does not verify provider or tool access.", markup=False)
                yield Label("To change it, use the Web setup checklist or mnerys onboarding.", markup=False)
            yield Label("Read-only · R refresh · Esc close", markup=False)

    def on_mount(self) -> None:
        self.query_one("#setup-body", VerticalScroll).focus()
        self.action_refresh()

    def action_refresh(self) -> None:
        if self._reading or self._leaving:
            return
        self._reading = True
        self.query_one("#setup-steps", Label).update("")
        self.query_one("#setup-status", Label).update("Reading setup progress…")
        self.run_worker(self._read(), group=self._WORKER)

    def action_close(self) -> None:
        self._leaving = True
        self.workers.cancel_group(self, self._WORKER)
        self.dismiss()

    async def _read(self) -> None:
        try:
            progress = await self.client.onboarding()
            steps, reviewed = progress["steps"], set(progress["reviewed"])
            state, revision = progress["status"], progress["revision"]
            if (
                set(steps) != self._STEPS.keys()
                or (state == "completed" and reviewed != set(steps))
                or (state == "not_started" and (reviewed or revision))
                or (state != "not_started" and revision == 0)
            ):
                raise MnerysCliError("Unsupported setup snapshot")
            summary = f"{self._STATUSES[state]} · {len(reviewed)} of {len(steps)} reviewed"
            details = "\n".join(
                f"{self._STEPS[step]}: {'reviewed' if step in reviewed else 'not reviewed'}"
                for step in steps
            )
        except MnerysCliError:
            summary, details = "Could not confirm setup progress. Press R to retry.", ""
        finally:
            self._reading = False
        if not self._leaving and self.is_mounted:
            self.query_one("#setup-status", Label).update(summary)
            self.query_one("#setup-steps", Label).update(details)
