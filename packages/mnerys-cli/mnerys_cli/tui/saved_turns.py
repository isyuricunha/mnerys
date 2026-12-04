"""Read-only saved turns for the exact conversation already open."""

import asyncio

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Label, ListItem, ListView, Static

from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.widgets import strip_control

_WATCH_SECONDS = 120
_WATCH_INTERVAL = 2.0
_PREVIEW_LIMIT = 32768
_RECHECK_HINT = "R rechecks this turn · Esc closes"


class _SavedTurn(ListItem):
    def __init__(self, turn: dict):
        self.turn_id = turn["turn_id"]
        self._created = f" · {strip_control(turn['created_at'])}" if turn["created_at"] else ""
        self._status = turn["status"]
        super().__init__(Label(self._label_text(), markup=False))

    def _label_text(self) -> str:
        return f"{self.turn_id} · {self._status}{self._created}"

    def confirm_status(self, status: str) -> None:
        if status != self._status:
            self._status = status
            self.query_one(Label).update(self._label_text())


class SavedTurnsScreen(ModalScreen[None]):
    """Read the Gateway's saved projection, never resume the underlying run."""

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True, show=False),
        Binding("r", "recheck_turn", "Recheck saved turns", priority=True, show=False),
        Binding("w", "watch", "Watch or stop", priority=True, show=False),
        Binding("p", "preview", "Watch with live preview", priority=True, show=False),
    ]
    DEFAULT_CSS = """
    SavedTurnsScreen { align: center middle; }
    SavedTurnsScreen #saved-turn-panel {
        width: 90%;
        max-width: 94;
        height: 90%;
        border: round $primary;
        background: $surface;
        padding: 0 1;
    }
    SavedTurnsScreen #saved-turn-list { height: 2fr; }
    SavedTurnsScreen #saved-turn-body { height: 3fr; }
    SavedTurnsScreen #saved-turn-preview { display: none; height: auto; }
    SavedTurnsScreen ListItem { height: auto; min-height: 1; }
    SavedTurnsScreen ListItem Label { width: 1fr; height: auto; }
    """

    def __init__(self, client, session_id: str):
        super().__init__()
        self.client = client
        self.session_id = session_id
        self._generation = 0
        self._leaving = False
        self._reading = False
        self._listing = False
        self._displayed_turn: str | None = None
        self._watching: tuple[str, bool] | None = None

    def compose(self):
        with Vertical(id="saved-turn-panel"):
            yield Label("Saved turns · read-only", markup=False)
            yield Label("Loading this conversation's saved turns…", markup=False, id="saved-turn-notice")
            yield ListView(id="saved-turn-list")
            with VerticalScroll(id="saved-turn-body"):
                yield Static("", markup=False, id="saved-turn-text")
                yield Static("", markup=False, id="saved-turn-preview")

    def on_mount(self) -> None:
        self._request_list()

    def _request_list(self) -> None:
        if self._leaving or self._listing:
            return
        self._listing = True
        self.query_one("#saved-turn-notice", Label).update("Loading this conversation's saved turns…")
        self.run_worker(self._load_list, group="saved-turn-list")

    async def _load_list(self) -> None:
        try:
            page = await self.client.session_turns(self.session_id, limit=20)
            if self._leaving:
                return
            rows = page["turns"]
            notice = self.query_one("#saved-turn-notice", Label)
            if not rows:
                notice.update("No saved turns for this conversation. R rechecks · Esc closes")
                return
            turns = self.query_one(ListView)
            await turns.extend(_SavedTurn(turn) for turn in rows)
            if self._leaving:
                return
            turns.index = 0
            turns.focus()
            notice.update("↑ ↓ select · Enter reads · R rechecks displayed · W watch/stop · P preview · Tab scroll · Esc close")
        except MnerysCliError:
            if not self._leaving:
                self.query_one("#saved-turn-notice", Label).update(
                    "The Gateway did not confirm this conversation's saved turns. R rechecks · Esc closes",
                )
        finally:
            self._listing = False

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if not self._leaving and isinstance(event.item, _SavedTurn):
            self._start_read(event.item.turn_id, watch=False)

    def action_recheck_turn(self) -> None:
        # List highlighting can move independently of the detail pane.
        if self._leaving or self._reading:
            return
        if self._displayed_turn is not None:
            self._start_read(self._displayed_turn, watch=False)
        elif not len(self.query_one(ListView).children):
            self._request_list()

    def action_preview(self) -> None:
        if self._leaving:
            return
        selected = self.query_one(ListView).highlighted_child
        if isinstance(selected, _SavedTurn) and self._watching != (selected.turn_id, True):
            self._start_read(selected.turn_id, watch=True, live=True)

    def action_watch(self) -> None:
        if self._leaving:
            return
        selected = self.query_one(ListView).highlighted_child
        if self._watching is not None:
            turn_id, _live = self._watching
            self._generation += 1
            self._watching = None
            self._reading = False
            self.workers.cancel_group(self, "saved-turn-body")
            self._clear_preview()
            self.query_one("#saved-turn-notice", Label).update(
                f"Stopped watching {turn_id}. The turn was not cancelled.\n{_RECHECK_HINT}",
            )
            return
        if isinstance(selected, _SavedTurn):
            self._start_read(selected.turn_id, watch=True)

    def _clear_preview(self) -> None:
        preview = self.query_one("#saved-turn-preview", Static)
        preview.update("")
        preview.display = False

    def _start_read(self, turn_id: str, *, watch: bool, live: bool = False) -> None:
        self._generation += 1
        self._reading = True
        self._displayed_turn = turn_id
        self._watching = (turn_id, live) if watch else None
        self.query_one("#saved-turn-text", Static).update("")
        self._clear_preview()
        verb = "Watching" if watch else "Reading"
        self.query_one("#saved-turn-notice", Label).update(f"{verb} {turn_id}…")
        self.run_worker(
            self._load_turn(turn_id, self._generation, watch=watch, live=live),
            group="saved-turn-body", exclusive=True,
        )

    def _current(self, generation: int) -> bool:
        return self.is_mounted and not self._leaving and generation == self._generation

    async def _load_turn(self, turn_id: str, generation: int, *, watch: bool, live: bool) -> None:
        previous_text = ""
        preview_text = ""
        cursor = 0
        try:
            async with asyncio.timeout(_WATCH_SECONDS if watch else None):
                while self._current(generation):
                    read_preview = live and len(preview_text) < _PREVIEW_LIMIT
                    view = await self.client.saved_turn_view(
                        turn_id, **({"after_text": cursor} if read_preview else {}),
                    )
                    if not self._current(generation):
                        return
                    status = view["status"]
                    for row in self.query(_SavedTurn):
                        if row.turn_id == turn_id:
                            row.confirm_status(status)
                    watching = watch and status == "running"
                    mode = "watching · W stops" if watching else "read-only"
                    self.query_one("#saved-turn-notice", Label).update(f"{turn_id} · {status} · {mode}")
                    body = view["text"]
                    text = strip_control(body) if body is not None else "No saved reply for this turn."
                    if status == "interrupted":
                        text = "Effects could not be confirmed. Verify what happened before trying again.\n\n" + text
                    if text != previous_text:
                        self.query_one("#saved-turn-text", Static).update(text)
                        self.query_one("#saved-turn-body", VerticalScroll).scroll_home(animate=False)
                        previous_text = text
                    if not watching:
                        return
                    if read_preview:
                        cursor = view["next_after_text"]
                        chunk = strip_control(view["preview"])
                        if chunk:
                            preview_text += chunk[:_PREVIEW_LIMIT - len(preview_text)]
                            suffix = "\n[Preview limit reached.]" if len(preview_text) >= _PREVIEW_LIMIT else ""
                            preview = self.query_one("#saved-turn-preview", Static)
                            preview.update(f"Live preview (incomplete)\n{preview_text}{suffix}")
                            preview.display = True
                    await asyncio.sleep(_WATCH_INTERVAL)
        except MnerysCliError:
            if self._current(generation):
                self.query_one("#saved-turn-notice", Label).update(
                    f"Could not confirm saved turn {turn_id}.\n{_RECHECK_HINT}",
                )
        except TimeoutError:
            if self._current(generation):
                self.query_one("#saved-turn-notice", Label).update(
                    f"Watch timed out for {turn_id}. The turn was not cancelled.\n{_RECHECK_HINT}",
                )
        finally:
            if self._current(generation):
                self._reading = False
                self._watching = None
                self._clear_preview()

    def action_close(self) -> None:
        self._leaving = True
        self.workers.cancel_group(self, "saved-turn-list")
        self.workers.cancel_group(self, "saved-turn-body")
        self.dismiss(None)
