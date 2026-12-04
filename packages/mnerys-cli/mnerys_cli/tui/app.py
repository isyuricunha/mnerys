"""The Mnerys Textual application shell (M4.2).

One connection panel, real Gateway discovery data and a help screen. The
application is a client adapter: it renders only what the authenticated
Gateway returns and owns no session, policy or approval state.
"""

import sys

from textual.app import App, ComposeResult
from textual.content import Content
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Footer, Header, Static

from mnerys_cli.version import distribution_version

# Eclipse: the Mnerys visual language adapted to terminals. Dark canvas,
# teal accent, warm off-white text; every color degrades on limited palettes
# through Rich's quantization.
ECLIPSE_CSS = """
$eclipse-canvas: #17191c;
$eclipse-surface: #1c2023;
$eclipse-surface-high: #22272a;
$eclipse-border: #3c4248;
$eclipse-text: #e8e4dc;
$eclipse-muted: #9ba7a9;
$eclipse-teal: #46c2b3;
$eclipse-teal-bright: #87e2d8;

Screen {
    background: $eclipse-canvas;
    color: $eclipse-text;
}

#dashboard {
    height: auto;
    margin: 1 2;
    padding: 1 2;
    background: $eclipse-surface;
    border: round $eclipse-border;
}

#dashboard-title {
    color: $eclipse-teal-bright;
    text-style: bold;
    margin-bottom: 1;
}

#dashboard-detail {
    color: $eclipse-muted;
}

#connection-status {
    margin: 0 2 1 2;
    color: $eclipse-muted;
}

#connection-status.ok { color: $eclipse-teal-bright; }
#connection-status.error { color: #e8836f; text-style: bold; }

.approval {
    margin: 0 2 1 2;
    padding: 1 2;
    background: rgba(70, 194, 179, 0.10);
    border: round rgba(70, 194, 179, 0.45);
    color: $eclipse-text;
}

HelpScreen, ConversationLinkScreen {
    align: center middle;
    background: rgba(23, 25, 28, 0.92);
}

#help-panel, #conversation-link-panel {
    width: 72;
    height: auto;
    max-height: 90%;
    padding: 1 2;
    background: $eclipse-surface-high;
    border: round $eclipse-border;
}

#help-panel {
    width: 94%;
    max-width: 72;
    height: 90%;
    max-height: 24;
}

#help-shortcuts {
    height: 1fr;
}

#help-panel Label {
    width: 1fr;
    height: auto;
}

#help-panel .help-title {
    color: $eclipse-teal-bright;
    text-style: bold;
    margin-bottom: 1;
}

#help-panel .help-line {
    color: $eclipse-text;
}

#help-panel .help-keys {
    color: $eclipse-teal;
    text-style: bold;
}
"""


class HelpScreen(ModalScreen[None]):
    """Keyboard shortcut discovery with native scrolling."""

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close"),
        Binding("question_mark", "close", "Close", show=False),
    ]

    def compose(self) -> ComposeResult:
        from textual.widgets import Label

        with Vertical(id="help-panel"):
            yield Label(
                "Mnerys keyboard shortcuts", classes="help-title", markup=True,
            )
            with VerticalScroll(id="help-shortcuts", can_focus=True):
                for keys, description in (
                    ("q / ctrl+q", "exit Mnerys (cancels an active turn first)"),
                    ("? / F1", "show this help (F1 works while composing)"),
                    ("r", "re-check the Gateway connection"),
                    ("ctrl+s", "open the session list"),
                    ("ctrl+f", "search saved messages"),
                    ("F2", "read setup checklist progress"),
                    ("F3", "read the saved working directory"),
                    ("F4", "list active or paused saved workflows"),
                    ("F6", "read saved turns for this conversation"),
                    ("F7", "read recent workflow notification receipts"),
                    ("F8", "show the Web URL and export command for the active conversation"),
                    ("F9", "read saved conversation history"),
                    ("F10", "read advertised tool names"),
                    ("ctrl+r", "refresh the saved account reasoning preference"),
                    ("enter", "send the composed message"),
                    ("alt+enter", "insert a newline in the composer"),
                    ("escape", "cancel the streaming turn / close a modal"),
                ):
                    yield Label(
                        f"[class='help-keys']{keys}[/]  [class='help-line']{description}[/]",
                        classes="help-line", markup=True,
                    )
            yield Label("↑/↓ · Home/End · Esc close", markup=False)

    def on_mount(self) -> None:
        self.query_one("#help-shortcuts", VerticalScroll).focus()

    def action_close(self) -> None:
        self.app.pop_screen()


class ConversationLinkScreen(ModalScreen[None]):
    """Display the verified link and manual export command as plain text."""

    BINDINGS = [Binding("escape", "close", "Close", show=False)]

    def __init__(self, url: str, export_command: str | None) -> None:
        super().__init__()
        self.url = url
        self.export_command = export_command

    def compose(self) -> ComposeResult:
        with Vertical(id="conversation-link-panel"):
            yield Static("Conversation Web URL", markup=False)
            yield Static(self.url, id="conversation-web-url", markup=False)
            terminal = "PowerShell" if sys.platform == "win32" else "shell"
            yield Static(f"Export JSON manually ({terminal})", markup=False)
            yield Static(
                self.export_command or "Cannot safely display the active profile name.",
                id="conversation-export-command", markup=False,
            )
            yield Static("Escape to close", markup=False)

    def action_close(self) -> None:
        self.dismiss()


class MnerysTui(App[None]):
    """The first-party Mnerys terminal experience."""

    TITLE = "Mnerys"
    CSS = ECLIPSE_CSS
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+q", "quit", "Quit, always"),  # works while composing
        Binding("question_mark", "help", "Help"),
        Binding("f1", "help", "Help"),  # works while composing
        Binding("r", "refresh", "Refresh"),
        Binding("f8", "show_conversation_link", "Conversation Web URL", show=False),
    ]

    def __init__(self, client, endpoint: str, *, profile: str | None = None):
        super().__init__()
        self.client = client
        self.endpoint = endpoint
        self.profile = profile
        self._refreshing = False
        self._startup_creation_unconfirmed = False

    def compose(self) -> ComposeResult:
        yield Header(icon="◆")
        yield Static("", id="connection-status")
        with Vertical(id="dashboard"):
            yield Static("Mnerys", id="dashboard-title", markup=True)
            yield Static("", id="dashboard-detail", markup=True)
        yield Footer()

    async def on_mount(self) -> None:
        self.set_focus(None)
        await self.action_refresh()

    async def action_refresh(self) -> None:
        """Re-check the Gateway connection with real discovery data."""
        if self._refreshing:
            return  # In particular, do not cancel a startup POST to refresh.
        self._refreshing = True
        status = self.query_one("#connection-status", Static)
        detail = self.query_one("#dashboard-detail", Static)
        status.remove_class("ok")
        status.remove_class("error")
        status.update("connecting to the Gateway…")
        detail.update("")
        self.run_worker(self._connection_cycle, group="connect")

    async def _connection_cycle(self) -> None:
        try:
            await self._refresh_connection()
        finally:
            self._refreshing = False

    async def _refresh_connection(self) -> None:
        from mnerys_cli.tui.widgets import connection_profile_label, safe_markup
        status = self.query_one("#connection-status", Static)
        detail = self.query_one("#dashboard-detail", Static)
        code, _body = await self.client.health()
        if code != 200:
            status.add_class("error")
            status.update(f"Gateway unreachable (HTTP {code or 'no connection'})")
            return
        try:
            models = await self.client.models()
            agents = await self.client.agents()
        except Exception as exc:  # auth and network errors are user-facing
            status.add_class("error")
            status.update(f"Gateway rejected the connection: {safe_markup(exc)}")
            return
        status.add_class("ok")
        status.update(Content(f"connected · connection: {connection_profile_label(self.profile)}"))
        detail.update(
            f"[b]Endpoint[/b] {safe_markup(self.endpoint)}\n"
            f"[b]Version[/b] {safe_markup(self._version())}\n"
            f"[b]Models[/b] {len(models)} visible  "
            f"[b]Agents[/b] {safe_markup(', '.join(str(a.get('id')) for a in agents) or 'none')}",
        )
        await self._open_conversation()

    async def _open_conversation(self) -> None:
        """Open the most recent session, or create one when none exists."""
        from mnerys_cli.async_client import SessionCreationUnconfirmed
        from mnerys_cli.errors import MnerysCliError
        from mnerys_cli.tui.chat import ChatScreen

        if self.screen is not self.default_screen:
            return  # a conversation screen already leads the stack
        try:
            sessions = await self.client.sessions()
        except MnerysCliError as exc:
            await self._notify(str(exc))
            return
        try:
            if sessions:
                session_id = str(sessions[0].get("id") or "")
                name = str(sessions[0].get("name") or "")
            else:
                if self._startup_creation_unconfirmed:
                    await self._notify(
                        "No saved conversation appeared. Refresh to check again, "
                        "or create a conversation explicitly from Web or CLI."
                    )
                    return
                created = await self.client.create_session(name="TUI")
                session_id = str(created.get("id") or "")
                name = str(created.get("name") or "")
        except SessionCreationUnconfirmed as exc:
            self._startup_creation_unconfirmed = True
            await self._notify(f"{exc} Press R to refresh the list.")
            return
        except MnerysCliError as exc:
            await self._notify(f"could not open a session: {exc}")
            return
        if not session_id:
            await self._notify("the Gateway returned no session id")
            return
        await self.push_screen(ChatScreen(self.client, session_id, session_name=name))

    async def _notify(self, text: str) -> None:
        from textual.widgets import Static
        from mnerys_cli.tui.widgets import safe_markup

        self.query_one("#dashboard-detail", Static).update(
            f"[b]Connection problem[/b] {safe_markup(text)}",
        )

    def _version(self) -> str:
        try:
            return distribution_version()
        except Exception:
            return "unavailable"

    def action_show_conversation_link(self) -> None:
        from mnerys_cli.tui.chat import ChatScreen

        screen = self.screen
        if isinstance(screen, ChatScreen):
            self.run_worker(
                self._show_conversation_link(screen, screen.session_id),
                exclusive=True, group="conversation-link",
            )

    async def _show_conversation_link(self, screen, session_id: str) -> None:
        from mnerys_cli.errors import MnerysCliError
        from mnerys_cli.tui.conversation_link import (
            confirmed_conversation_url, conversation_export_command,
        )

        try:
            url = await confirmed_conversation_url(screen.client, session_id)
        except MnerysCliError:
            # Gateway/network exceptions can carry private server details.
            if self.screen is screen and screen.session_id == session_id:
                self.notify("Could not confirm the conversation Web URL.", severity="error")
            return
        # A session switch replaces ChatScreen. Confirm both identity and
        # presence on top after the await, also excluding modal overlays.
        if self.screen is screen and screen.session_id == session_id:
            self.push_screen(ConversationLinkScreen(url, conversation_export_command(session_id, self.profile)))

    async def action_quit(self) -> None:
        """Quit after asking the Gateway to cancel any active turn."""
        from mnerys_cli.tui.chat import ChatScreen

        for screen in self.screen_stack:
            if isinstance(screen, ChatScreen):
                await screen.action_cancel_turn()
        self.exit()

    def action_help(self) -> None:
        self.push_screen(HelpScreen())
