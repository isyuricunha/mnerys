# mnerys-cli

The command line client for [Mnerys](https://github.com/isyuricunha/mnerys).
`mnerys` is a lightweight adapter of the shared authenticated Gateway API:
it never imports the web server, the database stack or the agent loop, and
it never decides approvals or session ownership on its own.

## Install

Python 3.11 or later is required.

```bash
uv tool install /path/to/packages/mnerys-cli
# or, from a built wheel:
uv tool install ./mnerys_cli-X.Y.Z-py3-none-any.whl
```

Replace the wheel filename with a matching asset from the desired GitHub Release. This package is not published on PyPI. Installation is per-user; no `sudo` or symlink hacks are required.

## Commands

- `mnerys --version` — installed CLI version.
- `mnerys --help` — complete command documentation.
- `mnerys connect` — configure and select an authenticated Gateway profile.
- `mnerys chat "message"` — non-interactive chat/agent turn.
- `mnerys agents list`, `mnerys models list`, `mnerys tools list` — discovery.
- `mnerys doctor` — diagnose installation, configuration and connectivity.
- `mnerys serve` — run a configured local server (local runtime required).

Secrets are stored with restrictive permissions and never echoed.

For noninteractive setup, use `mnerys connect --token-stdin --verify` with the
token supplied on standard input. This overrides any inherited `MNERYS_TOKEN`;
empty input sends no token. Without an explicit token option, `connect` can
use `MNERYS_TOKEN`. If Gateway verification fails, the saved profile is
unchanged.

Current client versions serialize profile writes in the same local
configuration directory, so overlapping `connect` commands for different
names preserve both profiles; the last committed profile becomes active.
Do not delete `profiles.lock` while any client is running. Older client
versions that do not take this lock should not write the same directory
at the same time. If a command opened the old profile just before a
reconnect retired its token, the command can fail locally rather than
retry with a different connection. Run the command again to load the
current profile.
