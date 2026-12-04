"""Keyboard access to passive, owner-scoped notification receipts."""

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label

from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.widgets import strip_control


class NotificationHistoryScreen(ModalScreen[None]):
    """Show the same bounded metadata as CLI, without consuming notices."""

    BINDINGS = [Binding("escape", "close", "Close", priority=True, show=False)]

    DEFAULT_CSS = """
    NotificationHistoryScreen { align: center middle; }
    NotificationHistoryScreen #receipt-panel {
        width: 90%;
        max-width: 90;
        height: 85%;
        padding: 0 1;
        border: round $primary;
        background: $surface;
    }
    NotificationHistoryScreen #receipt-list { height: 1fr; }
    NotificationHistoryScreen Label { width: 1fr; height: auto; }
    """

    def __init__(self, client):
        super().__init__()
        self.client = client

    def compose(self):
        with Vertical(id="receipt-panel"):
            yield Label("Workflow notification receipts", classes="help-title")
            yield Label("Loading saved notifications…", markup=False, id="receipt-notice")
            yield VerticalScroll(id="receipt-list", can_focus=True)
            yield Label("Read-only · ↑↓ scroll · Esc close", markup=False)

    def on_mount(self) -> None:
        self.query_one("#receipt-list", VerticalScroll).focus()
        self.run_worker(self._load_history())

    def action_close(self) -> None:
        self.dismiss(None)

    async def _load_history(self) -> None:
        notice = self.query_one("#receipt-notice", Label)
        try:
            page = await self.client.notification_history(limit=20)
        except MnerysCliError:
            notice.update("Could not read saved notifications.")
            return
        rows = page["notifications"]
        if not rows:
            notice.update("No saved notification receipts.")
            return
        panel = self.query_one("#receipt-list", VerticalScroll)
        await panel.mount(*(
            Label(" · ".join(strip_control(value) for value in (
                row["name"] or row["id"], row["status"] or "unknown status",
                row["timestamp"] or "no timestamp",
            )), markup=False)
            for row in rows
        ))
        more = " Older receipts are not shown." if page["has_more"] else ""
        notice.update(f"Showing {len(rows)} saved receipts.{more}")
