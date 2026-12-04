"""Keyboard access to passive, owner-scoped notification receipts."""

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label

from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.widgets import strip_control


class NotificationHistoryScreen(ModalScreen[None]):
    """Show the same bounded metadata as CLI, without consuming notices."""

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True, show=False),
        Binding("m", "load_more", "Load older receipts", show=False),
        Binding("r", "refresh_receipts", "Refresh receipts", show=False),
    ]
    _STEP = 20
    _MAX_LIMIT = 100
    _WORKER_GROUP = "notification-history"
    _KEYS = "Read-only · ↑↓ scroll · R refresh · Esc close"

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
        self._limit = self._STEP
        self._shown = 0
        self._has_more = False
        self._loading = False
        self._leaving = False

    def compose(self):
        with Vertical(id="receipt-panel"):
            yield Label("Workflow notification receipts", classes="help-title")
            yield Label("Loading saved notifications…", markup=False, id="receipt-notice")
            with VerticalScroll(id="receipt-list", can_focus=True):
                yield Label("", markup=False, id="receipt-rows")
            yield Label(self._KEYS, markup=False, id="receipt-keys")

    def on_mount(self) -> None:
        self.query_one("#receipt-list", VerticalScroll).focus()
        self._request_history(self._limit)

    def action_close(self) -> None:
        self._leaving = True
        self.workers.cancel_group(self, self._WORKER_GROUP)
        self.dismiss(None)

    def action_load_more(self) -> None:
        if self._has_more and self._limit < self._MAX_LIMIT:
            self._request_history(min(self._limit + self._STEP, self._MAX_LIMIT))

    def action_refresh_receipts(self) -> None:
        self._request_history(self._limit)

    def _request_history(self, limit: int) -> None:
        if self._loading or self._leaving:
            return
        self._loading = True
        loading = "Loading older receipts…" if limit > self._limit else "Loading saved notifications…"
        self.query_one("#receipt-notice", Label).update(loading)
        self.run_worker(self._load_history(limit), group=self._WORKER_GROUP)

    async def _load_history(self, limit: int) -> None:
        try:
            page = await self.client.notification_history(limit=limit)
            rows = page["notifications"]
            has_more = page["has_more"]
            # This endpoint returns a fresh, ordered prefix, not a cursor page.
            # The gateway reports more only after filling the requested prefix.
            # An incomplete expansion must not replace the known snapshot.
            if (
                has_more and (not rows or limit > self._limit and len(rows) < limit)
                or len({row["id"] for row in rows}) != len(rows)
            ):
                raise MnerysCliError("Incomplete notification history")
        except MnerysCliError:
            if not self._leaving and self.is_mounted:
                notice = self.query_one("#receipt-notice", Label)
                if limit > self._limit:
                    notice.update(
                        f"Showing {self._shown} saved receipts. Could not load older receipts; "
                        "press M to retry."
                    )
                elif self._shown:
                    notice.update(
                        f"Showing {self._shown} saved receipts. Could not refresh receipts; press R to retry."
                    )
                else:
                    notice.update("Could not read saved notifications. Press R to retry.")
            return
        finally:
            self._loading = False

        if self._leaving or not self.is_mounted:
            return
        # Replace the snapshot in one synchronous update. Never merge pages
        # across requests: new receipts may have arrived since the prior read.
        self._limit = limit
        self._shown = len(rows)
        self._has_more = has_more
        self.query_one("#receipt-rows", Label).update("\n".join(
            " · ".join(strip_control(value) for value in (
                row["name"] or row["id"], row["status"] or "unknown status",
                row["timestamp"] or "no timestamp",
            ))
            for row in rows
        ))
        status = f"Showing {self._shown} saved receipts." if rows else "No saved notification receipts."
        keys = self._KEYS
        if has_more and limit < self._MAX_LIMIT:
            status += " Older receipts are not shown."
            keys += " · M load older"
        elif has_more:
            status += f" Reached the {self._MAX_LIMIT}-receipt limit."
        self.query_one("#receipt-notice", Label).update(status)
        self.query_one("#receipt-keys", Label).update(keys)
