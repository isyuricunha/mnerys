"""Session navigation and model selection screens (M4.4).

Every fact comes from the authenticated Gateway: the listing, the model
registry and the preference update (server-validated). The screens are
modals on top of the conversation; opening a session replaces the leading
ChatScreen so the current session survives ordinary navigation.
"""

from collections import Counter
from dataclasses import dataclass

from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Input, Label, ListItem, ListView

from mnerys_cli.async_client import SessionCreationUnconfirmed
from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.widgets import safe_markup, strip_control

SESSION_KEYS = {
    "enter": "open",
    "n": "new",
    "c": "model",
    "v": "switch archive view",
    "x": "archive or restore",
    "escape": "close",
}


@dataclass(frozen=True)
class ModelRoute:
    model: str
    endpoint_id: str
    host: str = ""


async def _read_model_picker(client, session_id: str) -> tuple[list[ModelRoute], dict]:
    models = await client.models()
    settings = await client.session_settings(session_id)
    routes: dict[tuple[str, str], ModelRoute] = {}
    for item in models if isinstance(models, list) else ():
        if not isinstance(item, dict):
            continue
        model, endpoint, host = item.get("id"), item.get("endpoint_id"), item.get("host")
        if isinstance(model, str) and model and isinstance(endpoint, str) and endpoint:
            routes.setdefault((model, endpoint), ModelRoute(model, endpoint, host if isinstance(host, str) else ""))
    return list(routes.values()), settings


@dataclass(frozen=True)
class SessionSelection:
    session_id: str
    from_archive: bool = False


class SessionsScreen(ModalScreen[SessionSelection | None]):
    """Open, create, archive or restore an owner-scoped session."""

    BINDINGS = [
        Binding("enter", "open", "Open session", show=False),
        Binding("n", "new_session", "New session"),
        Binding("c", "change_model", "Change model"),
        Binding("v", "toggle_archive_view", "Active / archived"),
        Binding("x", "change_archive_state", "Archive / restore"),
        Binding("escape", "close", "Close"),
    ]

    class SessionChosen(Message):
        def __init__(self, session_id: str, name: str) -> None:
            super().__init__()
            self.session_id = session_id
            self.name = name

    def __init__(
        self, client, current_session_id: str, *, on_model_changed=None, on_archive_changed=None,
        can_create=None,
    ):
        super().__init__()
        self.client = client
        self.current_session_id = current_session_id
        self.on_model_changed = on_model_changed
        self.on_archive_changed = on_archive_changed
        self.can_create = can_create
        self._archive_view = False
        self._archive_busy = False
        self._creation_unconfirmed = False
        self._reload_generation = 0
        self._items: list[dict] = []

    def compose(self):
        with Vertical(id="session-panel"):
            self.title_label = Label("Sessions", classes="help-title", markup=True)
            yield self.title_label
            yield Input(
                placeholder="New session name (enter to create)",
                id="new-session-input",
            )
            self.list_view = ListView(id="session-list")
            yield self.list_view
            self.notice = Label("", classes="help-line", markup=True)
            yield self.notice
            yield Label(
                "[class='help-line']enter open · n new · c open session model · v view · x archive/restore · escape close[/]",
                classes="help-line", markup=True,
            )

    async def on_mount(self) -> None:
        self.list_view.focus()
        await self.reload()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        await self._create_from_input()

    async def reload(self) -> None:
        self._reload_generation += 1
        generation = self._reload_generation
        archived = self._archive_view
        self._items = []
        await self.list_view.clear()
        try:
            sessions = await self.client.sessions(archived=True) if archived else await self.client.sessions()
        except MnerysCliError as exc:
            if generation == self._reload_generation:
                await self._notify(str(exc))
            return
        if generation != self._reload_generation:
            return
        self._items = sessions
        widgets = []
        names = [strip_control(item.get("name") or item["id"]).strip() or item["id"] for item in sessions]
        counts = Counter(names)
        for item, name in zip(sessions, names):
            session_id = item["id"]
            title = safe_markup(name)
            if counts[name] > 1:
                title += f"  (ID: {safe_markup(session_id)})"
            model = str(item.get("model") or "?")
            mode = str(item.get("mode") or "chat")
            marker = "▸" if session_id == self.current_session_id else " "
            widgets.append(
                ListItem(Label(
                    f"{marker} {title}  [class='help-line']{safe_markup(model)} / {safe_markup(mode)}[/]",
                    markup=True,
                ), id=f"session-{session_id}"),
            )

        await self.list_view.extend(widgets)

    async def _notify(self, text: str) -> None:
        self.notice.update(f"[class='error']{safe_markup(text)}[/]")

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        self.run_worker(self._open_highlighted(), exclusive=True, group="open-session")

    async def action_open(self) -> None:
        await self._open_highlighted()

    def _highlighted_session(self) -> dict | None:
        selected = self.list_view.highlighted_child
        if selected is None or not selected.id:
            return None
        session_id = str(selected.id).removeprefix("session-")
        return next((row for row in self._items if row.get("id") == session_id), None)

    async def _open_highlighted(self) -> None:
        if self.app.screen is not self or self._archive_busy:
            return
        item = self._highlighted_session()
        if item is None:
            return
        self.post_message(self.SessionChosen(
            str(item.get("id")), str(item.get("name") or ""),
        ))
        self.dismiss(SessionSelection(str(item["id"]), from_archive=self._archive_view))

    async def action_toggle_archive_view(self) -> None:
        if self._archive_busy:
            return
        self._archive_view = not self._archive_view
        self.title_label.update("Archived conversations" if self._archive_view else "Sessions")
        self.notice.update("")
        self.list_view.focus()
        await self.reload()

    async def action_change_archive_state(self) -> None:
        if self._archive_busy or self.app.screen is not self:
            return
        item = self._highlighted_session()
        if item is None:
            await self._notify("Highlight an exact conversation first.")
            return
        session_id = item["id"]
        archived = not self._archive_view
        self._archive_busy = True
        try:
            settings = await self.client.session_settings(session_id)
            if "revision" not in settings:
                raise MnerysCliError("The Gateway did not confirm the conversation revision.")
            receipt = await self.client.set_session_archived(
                session_id, archived=archived, expected_revision=settings["revision"],
            )
            if self.on_archive_changed is not None:
                self.on_archive_changed(session_id, archived, receipt["revision"])
            if self.app.screen is self:
                self.notice.update("Conversation archived." if archived else "Conversation restored.")
                await self.reload()
        except MnerysCliError as exc:
            if self.app.screen is self:
                await self._notify(f"Change not confirmed. {exc}")
        finally:
            self._archive_busy = False

    async def action_new_session(self) -> None:
        name_box = self.query_one("#new-session-input", Input)
        name_box.focus()
        await self._notify("type a name and press enter to create")

    async def _create_from_input(self) -> None:
        if self._creation_unconfirmed:
            await self._notify("Close and reopen the session list before retrying creation.")
            return
        if self.can_create is not None and not self.can_create():
            await self._notify("Finish or cancel the active turn before creating a conversation.")
            return
        name_box = self.query_one("#new-session-input", Input)
        name = name_box.value.strip() or "New session"
        try:
            created = await self.client.create_session(name=name)
        except SessionCreationUnconfirmed as exc:
            self._creation_unconfirmed = True
            await self._notify(f"{exc} Close and reopen the session list.")
            return
        except MnerysCliError as exc:
            name_box.placeholder = f"create failed: {strip_control(exc)}"
            return
        session_id = str(created.get("id") or "")
        if not session_id:
            name_box.placeholder = "create failed: no session id"
            return
        self.post_message(self.SessionChosen(session_id, name))
        self.dismiss(SessionSelection(session_id))

    async def action_change_model(self) -> None:
        session_id = self.current_session_id
        if session_id is None or self.app.screen is not self:
            return
        if self._archive_view:
            await self._notify("Return to active conversations to change a model.")
            return
        selected = self._highlighted_session()
        if selected is not None and selected["id"] != session_id:
            await self._notify("Open the highlighted conversation before changing its model.")
            return
        try:
            routes, settings = await _read_model_picker(self.client, session_id)
        except MnerysCliError:
            await self._notify("Could not confirm the current routes. Press C to check again.")
            return
        if not routes:
            await self._notify("The Gateway exposes no registered model routes to select.")
            return
        revision = settings.get("revision")
        if type(revision) is not int or revision < 0:
            await self._notify("The Gateway did not confirm a settings revision; model selection is unavailable.")
            return
        if self.app.screen is self:
            self.app.push_screen(ModelScreen(
                self.client, session_id, routes, revision=revision,
                current=(settings.get("model"), settings.get("endpoint_id")),
                on_chosen=self._apply_model,
            ))

    def _apply_model(self, route: ModelRoute, revision: int) -> None:
        if self.on_model_changed is not None:
            self.on_model_changed(route.model, route.endpoint_id, revision)
        self.run_worker(self.reload(), exclusive=True, group="sessions-reload")

    def action_close(self) -> None:
        self.dismiss(None)


class ModelScreen(ModalScreen[str]):
    """Pick one model; the server validates and persists the preference."""

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("r", "refresh_routes", "Refresh routes"),
    ]

    def __init__(
        self, client, session_id: str, routes: list[ModelRoute], *,
        revision: int, current: tuple[str | None, str | None], on_chosen=None,
    ):
        super().__init__()
        self.client = client
        self.session_id = session_id
        self.routes = routes
        self.revision = revision
        self.current = current
        self.on_chosen = on_chosen
        self._attempted = False

    def compose(self):
        with Vertical(id="model-panel"):
            yield Label(f"Select the session model · ID: {safe_markup(self.session_id)}",
                        classes="help-title", markup=True)
            self.list_view = ListView(id="model-list")
            yield self.list_view
            self.notice = Label("", classes="help-line", markup=True)
            yield self.notice
            yield Label(
                "[class='help-line']enter pick · r refresh routes · escape close[/]",
                classes="help-line", markup=True,
            )

    async def on_mount(self) -> None:
        await self._populate_routes()
        if self.list_view.index is None:
            self.notice.update("No saved route is in the current list. Use the arrow keys to select a route.")
        self.list_view.focus()

    async def _populate_routes(self) -> None:
        current_index = None
        for index, route in enumerate(self.routes):
            is_current = (route.model, route.endpoint_id) == self.current
            if is_current:
                current_index = index
            marker = "▸" if is_current else " "
            label = " · ".join(part for part in (route.host, route.endpoint_id) if part)
            await self.list_view.append(ListItem(
                Label(f"{marker} {safe_markup(route.model)}  [class='help-line']{safe_markup(label)}[/]", markup=True),
                id=f"model-{index}",
            ))
        # A same-name model on a different endpoint is not the saved route.
        self.list_view.index = current_index

    async def action_close(self) -> None:
        self.dismiss(None)

    async def action_refresh_routes(self) -> None:
        if self.app.screen is not self:
            return
        # A failed read must leave nothing actionable from the old review.
        self._attempted = True
        self.list_view.disabled = True
        self.routes = []
        await self.list_view.clear()
        try:
            routes, settings = await _read_model_picker(self.client, self.session_id)
            revision = settings.get("revision")
            if (
                not routes or type(revision) is not int or revision < 0
                or settings.get("archived") is True
            ):
                raise MnerysCliError("Gateway did not confirm selectable routes")
        except MnerysCliError:
            self.notice.update(
                "[class='error']Could not confirm the current routes. R to check again or Escape to close.[/]",
            )
            return
        if self.app.screen is not self:
            return
        self.routes, self.revision = routes, revision
        self.current = settings.get("model"), settings.get("endpoint_id")
        await self._populate_routes()
        self.notice.update(
            "Routes refreshed. Select a different route to make a change."
            if self.list_view.index is not None else
            "Routes refreshed. No saved route is in the current list. Use the arrow keys to select a route."
        )
        self._attempted = False
        self.list_view.disabled = False
        self.list_view.focus()

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        selected = event.item
        if self._attempted or self.app.screen is not self or selected is None or not selected.id:
            return
        try:
            index = int(str(selected.id).removeprefix("model-"))
            route = self.routes[index]
        except (ValueError, IndexError):
            return
        if (route.model, route.endpoint_id) == self.current:
            self.notice.update("Already saved. Select a different route to make a change.")
            return
        self._attempted = True
        self.list_view.disabled = True
        try:
            saved = await self.client.update_session(
                self.session_id, model=route.model, endpoint_id=route.endpoint_id,
                expected_revision=self.revision,
            )
            if (
                saved.get("model") != route.model or saved.get("endpoint_id") != route.endpoint_id
                or saved.get("revision") != self.revision + 1
            ):
                raise MnerysCliError("Gateway did not confirm the selected route")
        except MnerysCliError:
            self.notice.update(
                "[class='error']Change not confirmed. Press R to review the current routes without retrying the change.[/]",
            )
            return
        if self.app.screen is self:
            if self.on_chosen is not None:
                self.on_chosen(route, saved["revision"])
            self.dismiss(route.model)
