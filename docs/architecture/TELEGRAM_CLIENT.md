# Private Telegram client

The connector is off by default. It supports one privately paired Telegram
chat per route and uses the same Mnerys conversation as Web and CLI. It
does not create a public webhook or open an inbound port. It is not a
general bot for groups or unauthenticated callers.

## Operator setup for dedicated staging

- Use a [dedicated test bot](https://core.telegram.org/bots/features#testing-your-bot),
  not a bot already used by another service. Supply
  `MNERYS_TELEGRAM_BOT_TOKEN` as a deployment secret, never in Git or an
  enrollment request.
- Enable `MNERYS_TELEGRAM_ENABLED=1` only in an authenticated Mnerys
  installation with a single Gateway process (`WEB_CONCURRENCY=1`).
  Multi-process orchestration is not supported. Use the application's
  normal database schema initialization. The connector checks its tables
  and then verifies the actual bot identity before enabling enrollment.
- The connector uses the [Telegram Bot API long polling](https://core.telegram.org/bots/api#getupdates).
  It refuses a bot configured for webhooks and does not modify or remove
  them. It stops receiving if Telegram reports a conflicting runner. Do
  not activate this connector against an operational bot to test it.

## Upgrading an existing database

Mnerys creates new reply-target tables with the exact-turn-status schema.
If a SQLite or PostgreSQL database already has the older reply-target
table, verify the target, test a backup restore, and stop the Gateway and
connector before applying the additive [turn-status migration](../../scripts/migrations/telegram_turn_status_v1.py).
Set `DATABASE_URL` explicitly in the operator environment, without exposing
it in logs. From the matching source checkout, check the schema before applying:

```sh
python scripts/migrations/telegram_turn_status_v1.py --check
```

If the check reports that the schema is missing, an authorized operator can
apply it against the verified database:

```sh
MNERYS_TELEGRAM_TURN_STATUS_MIGRATION_APPROVED=1 \
  python scripts/migrations/telegram_turn_status_v1.py --apply --verified-backup
```

Recheck before restarting. This adds one nullable Telegram message ID and
its lookup index. It does not backfill old IDs or change conversation
history. The connector stays off if the mapped column is missing. On
PostgreSQL, even a disabled connector needs the existing table updated:
the new Gateway validates mapped columns at startup.

## Pairing and revocation

In a saved Mnerys conversation, open **More tools → Link Telegram** and
choose **Create pairing link**. Open that private link, copy the separate
verification code sent by the bot, then confirm it in Mnerys within five
minutes. The owner can unlink a route from the same panel. Pairing codes
are not stored in the browser or sent to a model. A claimed but
unconfirmed code does not create a link.

The owner-only HTTP operations are under `/api/v1/telegram`:
`POST /pairing/start`, `POST /pairing/confirm`, `GET /links`, and
`POST /link/revoke`. They return no-store responses. A link includes a
generation identifier, and revocation must specify the reviewed
generation; it never takes over someone else's route.

Linked messages become turns in the selected conversation. The same
model allowlist and message limit as Web apply, and a retired Mnerys
account can no longer start a turn or receive a pending reply. Archiving the
conversation makes its existing Telegram link inactive without removing it.
While archived, new messages do not start turns, and pending delivery
observed in that state is set aside rather than sent. Restore makes the
same link active again for fresh inputs; ignored inputs and replies
already set aside are not replayed. This does not recall a response already
sent. Pairing cannot begin or finish while the conversation is archived.
The Web panel labels an exact archived link as paused, rather than
indistinguishable from a stale link. For an archived selection, it
disables creation of a pairing link but keeps owner unlinking available.
Restoring the conversation does not require pairing again.
Recognized Telegram bot-command messages stay out of model input. In a
paired, private Telegram chat, send `/status` to check whether the link is
active or paused by archiving. The response contains no conversation title,
model, or history. An unlinked or retired account receives no status reply.
It is an optional reply after the update is acknowledged locally: if delivery
cannot be confirmed, send a fresh `/status` rather than expecting a retry.
It does not start a turn. Send `/help` in the same verified private
chat for a short command guide, or restore instructions if archived.
If its delivery is uncertain, send a new `/help`; it is not automatically
retried. `/cancel` and `/resume` are not implemented in Telegram.

To check one turn, use Telegram's **Reply** action on your own original
message in the currently linked private chat and send `/turnstatus` within
24 hours of that message. A plain `/status` still checks the link, not the
turn. `/turnstatus` reports running, completed, failed, cancelled, or
interrupted. Completion alone does not confirm delivery. The command
reports a separate acknowledgement only if Telegram acknowledged every
part of the reply; this does not mean the recipient read it. If delivery
was unconfirmed or the full reply could not be sent, check the saved
answer in Mnerys. A definitive delivery failure can still leave a partial
reply in Telegram. An unsupported or missing record, including older
messages without a stored origin, is not matched
to another turn. Check the conversation in Mnerys for review states or
anything the command cannot confirm. No turn IDs, private links, text, or tool events are sent, and
checking does not run, approve, stop, or replay anything.

Normal turns send only final assistant text back to Telegram. An active turn can show Telegram's
ephemeral typing indicator without sending draft text. Private profile configuration,
automatic tool approval and intermediate tool/approval outputs are not
sent. A saved reply and certain historical context may be visible to any
client the owner has deliberately linked to the same conversation.
Revoking the route stops future acceptance; it does not erase messages
already sent or shared conversation records. A send with an ambiguous
acknowledgement is not repeated automatically. A native rejection with
a valid rate-limit delay is different: the unsent part waits for the
provider's deadline before it becomes eligible again.

The connector's private text round-trip, restart and shared Gateway
history were verified against disposable SQLite and PostgreSQL 17 with a
synthetic Bot API transport. A live bot remains a separate acceptance step.

## First live private-text pilot

**Not yet verified on a live bot.** This staging procedure covers the
private text and delivery slice of M5.7, not the full milestone. Run it
only with explicit authorization for the test bot, staging Gateway and
operator accounts, a bounded provider call, and one controlled Gateway
restart. Follow [dedicated staging setup](#operator-setup-for-dedicated-staging);
leave Notes approvals off. Use a fresh conversation, a private test chat,
an approved staging model, an installed CLI connected to the same owner,
and no personal data or attachments.

Before pairing, record the candidate commit or distribution version,
server installation profile, client versions, database family and the
maximum wait for a reply and status check. Verify the expected staging
Gateway is healthy, readiness is protected, the browser is signed in as
the owner, and the CLI profile uses that same server. Record the empty
conversation baseline; do not change production or use a production bot.

| Step | Action | Required observation |
| --- | --- | --- |
| 1. Establish the boundary | Send `/status` from the private test chat before pairing. Then create and confirm the link in signed-in Web and send a fresh `/status`. Wait for the polling cursor to pass each update when checking for silence. | No status response or conversation change before pairing. After confirmation, only the reviewed conversation is linked; the active status reply has no conversation details and creates no turn. |
| 2. Send exactly one message | Send one harmless prompt such as `Reply only with PILOT-<marker>`. Wait within the agreed deadline, then reply to that original message with `/turnstatus`. | One new saved turn and one short final reply. The Telegram status distinguishes the saved turn outcome from delivery; a completed turn alone cannot pass this delivery check. Record the Bot API acknowledgement state separately from seeing the reply in the test chat. No tool action or intermediate content. |
| 3. Compare exact receipts | Open the exact saved turn in signed-in Web and use the [installed CLI](../cli.md#reopen-a-turn) to list the conversation's turns and check that turn ID. Reopen it in TUI with **F6** if claiming TUI coverage. | Same conversation, turn, completed state and saved answer; read operations add no turn. A separate test account that does not own it cannot open the saved turn. Do not disclose the IDs or saved URL in Telegram. |
| 4. Restart and reread | With the turn settled, perform the authorized staging restart. Reopen the exact saved turn in Web and CLI, then send a new `/turnstatus` reply on the original Telegram message inside its 24-hour window. | Same saved turn and delivery receipt after restart. Only the requested status reply is new; neither a duplicate answer nor a new turn appears. |
| 5. Revoke and verify | Unlink the reviewed route in Web, verify it is absent, and send a fresh `/status` and one harmless probe from that formerly linked chat. Confirm the updates were processed before interpreting silence. | No status or model reply and no new turn. The previously saved conversation and answer remain intact. Confirm the test route is gone and stop the dedicated connector when done. |

On any timeout, unexpected recipient, duplicate, or ownership mismatch,
stop after recording the failing step; do not resend the original prompt,
reset the cursor, or re-pair to make the run pass. A bot receipt with
ambiguous delivery stays **unconfirmed**, not failed or successful.
Remove the test link or stop the isolated connector as authorized.
Record each step as pass, fail, or not run, with timestamps or bounded
elapsed times and sanitized state observations. Keep tokens, verification
codes, raw updates, private IDs, saved URLs and message contents out of
shared evidence. If cursor advancement cannot be verified, a silent
response check is inconclusive.

**What this does not close:** [native process tests](../../tests/test_telegram_cross_client.py)
exercise restart, archive, exact receipts, attachment handling and failed
or uncertain sends using loopback transports. The [native Notes test](../../tests/test_telegram_notes_native_process.py)
uses an inert operation and simulated Bot API; live Notes review needs a
separately authorized pilot. Neither those tests nor this text pilot prove
general approval parity, shared multi-worker ownership, scheduled
Telegram delivery, or provider/tool coverage across clients. M5.10 and
M6 still need their own cross-client acceptance; a staging restart does
not certify clean-machine installation, production rollback or the other
[M7 installation profiles](../deployment/INSTALLATION_PROFILES.md).

## Client parity and recovery

Parity means using the same persisted conversation and turn where the
operation is supported, not exposing every Web or CLI control in Telegram.

| Capability | Telegram | Web and CLI | Local evidence and limits |
| --- | --- | --- | --- |
| Select a conversation and continue it | The confirmed private link selects one saved conversation. Send a new message to continue it; there is no Telegram conversation picker. | Choose the same conversation in Web or use its exact session ID in the CLI. | `test_telegram_runtime_roundtrip.py` exercises the shared Gateway transcript and restart with a synthetic Bot API and model. It does not certify delivery by a live bot. |
| Reopen or watch a saved turn | Reply to your original private message with `/turnstatus` for a bounded saved status. `/status` still reports link state. No transcript, continuous polling, event replay, or `/resume`. | Reopen the exact saved turn in Web or use CLI `turns status`, `turns watch`, or `turns replay`. These read existing state without restarting inference. | The [CLI recovery guide](../cli.md#reopen-a-turn) describes the read-only controls. `test_telegram_turn_status.py` covers exact-status lookup with synthetic Telegram updates. `test_telegram_reply_delivery.py` checks committed delivery and restart without duplicate sends; delivery recovery is not a command to restart a turn. |
| Stop a running turn | `/cancel` is not implemented. Unlinking, archiving, or closing Telegram is not cancellation of an already-running turn. | Use the original active Web composer’s stop control if available, or CLI `turns cancel TURN_ID --session SESSION_ID` for the exact active Gateway turn. Stopping a saved-turn watch only stops watching. | `test_live_cancellation_requests_the_exact_turn` checks the CLI request against a local Gateway fixture, not cancellation across Telegram and a live worker. Cancellation does not undo earlier effects. |
| Archive or restore | Archive pauses the paired route; restoring it allows fresh input, not replay of inputs or pending replies already set aside. | Archive or restore the same saved conversation in Web or CLI. | `test_telegram_archived_session.py` covers the link and delivery boundary with disposable storage and a synthetic transport. |
| Review a pending action | Only an explicitly transferred, opted-in native Notes review can be decided. The resulting action output is not sent back to Telegram. | Start the transfer in signed-in Web. Use the original saved turn to inspect its record; a CLI chat credential does not grant decision authority. | `test_telegram_notes_continuation.py` exercises the original durable decision path with a synthetic Bot API. It does not establish parity for other approval types or live Telegram. |

If a Telegram reply is missing, open the exact conversation in Web or CLI
and check the saved turn before sending another prompt. A committed reply
may already exist even when Telegram delivery is unconfirmed. A new Telegram
message is new input; it does not resume or replay the earlier turn. A saved
turn link identifies one record; it is not a sign-in credential or approval.
The Web view requires the owner's signed-in browser session. A Telegram
pairing does not authorize forwarding that URL or the underlying turn and
session identifiers into the chat.

## Scheduled notifications

Scheduled reminders and workflow results are separate from replies to Telegram
messages. In signed-in Web, see **Settings → System → Notification logs** for saved
entries, including the body when one was recorded. For the same owner's
saved history in the terminal, use `mnerys workflows notifications` or press
**F7** in the TUI. The terminal surfaces show receipt metadata, not body
text, and reading history does not consume the live browser queue. A stored
result records what happened in Mnerys; it does not prove delivery to any
external channel.

The Telegram connector does not deliver scheduled notifications. Pairing
authorizes replies for one conversation, not account-wide pushes or export
of reminder text, task names, or links. Scheduled delivery would need
separate owner opt-in for the exact destination and tests for revocation,
restart, and unconfirmed sends before being considered supported.

## Text and image attachments

A linked private chat can send a UTF-8 `.txt` or `.md` document of up to
32 KiB with its prompt in the caption. If there is no caption, Mnerys
uses a generic request to refer to the attached text. The connector downloads bytes
through the native [getFile](https://core.telegram.org/bots/api#getfile)
API after checking the live link, owner, model limits and update record.
The same owner-scoped upload mechanism as Web stores the file. The model
receives the document as untrusted context with tools disabled; history
keeps the caption and attachment reference, not a copy of its raw bytes.
If a recognized text document is definitively rejected, such as for
invalid UTF-8, the still-linked private chat gets a short format hint
instead of a model reply. A temporary download failure leaves the update
pending. Mnerys attempts the hint at most once per update. If you receive
it, correct the file before sending it again.

During long polling, an unsupported or oversized document with valid file
references also gets a short format hint in an active, linked private chat.
The connector does not download the file, forward its caption, or start
a turn. It records the update before attempting the hint and does not
retry an uncertain send. Albums, groups, topics, and documents with
malformed file references do not get this hint. Archived, stale, and
unlinked routes are excluded. This does not add any supported formats
or change webhook behavior.

Send one PNG or JPEG **as a file** using Telegram's
[Document](https://core.telegram.org/bots/api#document) update, or send
one ordinary photo. The connector picks one supported
[PhotoSize](https://core.telegram.org/bots/api#photosize) variant, preferring
the greatest pixel area within its limits. It does not rely on an extension
in the download path. If Telegram omits the size, the download still has
a hard 2 MiB limit. Images must normalize to one PNG or JPEG frame
up to 2048 × 2048; embedded image metadata is discarded.

The current private link and exact, catalog-confirmed image-capable
route are checked before downloading and again before starting the
turn. If the saved route does not support image input at the first check,
the active private chat receives a short hint to select an image-capable
model in Mnerys and send the image again. No file is downloaded and no
turn is started. The connector records the update before attempting the
hint and does not repeat an uncertain send. The image follows the same
read-only Gateway path as CLI, without
tools or model fallback. The selected route receives normalized pixels;
Web history keeps the caption and private reference. The Bot API
transport and model were simulated; no live bot or provider was used.
Albums, videos, stickers, voice, PDFs and mixed media remain unsupported.

## Optional exact Notes review controls

The isolated card store accepts only a browser owner's explicit
selection of a pending native Notes review for a current private link.
Telegram would receive a generic card label and opaque controls, never
the note contents, model text, approval digest or tool input. A confirmed
Bot API card supplies the exact message identity. Only that private chat's
authorized sender can resolve the matching control once before expiry.
The resolved proof permits only one specific action or denial; it is not
a browser credential. Local fixtures verify the same fenced Notes
Gateway continuation for an exact allow-once or denial.

This stays off unless both `MNERYS_TELEGRAM_NOTE_APPROVALS_ENABLED=1` and
`MNERYS_M21_WEB_NATIVE_NOTES_ROUTING=1` are supplied. The existing native
Notes decision fence and journal must already be installed. An
authenticated owner expands **Review on Telegram** below the exact
Notes action, selects one current link for that conversation, and sends
the sealed review. The same-origin `POST /api/v1/telegram/notes-review`
endpoint requires the original browser owner and pending approval.
`Decision received` is only an acknowledgement of the click. The
result stays in Mnerys; no Notes result or execution trace is sent back
through Telegram. Connecting Telegram text does not enable approvals.
