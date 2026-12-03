"""Keyboard-first search over the authenticated owner's saved messages."""

from dataclasses import dataclass

from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Checkbox, Input, Label, ListItem, ListView

from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.widgets import strip_control


@dataclass(frozen=True)
class SearchSelection:
    session_id: str
    archived: bool


class _Hit(ListItem):
    def __init__(self, hit: dict, archived: bool, generation: int):
        self.selection = SearchSelection(hit["session_id"], archived)
        self.generation = generation
        title = strip_control(hit["session_name"] or hit["session_id"])
        snippet = strip_control(hit["content_snippet"])
        super().__init__(
            Label(f"{title} · {hit['role']}", markup=False),
            Label(snippet, markup=False),
        )


class SearchScreen(ModalScreen[SearchSelection | None]):
    """Search just one scope; browsing results never starts inference."""

    BINDINGS = [
        Binding("escape", "close", "Close search", priority=True, show=False),
        Binding("down", "focus_results", "Focus results", priority=True, show=False),
    ]

    DEFAULT_CSS = """
    SearchScreen { align: center middle; }
    SearchScreen #session-search-panel {
        width: 90%;
        max-width: 88;
        height: 85%;
        padding: 0 1;
        border: round $primary;
        background: $surface;
    }
    SearchScreen #session-search-results { height: 1fr; }
    SearchScreen ListItem { height: auto; min-height: 2; }
    SearchScreen ListItem Label { width: 1fr; height: auto; }
    """

    def __init__(self, client):
        super().__init__()
        self.client = client
        self._generation = 0

    def compose(self):
        with Vertical(id="session-search-panel"):
            yield Label("Search saved messages", classes="help-title")
            yield Input(placeholder="Search messages (Enter searches)",
                        max_length=160, id="session-search-query")
            yield Checkbox("Archived conversations only", id="session-search-archived")
            yield Label("Enter to search · ↓ results · Esc close", markup=False,
                        id="session-search-notice")
            yield ListView(id="session-search-results")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action == "focus_results":
            return self.query_one(Input).has_focus and len(self.query_one(ListView)) > 0
        return True

    def action_focus_results(self) -> None:
        results = self.query_one(ListView)
        results.index = 0
        results.focus()

    def action_close(self) -> None:
        self._generation += 1
        self.dismiss(None)

    async def _invalidate(self, notice: str) -> int:
        self._generation += 1
        generation = self._generation
        self.workers.cancel_group(self, "saved-message-search")
        self.query_one("#session-search-notice", Label).update(notice)
        await self.query_one(ListView).clear()
        return generation

    async def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        await self._invalidate("Press Enter in the search field to search this scope.")

    async def on_input_changed(self, event: Input.Changed) -> None:
        await self._invalidate("Press Enter to search saved messages.")

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        query = event.value.strip()
        if not query:
            await self._invalidate("Enter text to search saved messages.")
            return
        archived = self.query_one(Checkbox).value
        generation = await self._invalidate("Searching saved messages…")
        self.run_worker(self._fetch(query, archived, generation),
                        group="saved-message-search", exclusive=True)

    async def _fetch(self, query: str, archived: bool, generation: int) -> None:
        notice = self.query_one("#session-search-notice", Label)
        try:
            page = await self.client.search_sessions(query, limit=20, archived=archived)
        except MnerysCliError as exc:
            if generation == self._generation:
                notice.update(f"Could not search saved messages: {strip_control(str(exc))}")
            return
        if generation != self._generation:
            return
        hits = page["results"]
        partial = " The search covered only part of the available history." if page["partial"] else ""
        if not hits:
            notice.update(f"No saved messages match in this scope.{partial}")
            return
        results = self.query_one(ListView)
        await results.extend(_Hit(hit, archived, generation) for hit in hits)
        if generation == self._generation:
            notice.update(f"{len(hits)} matches · ↓ then Enter to open.{partial}")

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        hit = event.item
        if isinstance(hit, _Hit) and hit.generation == self._generation:
            self._generation += 1
            self.dismiss(hit.selection)
