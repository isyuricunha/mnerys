# mnerys CLI

The global `mnerys` command is a lightweight adapter of the shared
authenticated [Gateway API v1](architecture/GATEWAY_AGENT_CONTRACT.md). It
never imports the web server, the database or the agent loop, and it never
decides approvals or session ownership: those remain server-side Gateway
authority.

## Installation

The CLI requires Python 3.11 or later. It lives in `packages/mnerys-cli`
and installs per user:

```bash
uv tool install /path/to/mnerys/packages/mnerys-cli
mnerys --version
```

A regular `pip install .` inside the package directory works as well. The
only runtime dependency is `httpx`; a remote-only install does not install
the server, the database stack or the agent runtime.

When the desired GitHub Release includes a version-matched wheel, the
CLI can install without Git or a repository checkout. It is not published
on PyPI:

```bash
uv tool install https://github.com/isyuricunha/mnerys/releases/download/vX.Y.Z/mnerys_cli-X.Y.Z-py3-none-any.whl
```

Upgrade by installing the newer wheel. For a client-only rollback, reinstall
the previous trusted wheel and keep the local configuration directory. The CLI
installer does not migrate server data. Do not assume an older CLI can read
credentials for profiles created or updated by a newer version.

A local Linux/Python 3.11 drill built the v0.19.0 tag and a development wheel
from source, then upgraded and rolled back one installation. The unchanged
pre-upgrade profile remained authenticated, and the old client continued the
same saved conversation. A separate profile first saved by the newer client
could not authenticate after rollback to v0.19.0. Reconnecting that profile
through the old client's normal `mnerys connect` flow with a valid token from
the trusted Gateway restored access. This does not migrate credentials between
formats. The drill used a loopback Gateway fixture, not published binaries, a
production server, or a real model.

Uninstall:

```bash
uv tool uninstall mnerys-cli
```

Uninstalling the CLI never touches server data or the configuration of an
installed Mnerys server.

For the native server or Docker Compose, see the [installation profiles](deployment/INSTALLATION_PROFILES.md).

## Commands

```text
mnerys --version
mnerys --help
mnerys connect --endpoint https://gateway.example.com
mnerys chat "message" [--session ID] [--mode chat|agent] [--json]
mnerys sessions search "search phrase" [--limit 1–50] [--json]
mnerys sessions archived [--json]
mnerys sessions archive SESSION_ID [--expected-revision REV] [--json]
mnerys sessions restore SESSION_ID [--expected-revision REV] [--json]
mnerys agents list
mnerys models list
mnerys reasoning [auto|off|low|medium|high|max] [--json]
mnerys limits --session ID [--json]
mnerys tools list
mnerys doctor
mnerys serve [--host 127.0.0.1] [--port 7021]
mnerys tui [--profile NAME]
```

`agents list` shows advertised Gateway agent IDs and modes; it does not
list the signed-in Web composer's private profiles. `tools list` shows
advertised tool names, not a grant to execute them. A missing or malformed
catalog is an error, distinct from the Gateway explicitly reporting an
empty inventory. In particular, `manage_skills` in that inventory does
not list your skills, expose private revision contents, or authorize
a skill action. Use **Web Skills** while signed in as the owner to review
or restore a private revision; the same installed chat client can still
read its authorized saved conversation after a Web restore.

## Search saved messages

`mnerys sessions search "search phrase"` and the Web search palette use the
same read-only search of visible text in your active saved conversations.
Search returns a short snippet and its exact conversation ID, not neighboring
messages, hidden context, or media bytes. To search archived conversations
only, add `--archived` in the CLI or select **Archived conversations only**
in the Web palette. Web opens those results as a read-only preview without
restoring the conversation. A Gateway that cannot confirm the archive
scope is refused, rather than silently searching active conversations.
Use `mnerys sessions show ID` to read the selected conversation. No model
call or new turn is created.

Phrase length is limited to 160 printable characters and the result limit is
50 (20 by default). Search matches literal text and uses a bounded candidate
scan; `partial` in JSON means more matches may exist. Refine the phrase if
needed. New clients put the phrase in the request body, not the request URL.
A phrase typed as a CLI argument can still appear in local shell history.

## Shared reasoning preference

The account-global reasoning selection is controlled by the authenticated
Gateway, not a CLI-local configuration file. Run `mnerys reasoning` to show
the current account choice, or `mnerys reasoning max` (likewise auto/off/
low/medium/high) to change it. The choice immediately applies to subsequent
Chat, Utility and Research calls from Web, CLI and TUI; only model-supported
provider values are sent. `--json` prints the structured Gateway response.

`mnerys limits --session ID` reads the SAME authenticated, session/model
limit projection as Web Chat Context and TUI. Context and maximum output are
labelled by source (provider, models.dev, built-in estimate, override or
unknown); omitted provider metadata is never shown as unlimited. Model
switches take effect at the Gateway rather than in the CLI's local files.
The result identifies the saved model route and revision used for the
lookup. CLI and TUI reject results for a different conversation. The TUI
omits a result if it does not match the route and revision currently shown,
even when the model name is identical. Web does not display a context
calculation if another client changed the saved route during the probe.

## Interactive TUI

`mnerys tui` launches the first-party terminal interface (Textual), and
bare `mnerys` in an interactive terminal launches the same interface; in a
pipe or script, bare `mnerys` keeps printing the command help instead of a
full-screen application. The TUI reuses the named profiles and stored
tokens exactly like every other command (`--profile NAME` selects one) and
reports the unified release version.

The TUI extra is optional and keeps remote-only installs light:

```bash
uv tool install './packages/mnerys-cli[tui]'
# From a locally downloaded matching wheel, using the same Textual requirement:
uv tool install './mnerys_cli-X.Y.Z-py3-none-any.whl[tui]'
```

A base installation without the extra answers `mnerys tui` with the
installation hint above and exit code 3. The shell shows the real Gateway
connection state (endpoint, version, discovery counts); the conversation
screen loads the session's persisted history and streams turns, with `q`
quit, `ctrl+q` quit anywhere, `?` help, `r` refresh, `ctrl+s` sessions,
`ctrl+f` search saved messages, `enter` send,
`alt+enter` newline and `escape` cancelling the active turn. Tool activity
renders as human-readable status lines. Pending reviews are read-only on
a regular CLI token. Review and decide from the signed-in Web interface.
The TUI activates decision keys only if the Gateway confirms that the
current request is interactive and eligible. Only the exact confirmed
receipt is shown as successful; uncertain decisions are not retried.

Under `ctrl+s`, press `c` to choose the current conversation's registered
model and endpoint. Routes with the same model name remain distinct.
A change is reflected in the header only after the server confirms the
exact route. If another client changes the conversation while the picker
is open, close and reopen the picker to review the current settings.

In the TUI, **Ctrl+R** reads the current account-wide reasoning setting used
by Web and the noninteractive CLI. Refreshing does not save a preference.
If the setting cannot be read or the Gateway does not confirm your change,
the picker stays unavailable until a fresh read succeeds.

## Profiles and credentials

`mnerys connect --profile work --endpoint ...` stores a named profile in
the platform user configuration directory:

- Linux: `$XDG_CONFIG_HOME/mnerys` (default `~/.config/mnerys`)
- macOS: `~/Library/Application Support/mnerys`
- Windows: `%APPDATA%\mnerys`

The connector prompts for the API token (or reads it with
`--token-stdin`); the token is stored in an owner-only file under `credentials/`
with restrictive permissions and never appears in profiles JSON, command
history, logs or output. When using a saved profile, `--profile` wins over
`MNERYS_PROFILE`, then the last profile set with `connect` is used. An
unknown selected profile fails without falling back. `MNERYS_ENDPOINT` and
`MNERYS_TOKEN` are direct endpoint and credential overrides. Tokens are
never transmitted on the command line when the interactive prompt or
stdin path is used.

Running `connect` again replaces the profile named by its `--profile`
option (by default, `default`; it does not use `MNERYS_PROFILE` to pick the
write target). It does not affect server conversations, models or
preferences. An empty token replaces the
saved credential rather than sending a previous token to the new endpoint.
A profile saved with a token stops locally if that credential is missing,
empty, or has an invalid saved reference. It does not connect anonymously.
Reconnect that profile to restore its credential. Existing unambiguous
legacy profiles keep working until reconfigured.

Add `--verify` to check the endpoint and supplied credential against
the authenticated Gateway v1 model catalog before saving. A failed
check leaves the old profile unchanged. The check does not send a
prompt or run inference; zero visible models is a valid connection
that still needs a model configured. Omit the flag to configure a
profile offline and test it later with `mnerys doctor`.

## Setup checklist

```bash
mnerys onboarding status
mnerys onboarding resume
mnerys onboarding review identity
mnerys onboarding skip
```

The authenticated account keeps its progress on the Gateway, so another
client using the same owner can resume it. In Web, open **Setup
checklist** from the welcome screen or **More tools**. `status` lists the step names;
choose any remaining step in Web or by name in the CLI. Use `finish`
after reviewing them all. Web asks before clearing the reviewed marks;
`mnerys onboarding restart` is the explicit CLI equivalent. If another
client changes the checklist before confirmation, Web reloads instead
of clearing the new progress. In CLI, pass `--expected-revision REVISION`
to apply a change only to the revision shown by `onboarding status`.
A stale revision is refused without changing the newer progress.
`--json` prints the server's saved state. Reviewing or skipping a step
does not edit your models, memory settings, permissions or Telegram
links and does not run inference.

In a TUI conversation, **F2** opens the same account's read-only
checklist. **R** fetches the current progress from the Gateway and
**Esc** returns to the conversation without changing the draft.
Use the Web or the CLI commands above to change the checklist.

In a TUI conversation, **F3** reads the saved working directory for
that conversation. **R** refreshes it; **Esc** returns to the draft.
It does not probe the terminal machine or change directory access.

## Saved conversations

```bash
mnerys sessions list
mnerys sessions new --name "Release planning" --model MODEL_ID --endpoint-id ENDPOINT_ID
mnerys sessions show SESSION_ID --limit 50 --offset 0
mnerys sessions link SESSION_ID
mnerys chat --session SESSION_ID 'Continue this conversation.'
```

In a saved Web conversation, open **More tools → Continue in CLI**.
The panel verifies the visible conversation and shows the exact history
and continuation commands without embedding a Gateway URL or credentials.
Use a CLI profile signed in to the same server and account. Copying the
history command is read-only; add your own quoted message to send a turn.
If a saved history offset is now at or beyond the end, the human-readable
output suggests the latest available offset for the current page size.
The CLI refuses inconsistent page bounds or malformed messages instead
of printing a partial transcript.
A valid page can still have fewer visible messages than its limit because
the Gateway omits hidden history while preserving saved-row offsets.
It does not fetch a different page automatically. JSON still reports the
confirmed page and pagination fields even when the page is empty.

The list and history use the same account's persisted conversations.
The list excludes archived, internal, and unclaimed legacy conversations.
Use `sessions archived` to find the archived conversations available to
your account. `sessions archive ID` and `sessions restore ID` change the
same saved state as the Web Archive, without deleting the transcript or
calling a model. Archiving removes the conversation from the active list and
blocks new chat input until restoration. Repeating the same action without
an intervening edit does not increment the revision. Use
`--expected-revision REV` to require an exact reviewed version; a conflict
does not overwrite the other client's change.

In `mnerys tui`, open **Sessions** with **Ctrl+S**. Press **V** to switch
between active and archived conversations. Highlight a conversation and
press **X** to archive or restore it. **Enter** opens its history; archived
conversations are read-only until restored. When titles repeat, the
picker shows their exact IDs so you can distinguish them. Archiving does
not cancel an already-running turn.

Use **Ctrl+F** to search saved messages over the same Gateway as Web and
CLI. Type a query and press **Enter**, then use **Down** and **Enter** to
open a match. The default scope is active conversations. To search
archived conversations instead, toggle **Archived conversations only**
with **Tab** and **Space**, return to the search field, and press **Enter**
again. Archived matches open as read-only previews; **Esc** returns to the
previous conversation. A partial result does not cover the entire archive.

If saved storage is temporarily unavailable, the Gateway reports an
error rather than falling back to an incomplete list.
`new` starts an empty conversation without generating a reply or reusing
another chat. It prints the exact conversation ID (also available with
`--json`); use that ID to continue in the CLI, or open the new conversation
in Web. The Gateway chooses a registered endpoint/model when you omit
them, and may check model availability if the endpoint has no saved
inventory. Pass `--cwd` only for a directory on the Gateway host.
If creation times out or the reply cannot be confirmed, list conversations
before retrying. Repeating `new` can create another conversation.
When more than one saved conversation is listed, `chat` requires
`--session ID` (or an explicit `MNERYS_SESSION_ID`) before sending a
message or uploading an attachment. Existing single-conversation and
empty-account shortcuts still work.
`link` prints a URL for the same active conversation in the signed-in Web app.
It doesn't include the CLI credential or send a message. If the linked
conversation isn't available, Web stops instead of opening another chat.
A link to an eligible archived conversation opens its saved history read-only
without restoring it or selecting a different conversation.
`show` reads a page of message text without calling a model or
changing the conversation. It labels a confirmed archived conversation
read-only. With `--json`, read the status in `session.archived`; an older
Gateway can omit it, which means the status is unknown. Avoid forwarding
output that contains private conversation text.

Inspect or edit session metadata without fetching any conversation text:

```bash
mnerys sessions settings SESSION_ID
mnerys sessions edit SESSION_ID --name 'New title' --reasoning high
```

Use `sessions settings SESSION_ID --json` to check the exact conversation's
`archived` flag without reading its transcript or changing its state. An
older Gateway may omit the flag; an omitted flag does not mean the
conversation is active.

`mnerys models list` shows each model's registered endpoint ID when the
Gateway reports one. The same model on separate endpoints remains separate;
use `--endpoint-id` to select a route in the inventory. An ambiguous or
invalid catalog is reported as a failure, not as an empty inventory.
JSON output contains only model IDs, registered endpoint IDs, hosts and
the cached image capability flag when supplied. Listing does not run
provider inference or verify credentials.
Use `mnerys models health --json` to inspect recent provider observations
from your account's admitted Gateway turns. This is the same private
observation source shown in **Settings → AI Defaults → Provider activity**
for a signed-in Web account. It does not send
a model request, check quota or report global provider health. An empty
list means there are no recent observations for this account.
The opaque account labels are local to that account and Gateway process.
When switching models, use the full model ID shown there; an ambiguous
short name is rejected. A model-only edit keeps the current registered
endpoint. To also change the endpoint, pass `--endpoint-id` explicitly.
`--cwd` refers to a directory on the Gateway host, not the terminal's
computer. Use `--clear-cwd`, not an empty path, to remove the saved
directory. `settings` distinguishes a saved Gateway directory from no
saved selection and from a Gateway that does not report it. In JSON,
these are a path string, `null`, and an omitted `cwd` field respectively.
This shows saved metadata, not access to the directory or confirmation
of where a particular turn will run. On a revisioned session, `edit`
checks the revision before saving; use
`--expected-revision` to apply an edit to the exact state you previously
reviewed. A conflict leaves the session unchanged.

```bash
mnerys approvals list --session SESSION_ID
mnerys approvals show APPROVAL_ID --session SESSION_ID
```

The noninteractive CLI shows approval status and effects only. It does
not print the raw action or allow a delegated token to approve it.
Open **Approval history** from a saved turn in Web to see the same
read-only history for the current conversation. Review the full action
and decide only in the signed-in Web conversation, if it is still offered
there. A history entry is not execution authority.

## Text and image attachments

```bash
mnerys chat --session SESSION_ID --attach notes.md 'Summarize the attachment.'
```

Use up to four distinct, regular UTF-8 `.txt` or `.md` files, at most
32 KiB each. This is a read-only chat turn, not an agent tool or a
filesystem grant. The selected file bytes go to your Gateway for the
reply; local filenames are not sent. Web sees the saved message and
an owner-scoped attachment reference.

Use `mnerys models list --image-capable` to find the same cached
image-to-text signal displayed in the Web model picker. An omitted
signal means the configured route is not confirmed by this catalog
check; it is not a live provider test or an account-access check.

For one image in a saved chat, use:

```bash
mnerys chat --session CONVERSATION_ID --image photo.jpg 'Describe this image'
```

PNG and JPEG are accepted (2 MiB input, one frame, up to 2048 × 2048).
The Gateway checks the saved route before upload and requires cached
metadata confirming image input and text output for the exact model on a
recognized HTTPS provider. A compatible proxy does not inherit the
upstream provider’s catalog entry merely by using the same model ID or
wire format. This path supports the Chat Completions and Messages adapters.
It does not guess capability from a model name or send the image to a
fallback model. Caption and image reference are saved in Web history, not the
model-facing bytes. EXIF and similar metadata are removed. Images cannot
be combined with text attachments, agent mode or private profile context.
Other media formats and real provider validation remain outside this slice.

## Export a conversation

`mnerys sessions export CONVERSATION_ID > transcript.json` writes a saved
JSON transcript to standard output. The Web JSON download uses the same
saved messages, with its own export timestamp. Both exclude hidden
messages, tool traces, raw attachments and internal context. It is a
text transcript, not a complete account backup. A conversation above the
export limit is refused rather than silently truncated.

## Structured chat output

`mnerys chat "message" --session CONVERSATION_ID --json` writes one JSON
object after receiving the final reply and completion event:

```json
{"turn_id": "TURN_ID", "status": "completed", "text": "Final reply"}
```

Progress and the turn ID go to standard error, not into the JSON.
An unconfirmed, failed, or cancelled turn exits unsuccessfully without
a partial JSON result. To inspect the saved state separately, use
`turns status TURN_ID`. Without `--json`, chat still streams text.

## Reopen a turn

The chat command prints its turn ID to stderr. After a disconnect, use
that ID to check state or replay events without starting new inference:

```bash
mnerys turns list --session CONVERSATION_ID --limit 20
mnerys turns status TURN_ID
mnerys turns watch TURN_ID --wait 120
mnerys turns watch TURN_ID --live
mnerys turns replay TURN_ID --after 0 --limit 100 --json
mnerys turns link TURN_ID
mnerys turns cancel TURN_ID --session SESSION_ID
```

Use the returned `last_sequence` to read the next page. An empty or
finished replay page says nothing about whether the turn itself is
finished; check `status`. Cancellation applies to the exact active
turn and does not undo effects that might already have happened.

`turns link` prints a Web URL locally without reading the saved token or
contacting the server. For a turn with a saved view, the Web composer
offers **Open saved turn** on the streamed reply. The page also gives
you the exact CLI watch command. Sign in to the same Mnerys account in a
browser before following that URL. The page shows committed status and, when
available, the saved completed reply as plain text. The URL does not grant
access. **Recent turns in this conversation** opens the same read-only
index in the browser. If you no longer have the link, `turns list --session ID` lists
recent IDs and status for that exact current conversation, without model
calls or message text. In the interactive TUI, press **F6** in the
conversation to list its latest 20 saved turns. Use the arrow keys and
Enter to read the exact saved status and completed reply, Tab to scroll,
and Escape to return. Press **R** to recheck the turn shown in the detail
pane, even if another row is highlighted. This reads once and updates only
that row's confirmed status. Press **W** to watch the selected turn's saved
status for up to two minutes. Press W again or close the panel to stop
watching without cancelling the turn. Enter on another row stops the
previous watch and reads that row once. **P** starts or switches the
selected turn to a bounded watch with a separate live preview of text
already released by the Gateway. Press **W** to stop it. It stops
collecting preview text at 32,768 characters, keeps
watching for the saved status, and clears the preview on completion or
stop. Neither mode promotes partial output into the saved reply.

**F8** asks the Gateway to confirm the active conversation and shows its
Web URL and a manual CLI command to export that conversation as JSON.
The TUI does not open a browser, copy the link, or run the command.
Sign in as the same owner to follow the link. Run the export using
the same Gateway configuration; the command includes the active named
profile when one is in use and never includes the credential.

**F9** opens the saved conversation history without touching the current
transcript or draft. Use Left or Right to read an older or newer page,
**F5** to refresh the page, and Escape to return. If messages were removed,
the history panel can return to the last available page. Long conversations
open on the latest confirmed saved messages rather than the first page.

Opening or reloading a saved view does not start
inference or accept a tool approval. Choose **Watch status** on the active Web page, or use
`turns watch`, to check the same saved turn until it settles. Web also
shows a bounded live preview of already-recorded assistant text from
Gateway turns, and `--live` opts the CLI into the same preview on standard
error. It shows only text the Gateway has released. When the completion
gate holds provider text until validation finishes, the clients show
running status rather than bypassing that gate. The committed answer
remains separate. The signed-in Web HTTP strict text profile also shares this
view when the server enables that profile and durable records are
available. With the Web Core recovery switch enabled, the ordinary
signed-in Web composer can also share a completed reply. It reads the
same saved conversation message rather than keeping a copy: edits show
up on a later read, and hidden or removed replies no longer appear.
Legacy runs without a confirmed saved reply still show status only. Stopping or timing out in either
client does not cancel the turn. Web waits up to two minutes;
CLI accepts 1–300 seconds and reports a timeout separately from a saved
terminal state. Removed sessions cannot be opened through it.

## Workflow history

```bash
mnerys workflows list
mnerys workflows list --status paused
mnerys workflows runs WORKFLOW_ID --limit 20
mnerys workflows link WORKFLOW_ID --limit 20
mnerys workflows notifications --json
```

Filter the workflow list by `active` or `paused`, like the Web Tasks status
chips. The Gateway applies the filter before taking the page, so the CLI
does not overlook a match that falls outside the unfiltered result or
assume an older server honored the filter. Passive workflow lists, run
history and notification receipts refuse pages larger than the requested
limit or rows without distinct, printable IDs. An invalid page produces
an error rather than partial terminal or JSON output.

The normal run output labels both start and finish times, matching the saved
Web history. A currently queued run shows when it entered the queue, not
when it began execution. In JSON, a current Gateway reports `queued_at`
and leaves `started_at` null for a queued run. A pending stop is shown
while the worker still owns the run. When the Gateway confirms an expired
worker lease on a queued or running receipt, Web and CLI show that the
final outcome is not confirmed. This does not mark the run as stopped.
If recovery later aborts the run without confirming whether it had
effects, Web, CLI and TUI keep that warning and advise checking before
rerunning. The current Gateway reports `worker_outcome_unconfirmed: true`
in the JSON receipt only in that case. Older records without a recovery
marker and confirmed stops do not include the field.
A pending request is not confirmation that the run stopped. A stop targets
one run, not the overall schedule. General workflow
stop is available to a signed-in Web owner only; the paired CLI's workflow
history grant does not authorize cancellation. The notification command
returns the same ordered receipt
summaries as the authorized Web log, but omits notification bodies. These
reads do not consume pending Web notices or retry an action. In the TUI,
press **F4** to see up to 20 workflow summaries. **A** lists active
workflows, **P** lists paused workflows, and **R** refreshes the selected
list. Use the arrow keys to select a workflow and **Enter** to read up
to 20 saved runs for that exact workflow. The history separates queue
time from start and finish and does not treat a stop request as a stopped
run. **R** refreshes the history, and **Esc** returns to the workflow
list and then to your draft. These views do not change or run workflows.

For notification history in the TUI, press **F7** from a conversation to see the latest 20 workflow notification
receipts (workflow, status, and saved timestamp). Press **M** to load 20 more
at a time, up to 100. Press **R** to refresh the current list or retry a
failed read without leaving the panel. Use the arrow keys to scroll and
Escape to return.
The panel is account-wide and read-only; it
does not show notification bodies or mark Web notices as read.

These commands show recent status and receipt metadata from the same
scheduler used by Web. They do not execute a workflow, consume
notifications, or expose prompts, output bodies or provider credentials.
Open the link in a browser signed in to the same account to read the exact
workflow's saved runs. Pass the same `--limit` to `runs` and `link` to
apply the same recent-run limit in both views. A missing or unconfirmed
workflow does not open a different one. The URL does not contain a token.
The link requires a Gateway that confirms the workflow ID; older Gateways
may still support `runs`.
In Web Tasks, open the exact task's **History** and choose **Read-only
history and CLI command** to reach the same view. Both surfaces show the
current schedule status separately from past runs. The next UTC instant is
shown only for an active schedule with a recorded time. This does not
infer a pause reason or change the schedule. The legacy task's full result
is not included in that shared view.

## Private Web reminders

List output and the Web reminder panel show a receipt time only when an
in-app receipt was actually recorded. In JSON it is `receipt_recorded_at`,
separate from `scheduled_at`. A saved receipt is not a read confirmation.

```bash
printf '%s\n' 'Water the plants.' | mnerys reminders add \
  --name 'Plants' --at 'YYYY-MM-DDT18:00:00-03:00' \
  --key plants-example-01 --message-stdin
mnerys reminders list
mnerys reminders reschedule REMINDER_ID --expected-revision REVISION \
  --at 'YYYY-MM-DDT20:00:00-03:00'
mnerys reminders pause REMINDER_ID --expected-revision REVISION
mnerys reminders resume REMINDER_ID --expected-revision PAUSED_REVISION \
  --at 'YYYY-MM-DDT21:00:00-03:00'
mnerys reminders cancel REMINDER_ID --expected-revision REVISION
```

Replace the example date with a future instant within 366 days. Reuse
the same key and request after a lost response; it will not schedule a
second reminder. A different reminder needs a new key. To change the
time, use the revision shown in the list. A stale edit is refused; reload
rather than overwriting a newer change. After an unconfirmed reply,
repeat the exact ID, time and revision to retry the same edit. Rescheduling
does not create a second reminder and cannot reopen a delivered reminder.
A paused reminder never delivers at its previous time. Resume it with a
reviewed revision and an explicit new future time, or cancel it without
rearming. The list includes paused reminders on a capable Gateway. Reuse
the exact operation, revision and time after an unconfirmed response.
For cancellation, use the reviewed revision to refuse a stale request,
for example if another client moved the reminder first. The same ID and
revision can be retried if confirmation was lost. The old CLI syntax
without a revision remains supported but does not protect a prior view.
Reminders missed by more than 24 hours expire.

Use **More tools → Private reminders** in Web to schedule, change the
time, pause, resume, or cancel. Web shows the device time and the exact
UTC instant before you submit. After downgrading to a release without
pause/resume support, paused reminders remain inert; a supporting
release is needed to manage them. Older browser clients talking to a
capable Gateway continue to receive the legacy unpaused list.

The existing scheduler produces one local receipt. It can show a toast
inside a signed-in browser and is retained in Web notification history;
it does not call a provider, create a desktop notification, or send
anything to Telegram, email or another service. The app's scheduler must
be running. Its poll interval can delay the visible toast. When the
in-process scheduler is disabled, the Gateway refuses new reminder
requests while keeping existing reminders available to view or cancel.

## Remote mode

Remote mode points `chat`, `agents`, `models`, `tools` and `doctor` at an
existing Mnerys Gateway. `chat` streams sanitized `message.delta` frames
until the deterministic terminal event, prints approval-required and
failure states without leaking tool payloads, and supports `Ctrl+C`
cancellation through the exact-turn cancel contract (exit code 5). JSON
output is available with `--json`.

## Local mode

When a local Mnerys runtime is installed, `mnerys serve` starts the same
application the preview uses (uvicorn `app:app`) under the directories
declared by the operator:

```bash
export MNERYS_APP_DIR=/path/to/mnerys-source-or-release
export MNERYS_APP_PYTHON=/path/to/runtime/venv/bin/python   # optional
mnerys serve --port 7021
```

`mnerys chat` then talks to that local server through the identical
Gateway contract; no separate agent engine exists in the CLI. Remote-only
installations get an explicit error from `serve` instead of a partial
runtime.

## Version policy

Mnerys uses one unified release version. The Git tags that semantic-release
creates (`vX.Y.Z`) are the only authority for released versions; the
`mnerys-cli` distribution derives its version from the corresponding tag at
build time and keeps no independent version sequence of its own.

- `mnerys --version` reports the version of the installed distribution
  metadata and never reads Git at runtime.
- `mnerys doctor --server-build` also shows the connected Gateway's reported
  version, distinct build, and source commit when available. These fields
  match the Web settings' build source, not the installed client. Missing
  build metadata does not fail connectivity; a reported value does not prove
  a published artifact or that inference works.
- A release tag build is exact: tag `vX.Y.Z` produces package version
  `X.Y.Z`, and the wheel metadata, sdist metadata and installed CLI all
  agree, verified by `scripts/verify_cli_release.py` in the release
  workflow.
- Builds from a development tree are identifiable development builds
  (`X.Y.Z.devN+g<hash>`), never a released version number.
- A missing or invalid installation fails with exit code 6 instead of
  reporting a wrong version.
- The wheel and sdist are attached to the corresponding GitHub Release;
  there is no PyPI package for the CLI.

For development, the [local rollback test](../tests/test_mnerys_cli_local_rollback.py)
installs a wheel built from the local `v0.19.0` tag, upgrades to the current
source wheel, then reinstalls the earlier one. The same saved profile and
conversation work against an isolated loopback Gateway. This does not verify
the published binary or roll back the server or its database.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | success |
| 1 | runtime/network/server error |
| 2 | usage error |
| 3 | configuration error (no profile, no local runtime) |
| 4 | authentication/authorization failure (401/403) |
| 5 | cancelled by the user |
| 6 | version metadata unavailable (broken installation) |

## Security notes

- Delegated credentials never decide approvals: an approval-required turn
  prints the pending state and the authorized approval path (for example
  the Web UI); the CLI does not simulate a browser approval.
- The CLI validates the endpoint scheme (`http://` or `https://`) and
  never disables TLS certificate verification.
- Server responses are data: tool output is rendered as text, never
  executed or interpreted as instructions.
- Private deployment details (Tailscale addresses, ports, tokens) are
  never part of CLI examples or fixtures.

## Cross-platform status

Linux is covered by the packaging, command and live acceptance tests on
the CI runners, including UTF-8 output and signal handling. The
configuration directory, executable naming and signal paths have
explicit Windows and macOS branches, but those platforms are not yet
verified on dedicated runners; treat them as implemented-but-unverified
until acceptance evidence exists.