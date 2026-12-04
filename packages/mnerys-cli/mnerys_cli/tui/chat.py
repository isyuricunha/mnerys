"""The conversation screen: persisted history, streamed turns, cancellation.

One session at a time. History loads from the owner-scoped Gateway detail
endpoint; every sent message becomes a Gateway turn whose typed events the
pump applies exactly once. All input is untrusted; nothing renders raw.
"""

import logging
import uuid

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.content import Content
from textual.widgets import Label, Select, TextArea

from mnerys_cli.errors import MnerysCliError
from mnerys_cli.tui.events import TurnTracker
from mnerys_cli.tui.pump import TurnPump
from mnerys_cli.tui.search import SearchScreen, SearchSelection
from mnerys_cli.tui.notifications import NotificationHistoryScreen
from mnerys_cli.tui.onboarding import OnboardingStatusScreen
from mnerys_cli.tui.saved_turns import SavedTurnsScreen
from mnerys_cli.tui.tool_inventory import ToolInventoryScreen
from mnerys_cli.tui.workflows import WorkflowListScreen
from mnerys_cli.tui.working_directory import WorkingDirectoryScreen
from mnerys_cli.tui.widgets import (
    AssistantMessage,
    SystemNotice,
    UserMessage,
    connection_profile_label,
    safe_markup,
    strip_control,
    tracker_status_line,
    tool_line,
)

logger = logging.getLogger("mnerys.tui.chat")
_REASONING_LEVELS = ("auto", "off", "low", "medium", "high", "max")


class ChatInput(TextArea):
    """A multiline composer: Enter sends, Alt+Enter inserts a newline."""

    BINDINGS = [
        Binding("enter", "send", "Send", priority=True, show=False),
        Binding("alt+enter", "newline", "Newline", priority=True, show=False),
    ]

    class Submitted(Message):
        """The user finished composing one message."""

        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    def action_send(self) -> None:
        text = self.text.strip()
        if text:
            self.post_message(self.Submitted(text))
        self.clear()

    def action_newline(self) -> None:
        self.insert("\n")


_HISTORY_PAGE_SIZE = 200


def _history_page(detail: object, session_id: str) -> tuple[int, int, int] | None:
    """Validate the bounded Gateway page and exact conversation receipt."""
    if not isinstance(detail, dict):
        return None
    session = detail.get("session")
    if not isinstance(session, dict) or session.get("id") != session_id:
        return None
    offset, limit, total = (detail.get(key) for key in ("offset", "limit", "total"))
    if not all(type(value) is int for value in (offset, limit, total)):
        return None
    if not 0 <= offset <= total or not 1 <= limit <= 500:
        return None
    history = detail.get("history")
    if not isinstance(history, list) or len(history) > min(limit, total - offset):
        return None
    if not all(isinstance(entry, dict) for entry in history):
        return None
    if detail.get("has_more_before") is not (offset > 0):
        return None
    if detail.get("has_more_after") is not (offset + limit < total):
        return None
    return offset, limit, total


def _history_widget(entry: dict) -> UserMessage | AssistantMessage | None:
    content = entry.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    if entry.get("role") == "user":
        return UserMessage(content)
    if entry.get("role") == "assistant":
        return AssistantMessage()
    return None


class SavedHistoryScreen(ModalScreen[None]):
    """Read-only pages never replace live history or the unsent composer."""

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True),
        Binding("left", "previous", "Older", priority=True),
        Binding("right", "next", "Newer", priority=True),
        Binding("f5", "refresh_page", "Refresh", priority=True),
    ]
    DEFAULT_CSS = """
    SavedHistoryScreen { align: center middle; }
    SavedHistoryScreen #history-panel {
        width: 90%;
        height: 90%;
        padding: 0 1;
        border: round $primary;
        background: $surface;
    }
    SavedHistoryScreen #history-page { height: 1fr; }
    SavedHistoryScreen Label { height: auto; width: 1fr; }
    """

    def __init__(self, client, session_id: str, offset: int):
        super().__init__()
        self.client = client
        self.session_id = session_id
        self._initial_offset = offset
        self._page: tuple[int, int, int] | None = None
        self._busy = False
        self._history_dismissed = False

    def compose(self):
        with Vertical(id="history-panel"):
            yield Label("Saved conversation history · Read only", markup=False)
            yield Label("Loading saved history…", id="history-status", markup=False)
            yield VerticalScroll(id="history-page", can_focus=True)
            yield Label("← Older · → Newer · ↑↓ Scroll · F5 Refresh · Esc Close", markup=False)

    def on_mount(self) -> None:
        self.query_one("#history-page", VerticalScroll).focus()
        self._request_page(self._initial_offset)

    def action_close(self) -> None:
        self._history_dismissed = True
        self.dismiss(None)

    def action_previous(self) -> None:
        if self._page is not None:
            offset, limit, _ = self._page
            if offset:
                self._request_page(max(0, offset - limit))

    def action_next(self) -> None:
        if self._page is not None:
            offset, limit, total = self._page
            if offset + limit < total:
                self._request_page(offset + limit)

    def action_refresh_page(self) -> None:
        self._request_page(self._page[0] if self._page is not None else self._initial_offset)

    def _request_page(self, offset: int) -> None:
        if not self._busy and not self._history_dismissed:
            self._busy = True
            self.query_one("#history-status", Label).update("Loading saved history…")
            self.run_worker(self._load_page(offset), group="saved-history")

    async def _read_page(self, offset: int) -> dict | None:
        try:
            return await self.client.session_detail(
                self.session_id, limit=_HISTORY_PAGE_SIZE, offset=offset,
            )
        except MnerysCliError:
            return None

    async def _load_page(self, offset: int) -> None:
        try:
            detail = await self._read_page(offset)
            if self._history_dismissed or not self.is_mounted:
                return
            notice = self.query_one("#history-status", Label)
            panel = self.query_one("#history-page", VerticalScroll)
            page = _history_page(detail, self.session_id)
            moved = False
            # The Gateway clips a stale offset to total, not the last page.
            # This also covers an offset that is exactly the new total.
            if page and offset and page[1] == _HISTORY_PAGE_SIZE and page[0] == page[2] <= offset:
                total = page[2]
                offset = ((total - 1) // _HISTORY_PAGE_SIZE) * _HISTORY_PAGE_SIZE if total else 0
                moved = True
                if total:
                    detail = await self._read_page(offset)
                    if self._history_dismissed or not self.is_mounted:
                        return
                    page = _history_page(detail, self.session_id)
            if (
                page is None or page[:2] != (offset, _HISTORY_PAGE_SIZE)
                or (offset and offset == page[2])
            ):
                if moved:
                    # A confirmed shrink may have removed the old page.
                    await panel.remove_children()
                    self._page = None
                    self._initial_offset = 0
                notice.update("Could not confirm this page. Press F5 to refresh.")
                return
            await panel.remove_children()
            if self._history_dismissed:
                return
            for entry in detail["history"]:
                widget = _history_widget(entry)
                if widget is not None:
                    await panel.mount(widget)
                    if isinstance(widget, AssistantMessage):
                        widget.set_text(entry["content"])
            if self._history_dismissed:
                return
            self._page = page
            start, limit, total = page
            panel.scroll_home(animate=False, force=True)
            status = f"History records {start + 1}–{min(start + limit, total)} of {total}." if total else "No saved history."
            if total and not detail["history"]:
                status += " No visible messages on this page."
            if moved:
                status = "History changed. " + status
            notice.update(status)
        finally:
            self._busy = False


class ChatScreen(Screen[None]):
    """One Gateway session's conversation."""

    BINDINGS = [
        Binding("escape", "cancel_turn", "Cancel turn", priority=True, show=False),
        Binding("ctrl+r", "refresh_reasoning", "Refresh reasoning", priority=True, show=False),
        Binding("ctrl+f", "open_search", "Search saved messages", priority=True, show=False),
        Binding("ctrl+s", "open_sessions", "Sessions", priority=True, show=False),
        Binding("f2", "open_onboarding", "Setup checklist", priority=True, show=False),
        Binding("f3", "open_working_directory", "Saved working directory", priority=True, show=False),
        Binding("f4", "open_workflows", "Saved workflows", priority=True, show=False),
        Binding("f6", "open_saved_turns", "Saved turns", priority=True, show=False),
        Binding("f7", "open_notification_history", "Notification history", priority=True, show=False),
        Binding("f9", "open_saved_history", "Saved history", priority=True),
        Binding("f10", "open_tool_inventory", "Advertised tools", priority=True, show=False),
        Binding("a", "approve", "Approve", priority=True, show=False),
        Binding("d", "deny", "Deny", priority=True, show=False),
    ]


    def __init__(
        self, client, session_id: str, *, session_name: str = "",
        search_preview: bool = False, initial_history: dict | None = None,
    ):
        super().__init__()
        self.client = client
        self.session_id = session_id
        self.session_name = session_name
        self._search_preview = search_preview
        self._initial_history = initial_history
        self._history_offset = 0
        self._refreshing_history = False
        self._session_archived = False
        self.session_model: str | None = None
        self.session_endpoint_id: str | None = None
        self.session_revision: int | None = None
        self._limits_request = 0
        self.model_limits: dict | None = None
        self.active_pump: TurnPump | None = None
        self.pending_approval_id: str | None = None
        self._decision_allowed_here = False
        self._approval_bar = None
        self._sending = False
        self._active_message: AssistantMessage | None = None
        self._active_tracker: TurnTracker | None = None
        self.reasoning_preference: str | None = None
        self._reasoning_busy = False

    def compose(self):
        with Vertical():
            self.header = SystemNotice("", tone="muted")
            yield self.header
            self.conversation = VerticalScroll(id="conversation")
            yield self.conversation
            yield Select(
                [(f"Reasoning · {value.title()}", value) for value in _REASONING_LEVELS],
                allow_blank=True, prompt="Reasoning · not confirmed", id="reasoning-choice", disabled=True,
            )
            yield ChatInput(
                id="composer", placeholder="Message the Gateway… (Enter sends, Alt+Enter newline)",
                soft_wrap=True, disabled=self._session_archived or self._search_preview,
            )

    async def on_mount(self) -> None:
        self._update_header()
        detail, self._initial_history = self._initial_history, None
        await self.reload_history(detail)
        if self._begin_reasoning_io():
            await self._load_reasoning_preference()
        # Keyboard-first: typing must land in the composer the moment the
        # conversation opens; the scroll list otherwise keeps the focus.
        await self._focus_composer()

    async def _focus_composer(self) -> None:
        composer = self.query_one(ChatInput)
        if not composer.disabled:
            composer.focus()

    def _render_reasoning_preference(self) -> None:
        selector = self.query_one("#reasoning-choice", Select)
        # Textual queues Changed even for programmatic assignments. Suppress
        # it at the widget rather than letting a read become a write.
        with selector.prevent(Select.Changed):
            selector.value = self.reasoning_preference or Select.NULL
        selector.disabled = self._reasoning_busy or self.reasoning_preference is None
        if selector.disabled:
            selector.expanded = False

    def _begin_reasoning_io(self) -> bool:
        if self._search_preview or self._reasoning_busy:
            return False
        self._reasoning_busy = True
        self.reasoning_preference = None
        self._render_reasoning_preference()
        return True

    def action_refresh_reasoning(self) -> None:
        if self._begin_reasoning_io():
            self.run_worker(self._load_reasoning_preference, group="account-reasoning")

    async def _load_reasoning_preference(self) -> None:
        try:
            response = await self.client.reasoning()
            effort = response.get("effort")
            if effort not in _REASONING_LEVELS:
                raise MnerysCliError("Gateway returned an invalid reasoning preference")
            self.reasoning_preference = effort
        except MnerysCliError as exc:
            await self.conversation.mount(SystemNotice(
                f"could not load reasoning preference: {safe_markup(exc)}. Ctrl+R to check again.",
                tone="error",
            ))
        finally:
            self._reasoning_busy = False
            self._render_reasoning_preference()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "reasoning-choice" or self._search_preview or self._reasoning_busy:
            return
        value = event.value
        if self.reasoning_preference is None or value not in _REASONING_LEVELS:
            self._render_reasoning_preference()
            return
        if value != self.reasoning_preference and self._begin_reasoning_io():
            self.run_worker(self._save_reasoning_preference(value), group="account-reasoning")

    async def _save_reasoning_preference(self, value: str) -> None:
        try:
            response = await self.client.set_reasoning(value)
            if response.get("effort") != value:
                raise MnerysCliError("Gateway did not confirm the requested reasoning preference")
            self.reasoning_preference = value
            await self.conversation.mount(SystemNotice(
                f"Global reasoning: {value} (Chat, Utility, Research)",
            ))
        except MnerysCliError as exc:
            await self.conversation.mount(SystemNotice(
                f"reasoning preference not confirmed: {safe_markup(exc)}. Ctrl+R to check again.",
                tone="error",
            ))
        finally:
            self._reasoning_busy = False
            self._render_reasoning_preference()

    def _update_header(self) -> None:
        name = strip_control(self.session_name or self.session_id)
        model = strip_control(self.session_model or "default")
        route = f" · route {strip_control(self.session_endpoint_id)}" if self.session_endpoint_id else ""
        limits = self.model_limits or {}
        def fmt(field, source):
            value = limits.get(field)
            if not isinstance(value, int) or value <= 0:
                return "unknown"
            labels = {
                "provider": "provider", "models_dev": "catalog",
                "built_in": "estimate", "override": "override",
            }
            provenance = labels.get(str(limits.get(source) or ""), "unknown")
            return f"{value:,} ({provenance})"
        size = (
            f"context {fmt('context_length', 'context_source')}"
            f" · max output {fmt('max_output_tokens', 'max_output_source')}"
        )
        archived = " · archived · read-only" if self._session_archived else ""
        if self._search_preview and not archived:
            archived = " · read-only preview"
        keys = "escape close preview" if self._search_preview else "ctrl+s sessions · ctrl+f search · ctrl+r reasoning"
        connection = connection_profile_label(getattr(self.app, "profile", None))
        self.header.update(Content.from_markup(
            "[b]$name[/]  [class='help-line']model $model$route · connection: $connection · "
            "$size$archived · $keys[/]",
            name=name, model=model, route=route, connection=connection,
            size=size, archived=archived, keys=keys,
        ))

    def _limit_route(self) -> tuple[str | None, str | None, int | None]:
        return self.session_model, self.session_endpoint_id, self.session_revision

    async def _refresh_model_limits(self) -> None:
        self._limits_request += 1
        attempt = self._limits_request
        selected_route = self._limit_route()
        try:
            limits = await self.client.model_limits(self.session_id)
        except MnerysCliError:
            limits = None
        if attempt != self._limits_request or selected_route != self._limit_route():
            return
        if not isinstance(limits, dict) or (
            (self.session_endpoint_id is not None or self.session_revision is not None)
            and (
                limits.get("session_id") != self.session_id
                or (limits.get("model"), limits.get("endpoint_id"), limits.get("revision")) != selected_route
            )
        ):
            limits = None
        self.model_limits = limits
        self._update_header()

    async def reload_history(self, detail: dict | None = None, *, refresh_current: bool = False) -> None:
        """Load saved history without replacing a current chat on an uncertain read."""
        if not refresh_current:
            await self.conversation.remove_children()
        try:
            if detail is None:
                detail = await self.client.session_detail(self.session_id)
        except MnerysCliError as exc:
            await self.conversation.mount(
                SystemNotice(f"could not load history: {safe_markup(exc)}", tone="error"),
            )
            return
        meta = detail.get("session") if isinstance(detail, dict) else None
        if not isinstance(meta, dict) or meta.get("id") != self.session_id:
            await self.conversation.mount(
                SystemNotice("Could not confirm the selected conversation.", tone="error"),
            )
            return
        page = _history_page(detail, self.session_id)
        latest_unconfirmed = False
        if page and detail["has_more_after"]:
            offset = max(0, page[2] - _HISTORY_PAGE_SIZE)
            try:
                latest = await self.client.session_detail(
                    self.session_id, limit=_HISTORY_PAGE_SIZE, offset=offset,
                )
            except MnerysCliError:
                latest = None
            receipt = _history_page(latest, self.session_id)
            if receipt and receipt[:2] == (offset, _HISTORY_PAGE_SIZE) and not latest["has_more_after"]:
                detail, page, meta = latest, receipt, latest["session"]
            else:
                latest_unconfirmed = True
        if refresh_current:
            # The search detail read may finish after a new turn starts or a
            # different screen opens. Do not disturb that interaction.
            if self.app.screen is not self:
                return
            if self._history_refresh_blocked():
                await self.conversation.mount(SystemNotice(
                    "A turn is still settling. Press F9 to read saved history.", tone="pending",
                ))
                return
            if not page or latest_unconfirmed or meta.get("archived") is not False:
                await self.conversation.mount(SystemNotice(
                    "Latest saved history could not be confirmed. Press F9 to browse.", tone="pending",
                ))
                self.conversation.scroll_end(animate=False, force=True)
                return
            self._refreshing_history = True
            self.query_one(ChatInput).disabled = True
        try:
            if refresh_current:
                await self.conversation.remove_children()
            if latest_unconfirmed:
                await self.conversation.mount(SystemNotice(
                    "Latest saved history could not be confirmed. Press F9 to browse.", tone="pending",
                ))
            self._history_offset = ((page[2] - 1) // _HISTORY_PAGE_SIZE) * _HISTORY_PAGE_SIZE if page and page[0] else 0
            if page and page[0]:
                await self.conversation.mount(SystemNotice("Showing recent history. Press F9 for older pages."))
            if not refresh_current:
                if type(meta.get("archived")) is bool:
                    self._session_archived = meta["archived"]
                    self.query_one(ChatInput).disabled = self._session_archived or self._search_preview
                self.session_model = meta.get("model") or self.session_model
                self.session_endpoint_id = meta.get("endpoint_id") or None
                revision = meta.get("revision")
                self.session_revision = revision if type(revision) is int and revision >= 0 else None
                await self._refresh_model_limits()
            for entry in detail.get("history", []):
                await self._mount_history_entry(entry)
            self.conversation.scroll_end(animate=False, force=True)
        finally:
            if refresh_current:
                self._refreshing_history = False
                if self.is_mounted:
                    self.query_one(ChatInput).disabled = self._session_archived or self._search_preview

    def _history_refresh_blocked(self) -> bool:
        # Even a cancelling pump or an approval waiting after its stream
        # ended still owns widgets in the current transcript.
        return (self._refreshing_history or self._sending or self.active_pump is not None
                or self.pending_approval_id is not None)

    def action_open_saved_history(self) -> None:
        self.app.push_screen(
            SavedHistoryScreen(self.client, self.session_id, self._history_offset),
            callback=lambda _: self._focus_composer(),
        )

    def action_open_onboarding(self) -> None:
        self.app.push_screen(OnboardingStatusScreen(self.client))

    def action_open_working_directory(self) -> None:
        self.app.push_screen(WorkingDirectoryScreen(self.client, self.session_id))

    def action_open_workflows(self) -> None:
        self.app.push_screen(
            WorkflowListScreen(self.client),
            callback=lambda _: self._focus_composer(),
        )

    def action_open_saved_turns(self) -> None:
        self.app.push_screen(
            SavedTurnsScreen(self.client, self.session_id),
            callback=lambda _: self._focus_composer(),
        )

    def action_open_notification_history(self) -> None:
        self.app.push_screen(
            NotificationHistoryScreen(self.client),
            callback=lambda _: self._focus_composer(),
        )

    def action_open_tool_inventory(self) -> None:
        self.app.push_screen(ToolInventoryScreen(self.client))

    def action_open_search(self) -> None:
        if not self._search_preview:
            self.app.push_screen(SearchScreen(self.client), callback=self._on_search_picked)

    async def _on_search_picked(self, selected: SearchSelection | None) -> None:
        if selected is None:
            await self._focus_composer()
            return
        try:
            opened = await self.client.session_detail(selected.session_id)
        except MnerysCliError as exc:
            if self.app.screen is self:
                await self.conversation.mount(SystemNotice(
                    f"Could not open search result: {safe_markup(exc)}", tone="error",
                ))
                self.conversation.scroll_end(animate=False, force=True)
                await self._focus_composer()
            return
        if self.app.screen is not self:
            return
        meta = opened.get("session") if isinstance(opened, dict) else None
        if not isinstance(meta, dict) or meta.get("id") != selected.session_id or type(meta.get("archived")) is not bool:
            message = "Could not confirm the selected conversation."
        elif not selected.archived and meta["archived"]:
            message = "The conversation is no longer in the active search scope."
        else:
            message = None
        if message:
            await self.conversation.mount(SystemNotice(message, tone="error"))
            self.conversation.scroll_end(animate=False, force=True)
            await self._focus_composer()
            return
        if selected.archived:
            # A result restored after the search is still a read-only preview.
            preview = ChatScreen(self.client, selected.session_id, search_preview=True, initial_history=opened)
            await self.app.push_screen(preview, callback=lambda _: self._focus_composer())
            return
        if selected.session_id == self.session_id and not self._session_archived:
            await self.reload_history(opened, refresh_current=True)
            if self.app.screen is self:
                await self._focus_composer()
            return
        await self._replace_chat(selected.session_id, meta, initial_history=opened)

    async def action_open_sessions(self) -> None:
        if self._search_preview:
            return
        from mnerys_cli.tui.sessions import SessionsScreen

        def on_model_changed(model: str, endpoint_id: str, revision: int) -> None:
            self.session_model = model
            self.session_endpoint_id = endpoint_id
            self.session_revision = revision
            self.model_limits = None
            self._update_header()
            self.run_worker(
                self._refresh_model_limits(), exclusive=False, exit_on_error=False,
            )

        def on_archive_changed(session_id: str, archived: bool, revision: int | None) -> None:
            if session_id != self.session_id:
                return
            self._session_archived = archived
            self.session_revision = revision
            self.query_one(ChatInput).disabled = archived
            self._update_header()

        screen = SessionsScreen(
            self.client, self.session_id, on_model_changed=on_model_changed,
            on_archive_changed=on_archive_changed,
            can_create=lambda: not self._conversation_busy(),
        )
        self.app.push_screen(screen, callback=self._on_session_picked)

    async def _on_session_picked(self, selected) -> None:
        if not selected:
            # Cancelling the picker returns to this conversation with the
            # composer ready for the next keystroke.
            await self._focus_composer()
            return
        session_id = selected.session_id
        try:
            opened = await self.client.session_detail(session_id)
        except MnerysCliError:
            opened = None
        if self.app.screen is not self:
            return
        meta = opened.get("session") if isinstance(opened, dict) else None
        if not isinstance(meta, dict) or meta.get("id") != session_id:
            message = "Could not open conversation. Reopen the list and try again."
        elif selected.from_archive and meta.get("archived") is not True:
            # A restore in another client must not turn a stale archived
            # selection into a writable chat or discard the original draft.
            message = "This conversation is no longer confirmed archived. Reopen the list and try again."
        else:
            message = None
        if message:
            await self.conversation.mount(SystemNotice(message, tone="error"))
            self.conversation.scroll_end(animate=False, force=True)
            await self._focus_composer()
            return
        if session_id == self.session_id:
            # Keep this composer and any running turn, even if the other
            # client changed the archive state while the picker was open.
            archived = meta.get("archived")
            if type(archived) is bool:
                self._session_archived = archived
                self.query_one(ChatInput).disabled = archived
            self.session_name = str(meta.get("name") or "")
            prior_route = self._limit_route()
            self.session_model = meta.get("model") or self.session_model
            self.session_endpoint_id = meta.get("endpoint_id") or None
            revision = meta.get("revision")
            self.session_revision = revision if type(revision) is int and revision >= 0 else None
            if self._limit_route() != prior_route:
                self.model_limits = None
                self.run_worker(self._refresh_model_limits(), exit_on_error=False)
            self._update_header()
            await self._focus_composer()
            return
        await self._replace_chat(session_id, meta, initial_history=opened)

    def _conversation_busy(self) -> bool:
        return self._refreshing_history or self._sending or self._tracker_is_live()

    async def _replace_chat(self, selected: str, meta: dict, *, initial_history: dict | None = None) -> None:
        if self.app.screen is not self:
            return
        if self._conversation_busy():
            await self.conversation.mount(SystemNotice(
                "Finish or cancel the active turn before switching conversations.", tone="pending",
            ))
            self.conversation.scroll_end(animate=False, force=True)
            await self._focus_composer()
            return
        name = str(meta.get("name") or "")
        new_chat = ChatScreen(
            self.client, selected, session_name=name, initial_history=initial_history,
        )
        new_chat._session_archived = meta.get("archived") is True
        new_chat.session_model = meta.get("model") or None
        new_chat.session_endpoint_id = meta.get("endpoint_id") or None
        revision = meta.get("revision")
        new_chat.session_revision = revision if type(revision) is int and revision >= 0 else None
        self.app.pop_screen()
        await self.app.push_screen(new_chat)

    async def _mount_history_entry(self, entry: dict) -> None:
        widget = _history_widget(entry)
        if widget is not None:
            await self.conversation.mount(widget)
            if isinstance(widget, AssistantMessage):
                widget.set_text(entry["content"])

    async def on_chat_input_submitted(self, event: ChatInput.Submitted) -> None:
        await self.send_user_message(event.text)

    async def send_user_message(self, text: str) -> None:
        """Start one Gateway turn and stream its typed events.

        The sending flag is held from the guard check until the pump owns
        the turn, so a second Enter during the create-then-mount window can
        never start a duplicate turn.
        """
        if self._search_preview or self._refreshing_history:
            return
        if self._session_archived:
            await self.conversation.mount(SystemNotice(
                "Restore this archived conversation before sending a message.", tone="pending",
            ))
            return
        if self._sending or self._tracker_is_live():
            await self.conversation.mount(SystemNotice(
                "a turn is already streaming; cancel it first (escape)",
                tone="pending",
            ))
            return
        await self.conversation.mount(UserMessage(text))
        self.conversation.scroll_end(animate=False, force=True)
        self._sending = True
        try:
            created = await self.client.create_turn(
                self.session_id, text, mode="chat",
                idempotency_key=uuid.uuid4().hex,
            )
            turn_id = str(created.get("turn_id") or "")
            if not turn_id:
                await self.conversation.mount(SystemNotice(
                    "the Gateway accepted the turn without a turn id", tone="error",
                ))
                return
            tracker = TurnTracker()
            self._active_tracker = tracker
            block = AssistantMessage()
            self._active_message = block
            await self.conversation.mount(block)
            notice = SystemNotice("turn streaming…", tone="pending")
            await self.conversation.mount(notice)
            self.conversation.scroll_end(animate=False, force=True)

            async def on_event(kind: str) -> None:
                await self._on_turn_event(kind, tracker, block)

            pump = TurnPump(self.client, turn_id, self.session_id, tracker, on_event)
            # The pump now owns the turn; only then may the sending flag drop.
            self.active_pump = pump

            async def finish() -> None:
                try:
                    status = await pump.run()
                except MnerysCliError as exc:
                    notice.set_tone("error")
                    notice.update(f"stream lost: {safe_markup(exc)}")
                    return
                finally:
                    self.active_pump = None
                notice.set_tone("ok" if status == "completed" else "pending")
                notice.update(tracker_status_line(tracker))
                block.set_text(tracker.rendered_text)
                self.conversation.scroll_end(animate=False, force=True)

            self.run_worker(finish, exclusive=True, group=f"turn-{turn_id}")
        except MnerysCliError as exc:
            await self.conversation.mount(SystemNotice(
                safe_markup(exc), tone="error",
            ))
        finally:
            self._sending = False

    async def _on_turn_event(self, kind: str, tracker: TurnTracker, block) -> None:
        if kind.startswith("tool."):
            await self.conversation.mount(SystemNotice(
                tool_line(kind, tracker.tool_events[-1][1]),
            ))
        elif kind == "approval.requested":
            await self._show_approval(tracker.approval_id)
        elif kind == "approval.decided":
            await self._clear_approval()
        elif kind == "turn.awaiting_approval":
            await self._show_approval(tracker.approval_id)
        elif kind == "turn.failed" and tracker.failure_code == "interrupted":
            await self._clear_approval(outcome="interrupted; start a new turn")
        elif kind == "message.delta":
            block.set_text(tracker.rendered_text)
            self.conversation.scroll_end(animate=False, force=True)
        elif kind == "message.final":
            block.set_text(tracker.rendered_text)

    async def _show_approval(self, approval_id) -> None:
        """Mount one human-readable pending approval card (display only)."""
        from mnerys_cli.tui.widgets import ApprovalBar

        if self.pending_approval_id == approval_id and self._approval_bar is not None:
            return
        approval_id = str(approval_id or "")
        if not approval_id:
            await self.conversation.mount(SystemNotice(
                "the Gateway requested an approval without an id",
                tone="error",
            ))
            return
        self.pending_approval_id = approval_id
        self._decision_allowed_here = False
        bar = ApprovalBar(approval_id, "the Gateway needs a decision")
        self._approval_bar = bar
        await self.conversation.mount(bar)
        self.conversation.scroll_end(animate=False, force=True)
        try:
            payload = await self.client.approval_preview(approval_id, self.session_id)
        except (MnerysCliError, ValueError, RecursionError):
            payload = None
        if self._approval_bar is not bar or self.pending_approval_id != approval_id:
            return
        valid = (
            isinstance(payload, dict) and payload.get("approval_id") == approval_id
            and payload.get("session_id") == self.session_id
        )
        if not valid:
            bar.set_outcome("not confirmed. Check the saved state in Web.")
            return
        question = payload.get("question")
        self._decision_allowed_here = payload.get("decision_allowed_here") is True
        bar.set_pending(
            question if isinstance(question, str) and question else "The Gateway needs a decision.",
            can_decide=self._decision_allowed_here,
        )
        if self._decision_allowed_here:
            bar.focus()

    async def _clear_approval(self, *, outcome="decided by the Gateway") -> None:
        if self._approval_bar is not None:
            self._approval_bar.set_outcome(outcome)
        self.pending_approval_id = None
        self._decision_allowed_here = False
        self._approval_bar = None
        # The decision window is over; typing returns to the composer.
        await self._focus_composer()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {"approve", "deny"}:
            return self._decision_allowed_here and self.focused is self._approval_bar
        return super().check_action(action, parameters)

    async def action_approve(self) -> None:
        await self._decide("approve")

    async def action_deny(self) -> None:
        await self._decide("deny")

    async def _decide(self, decision: str) -> None:
        """Submit one decision through the sealed server store."""
        approval_id = self.pending_approval_id
        bar = self._approval_bar
        if not approval_id or bar is None or not self._decision_allowed_here:
            return
        self._decision_allowed_here = False
        status = "denied" if decision == "deny" else "consumed"
        try:
            result = await self.client.decide_approval(approval_id, self.session_id, decision)
            if (
                not isinstance(result, dict) or result.get("approval_id") != approval_id
                or result.get("decision") != decision or result.get("status") != status
            ):
                raise MnerysCliError("Gateway did not confirm the exact decision")
        except MnerysCliError:
            status = "decision not confirmed; check the saved state in Web."
        if self._approval_bar is bar:
            bar.set_outcome(status)
            await self._focus_composer()

    def _tracker_is_live(self) -> bool:
        return self.active_pump is not None and not self.active_pump._cancel_requested

    async def action_cancel_turn(self) -> None:
        if self._search_preview:
            self.dismiss(None)
            return
        """Cancel the exact active turn; the server remains the authority.

        A silent no-op when nothing streams, so closing screens and help
        navigation never produce noise.
        """
        pump = self.active_pump
        if pump is None:
            return
        try:
            await self.client.cancel_turn(pump.turn_id, pump.session_id)
            pump.request_cancel()
        except MnerysCliError as exc:
            await self.conversation.mount(SystemNotice(
                f"cancel request failed: {safe_markup(exc)}", tone="error",
            ))
