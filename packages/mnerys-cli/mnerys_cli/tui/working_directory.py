"""Read the exact conversation's saved directory without probing the host."""

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label

from mnerys_cli.errors import MnerysCliError


class WorkingDirectoryScreen(ModalScreen[None]):
    """Show persisted Gateway metadata, not an effective per-turn directory."""

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True, show=False),
        Binding("r", "refresh", "Refresh", show=False),
    ]
    DEFAULT_CSS = """
    WorkingDirectoryScreen { align: center middle; }
    WorkingDirectoryScreen #cwd-panel {
        width: 90%;
        max-width: 76;
        height: 85%;
        border: round $primary;
        background: $surface;
        padding: 0 1;
    }
    WorkingDirectoryScreen #cwd-body { height: 1fr; }
    WorkingDirectoryScreen Label { width: 1fr; height: auto; }
    """
    _WORKER = "saved-working-directory"

    def __init__(self, client, session_id: str):
        super().__init__()
        self.client = client
        self.session_id = session_id
        self._reading = False
        self._leaving = False

    def compose(self):
        with Vertical(id="cwd-panel"):
            yield Label("Saved working directory", markup=False)
            with VerticalScroll(id="cwd-body", can_focus=True):
                yield Label("", id="cwd-value", markup=False)
                yield Label("Does not verify access or set a local directory.", markup=False)
            yield Label("Read-only · R refresh · Esc close", markup=False)

    def on_mount(self) -> None:
        self.query_one("#cwd-body", VerticalScroll).focus()
        self.action_refresh()

    def action_refresh(self) -> None:
        if self._reading or self._leaving:
            return
        self._reading = True
        self.query_one("#cwd-value", Label).update("Reading saved directory…")
        self.run_worker(self._read(), group=self._WORKER)

    def action_close(self) -> None:
        self._leaving = True
        self.workers.cancel_group(self, self._WORKER)
        self.dismiss()

    async def _read(self) -> None:
        try:
            settings = await self.client.session_settings(self.session_id)
            if settings.get("id") != self.session_id or "cwd" not in settings:
                raise MnerysCliError("Missing working directory state")
            cwd = settings["cwd"]
            if cwd is None:
                result = "No working directory is saved."
            elif isinstance(cwd, str) and cwd.strip() and len(cwd) <= 4096 and cwd.isprintable():
                result = cwd
            else:
                raise MnerysCliError("Invalid working directory state")
        except MnerysCliError:
            result = "Could not confirm the saved directory. Press R to retry."
        finally:
            self._reading = False
        if not self._leaving and self.is_mounted:
            self.query_one("#cwd-value", Label).update(result)
