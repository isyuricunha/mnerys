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

## Rename a model endpoint

In **Settings → Added Models**, select **Rename** on an existing endpoint
and enter its new display name. This updates the endpoint label in place;
the endpoint ID, URL, credentials and enabled model list remain unchanged.

For implementation and acceptance details, read the
[Mnerys roadmap](https://github.com/isyuricunha/mnerys/blob/main/docs/ROADMAP.md).
