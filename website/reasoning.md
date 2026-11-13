---
layout: default
---

# One reasoning preference across Mnerys

Mnerys shares **one account-scoped reasoning selection** between its Web,
CLI and TUI clients. The same authenticated Gateway setting is used for
ordinary chat, tool-using agents, Utility Model tasks and Deep Research.

## Choose a level

- **Web:** use the **Reasoning** dropdown beside the chat composer, or the
  global reasoning field in Settings → AI Defaults.
- **CLI:** run `mnerys reasoning` to inspect or
  `mnerys reasoning max` to change the preference.
- **TUI:** use the **Reasoning** selector beside the message input.

Choices: Auto, Off, Low, Medium, High and Max. The selection is stored for
your account by `GET/PUT /api/v1/reasoning`; it is not duplicated per client
or per chat. Changing it applies to subsequent calls, including existing
sessions. In Auto, the provider's default and any legacy session-specific
choice can continue to apply.

## Provider compatibility

The Gateway translates the preference only to fields and levels verified
for the selected provider/model. For example, a request for Max may become
an explicitly supported high or xhigh mode on models without literal max.
An unknown or unsupported model receives no invented reasoning parameter.
The visible account preference therefore reflects your requested policy,
not proof that every provider performed the requested amount of reasoning.

Reasoning output and cached tokens are accounted for from actual provider
usage where available. No secret tokens, account credentials or provider
configurations are exposed through the preference API.

## Context window and output limits

For an open chat, **Chat Context** shows the selected model's context
window, maximum output tokens and the origin of each value. When a provider
reports these limits in its authenticated model catalog, its fields take
precedence over the cached models.dev catalog and older built-in estimates,
unless the account explicitly overrode the relevant field. The limits
refresh when the selected model or provider changes.

**Unknown means unknown, not unlimited.** A built-in context estimate is
identified as an estimate; a missing output limit is shown as unknown.
The **Max tokens** control distinguishes the configured chat allowance from
the model's maximum. For providers with unreported limits, the app retains a
conservative *manual, unverified* cap instead of pretending the value came
from the provider. Existing oversized chat overrides are bounded to the
selected model's known output maximum when sending.

All clients read the same owner-protected Gateway projection:
`GET /api/v1/sessions/{session_id}/limits`.
In CLI use `mnerys limits --session SESSION_ID`; the TUI updates the
session header after model changes. The provider catalog probe is bounded,
cached and does not run inference.

## Rename a model endpoint

In **Settings → Added Models**, select **Rename** on an existing endpoint
and enter its new display name. This updates the endpoint label in place;
the endpoint ID, URL, credentials and enabled model list remain unchanged.

For implementation and acceptance details, read the
[Mnerys roadmap](https://github.com/isyuricunha/mnerys/blob/main/docs/ROADMAP.md).
