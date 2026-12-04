# Install Mnerys

Choose the client if someone already runs a Gateway for you. Run the native
server or Docker Compose only if you want to host your own Web app, Gateway,
and data. Mnerys is still in early development; test upgrades on a copy before
using them with data you need to keep.

| Profile | What you install | What remains elsewhere |
| --- | --- | --- |
| Remote CLI or TUI | Per-user `mnerys` command, Python 3.11+, and optional Textual | Web app, conversations, models and tools stay on the Gateway. |
| Native server | Source checkout, server dependencies and Uvicorn | SQLite needs no separate service. PostgreSQL 17 and other integrations are optional. |
| Docker Compose | Source checkout, Docker and the Compose plugin | Container data remains in the configured host directories and volumes. |

## Remote CLI or TUI

From a Mnerys source checkout with Git metadata and [uv](https://docs.astral.sh/uv/concepts/tools/):

```bash
uv tool install --python 3.11 ./packages/mnerys-cli
mnerys --version
mnerys connect --endpoint https://gateway.example.com --verify
mnerys doctor
```

Replace the example origin with the address of a Gateway you trust. Use the
connection flow to enter the token issued by that Gateway. Do not include a
token on the command line or send it to a different origin. A normal chat token
does not grant administrative access.

For Textual, install the source extra instead, then run `mnerys tui`:

```bash
uv tool install --python 3.11 './packages/mnerys-cli[tui]'
mnerys tui
```

The same client can install from a matching wheel when the desired
[GitHub Release](https://github.com/isyuricunha/mnerys/releases) actually has
that asset. This project does not publish the package on PyPI. See the
[CLI guide](../cli.md) for wheel installation, upgrading and reinstalling a
previous client without erasing its Gateway profile. A successful `connect
--verify` confirms authenticated Gateway access; it does not send a model
prompt or verify inference.

`mnerys doctor` checks the selected profile or environment override. It
requires a healthy endpoint and the authenticated Gateway v1 model
catalog; a generic success response is not enough. An empty catalog
means no registered models are visible. A failed connection check
does not print the server's raw error body or run inference. A fresh
wheel installation was checked against a loopback HTTP service with a
healthy response but no Gateway catalog: an endpoint override sent no
stored credential, and a failed verified reconnect preserved the original
profile.

A local Linux AMD64 rehearsal installed the same source-built lightweight
wheel in fresh CPython 3.12 and 3.13 environments. Both clients authenticated
to the same native Gateway and read the exact conversation shown in its
signed-in Web export; only one call reached the local fixture provider.
Separate fresh installs of the Textual extra on both interpreters opened
a saved conversation and read the latest Web reasoning preference using
a headless terminal driver. This is remote-client evidence, not native
server compatibility on these Python versions, published artifacts, or
certification across different terminal applications.

## Native server

These commands are for a new local checkout on a POSIX host with Git,
Python 3.11, and uv. To keep a test instance separate from a real database,
use a private writable data directory that does not already contain a
Mnerys install.

```bash
python3.11 -m venv .venv
uv pip install --python .venv/bin/python -r requirements.txt
AUTH_ENABLED=true LOCALHOST_BYPASS=false ODYSSEUS_DATA_DIR="$PWD/data" \
  .venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 7021
```

Open <http://127.0.0.1:7021> and complete first-run setup. Create credentials
locally before making the app reachable from anywhere else. No provider
credential is needed to verify that the Web server and authentication work.
Provider inference, optional tool dependencies and outbound integrations
need their own setup and verification.

The remote client does not contain the server. To use `mnerys serve` from a
separate client installation, set `MNERYS_APP_DIR` to the server checkout containing `app.py` and
`MNERYS_APP_PYTHON` to the Python executable with the server dependencies.
A missing runtime directory or a Python executable that cannot start is a
configuration error; the launcher does not report the server as healthy.
On POSIX, the launcher replaces itself with Uvicorn, so a supervisor can
send its stop signal to the tracked process instead of leaving a child
listener running. The [native deployment guide](NATIVE_PREVIEW.md) covers
supervised service operation. For the optional
database backend, follow [PostgreSQL 17 setup and migration](POSTGRESQL17.md).
Switching a database URL alone does not copy data.

For a SQLite upgrade rehearsal, stop every writer and keep the original data
and release untouched. Use `odysseus-backup snapshot` and `verify` before
running the candidate against a **separate restore**. Check that the same
account and token open the expected conversation on both the Web and the
installed CLI. To rehearse rollback, stop the candidate, restore the
pre-upgrade snapshot into another directory, and point the previous release
at that directory. Do not start old code on a database it has not been
verified to support. Keep the candidate directory for investigation and
recovery of changes made after the snapshot. On POSIX, the backup tool
syncs the published archive directory, and restore syncs staged files and
the directories involved in activation. Restore still uses separate renames:
if interrupted, keep writers stopped and verify both the active data path
and the retained previous state before restarting. The local release-source
rehearsal is in `tests/test_mnerys_native_server_rollback.py`; it is not a secure
production rollback plan or a Docker/ARM certification.

## Docker Compose

Use a fresh checkout and review [.env.example](../../.env.example),
[Compose](../../docker-compose.yml) and its optional services before starting.
The main service keeps the name `odysseus` for compatibility. The default
image for the base and standalone GPU profiles is the rolling Mnerys
release-family tag `ghcr.io/isyuricunha/mnerys:v0`. It is a published
release image, not the source checked out on disk. Use the explicit
local build below when testing this checkout.

Create the local environment file on the first install:

```bash
if [ ! -e .env ]; then (umask 077; cp .env.example .env); fi
```

Set `ODYSSEUS_ADMIN_USER` and a strong `ODYSSEUS_ADMIN_PASSWORD` in that
private file before first start. Never commit or share it. Then build and
start the local checkout:

```bash
ODYSSEUS_IMAGE=mnerys:local docker compose up -d --build
```

Keep `ODYSSEUS_IMAGE=mnerys:local` in that install's private `.env`
if you want later recreations to keep selecting the local image.

The default local Web address is <http://127.0.0.1:7011>. Sign in with the
admin credentials configured for that install. Keep
`APP_BIND=127.0.0.1`, authentication enabled and the localhost bypass off for
local setup. Do not publish database or integration ports. For authorized
remote access, use HTTPS or a trusted private network and verify it
independently. Keep the data directory, volumes, and encryption key material
when replacing a container. For a prebuilt release, verify the image and
architecture in the [Mnerys GHCR package](https://github.com/isyuricunha/mnerys/pkgs/container/mnerys).
Set `ODYSSEUS_IMAGE` to the verified digest in your deployment environment
and use `docker compose up -d --no-build` to avoid substituting a local
build. If an existing install explicitly points at another project, it
keeps that override; verify and back up the existing data before switching.
A container manifest does not validate runtime support or GPU drivers.
A local Docker Compose v5.7.0 configuration render checked the CPU and
standalone AMD/NVIDIA files with synthetic settings. The GPU files
matched the corresponding base-plus-overlay render. The default ports
stayed on loopback, and custom host ports did not change the internal
service addresses. This check did not use a Docker daemon, launch
containers, verify hardware, or pull images.

## Upgrading a server with an existing database

A remote CLI or TUI upgrade does not change the Gateway's database. For a
native server or Compose upgrade, review the candidate's schema changes
before starting its app process. In particular, if the database already
has the older Telegram reply-target table, follow the explicit
[turn-status migration](../architecture/TELEGRAM_CLIENT.md#upgrading-an-existing-database).
PostgreSQL startup validates that table even when Telegram is disabled.
Fresh databases do not need this migration.

Rehearse on a separate restore with the candidate's migration script.
Stop application writers before taking the rehearsal or cutover backup.
Keep the data directory and key material together; for PostgreSQL, also
preserve a matching database archive and test both restores. A Compose
host-side SQLite migration needs the file under the resolved host
`APP_DATA_DIR` mount, not the container's `/app/data` path. For PostgreSQL,
verify that the explicit `DATABASE_URL` points to the intended database
from the migration environment. Keep the URL private.

After migration, recheck the schema and start the candidate against the
restored copy. Verify Web sign-in and read a known conversation with the
installed CLI. If startup or verification fails, keep writers stopped and
restore the original release with the pre-upgrade files and database
backup. Recreating a container or switching its image does not roll back
the database.

## Verification and recovery

Local Linux AMD64 tests exercised a fresh client environment and native app,
including Web authentication, the same Gateway credential on a backend
transition, and conversation recovery. These tests do not certify a clean
operating-system install on every platform, Docker/ARM execution, live
providers, or a production cutover. Verify the profile you actually use.

Keep a validated backup before server upgrades. App-source rollback does not
undo database writes or migrations; test restoration separately and do not
delete the original until the new installation is verified.

Native data-directory snapshots use a distinct archive name by default, so
snapshots created in the same second retain separate restore points. An
explicit `snapshot --out PATH` still replaces that path after successful
staging. `scripts/odysseus-backup list` lists regular, visible `.tar.gz`
and `.tgz` files in the default backup directory. Unfinished writes, links
and unrelated files are not listed. A listing is not proof of integrity:
`scripts/odysseus-backup verify PATH` checks the archive structure. Use
`scripts/odysseus-backup restore PATH --check` to stage that archive
privately beside the configured data directory and
check any SQLite databases in the staged copy. It does not replace or
stop the running application, migrate schemas, or prove that a restored
application boots. Leave space for the staged archive. The backup and
restore workflow for the PostgreSQL primary database stays separate.
