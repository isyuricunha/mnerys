"""Display the Gateway's advertised tool names without probing or executing them."""

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label

from mnerys_cli.errors import MnerysCliError


class ToolInventoryScreen(ModalScreen[None]):
    """Read names only; this is not an effective-permission or MCP view."""

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True, show=False),
        Binding("r", "refresh", "Refresh", show=False),
    ]
    DEFAULT_CSS = """
    ToolInventoryScreen { align: center middle; }
    ToolInventoryScreen #tool-inventory-panel {
        width: 90%;
        max-width: 76;
        height: 85%;
        border: round $primary;
        background: $surface;
        padding: 0 1;
    }
    ToolInventoryScreen #tool-inventory-body { height: 1fr; }
    ToolInventoryScreen Label { width: 1fr; height: auto; }
    """
    _WORKER = "advertised-tool-names"

    def __init__(self, client):
        super().__init__()
        self._client = client
        self._reading = False
        self._leaving = False

    def compose(self):
        with Vertical(id="tool-inventory-panel"):
            yield Label("Advertised tool names", markup=False)
            with VerticalScroll(id="tool-inventory-body", can_focus=True):
                yield Label("", id="tool-inventory-value", markup=False)
            yield Label("Does not confirm permission or execution.", markup=False)
            yield Label("Read-only · R refresh · Esc close", markup=False)

    def on_mount(self) -> None:
        self.query_one("#tool-inventory-body", VerticalScroll).focus()
        self.action_refresh()

    def action_refresh(self) -> None:
        if self._reading or self._leaving:
            return
        self._reading = True
        self.query_one("#tool-inventory-value", Label).update("Reading advertised tool names…")
        self.run_worker(self._read(), group=self._WORKER)

    def action_close(self) -> None:
        self._leaving = True
        self.workers.cancel_group(self, self._WORKER)
        self.dismiss()

    async def _read(self) -> None:
        try:
            names = await self._client.tools()
            contents = "\n".join(names) if names else "No tool names advertised."
        except MnerysCliError:
            contents = "Could not confirm the advertised tool names. Press R to retry."
        finally:
            self._reading = False
        if not self._leaving and self.is_mounted:
            self.query_one("#tool-inventory-value", Label).update(contents)
