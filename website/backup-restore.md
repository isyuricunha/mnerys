---
layout: default
---

# Backup & Restore

Mnerys keeps its local application state in the `data/` directory: the SQLite database
(`app.db`), the Fernet encryption key (`data/.app_key`), the vault, memory, RAG
indexes, personal documents, and uploads. The `scripts/odysseus-backup` tool
snapshots that directory into a single gzip tarball and restores it later.

SQLite's backup API copies each database in a consistent state even when
that database has an active writer. It does not capture every ordinary file
or separate store at the same instant. Stop all writers first if you need a
coordinated snapshot.

> **A snapshot contains your secrets.** The tarball includes the Fernet
> encryption key (`data/.app_key`), the vault, sessions, and any stored
> provider/API tokens — so treat it like a password. Store backups somewhere
> private, never commit them to Git, and prefer an encrypted destination when
> copying them offsite.

## Quick start

Run the tool from the repository root:

```bash
# Create a snapshot and note the path in the JSON result
./scripts/odysseus-backup snapshot

# List local archive candidates (most recent first)
./scripts/odysseus-backup list

# Replace this example with the path returned by snapshot
archive='backups/REPLACE-WITH-THE-RETURNED-NAME.tar.gz'
./scripts/odysseus-backup verify "$archive"
./scripts/odysseus-backup restore "$archive" --check

# Only after stopping every writer: restore into the configured directory
./scripts/odysseus-backup restore "$archive" --yes --writer-stopped
```

The backup script uses the Python standard library. Use Python 3.11 or newer;
you don't need the app's virtual environment active.

Every command prints a JSON result. Add `--pretty` for indented output.

## Commands

### `snapshot`

Writes a private `tar.gz` of the configured application data directory
to a new `backups/odysseus-backup-<timestamp>-<id>.tar.gz`. Two snapshots in
the same second get separate restore points. A failure before publication
leaves an existing archive untouched. SQLite databases are copied with SQLite's backup API
and checked for integrity; active journal files are not included in those
copies. Ordinary files and different stores are not captured at one instant.
Stop all writers first if you need a coordinated snapshot across them.

| Flag | Effect |
| --- | --- |
| `--out PATH` | Use a specific path **outside** `data/`. An archive already at that path is replaced when the new archive is published. |
| `--include-research` | Include `data/deep_research/` (skipped by default — research runs are large). |
| `--include-attachments` | Include `data/mail-attachments/` (skipped by default — cached IMAP extractions, re-derivable). |

By default the snapshot includes everything under `data/` **except**
`deep_research/` and `mail-attachments/`. Personal uploads and documents are
included.

```bash
# Snapshot straight to a mounted NAS path
./scripts/odysseus-backup snapshot --out /mnt/nas/odysseus-$(date +%F).tar.gz

# Full snapshot including research runs and mail attachments
./scripts/odysseus-backup snapshot --include-research --include-attachments
```

### `list`

Lists visible, regular `.tar.gz` and `.tgz` files in `backups/` by
modification time, newest first. Temporary files and links are excluded.
The list does not verify archive contents.

### `verify PATH`

Checks the compressed archive and its member paths without extracting them.
This is not a restore rehearsal. Test restoration and application reads in
an isolated directory before relying on the backup.
The native SQLite acceptance test restores into a separate directory, starts
Mnerys there, and verifies that the same account and CLI can read saved
onboarding state. It does not validate optional external stores.

### `restore PATH --check`

Stages the archive privately and checks its SQLite databases without
replacing the configured data directory. This does not boot the application
or verify external databases. Leave room for the staged copy.

### `restore PATH --yes --writer-stopped`

Restores the configured application data directory. The tool follows
`ODYSSEUS_DATA_DIR` or the normal source-checkout `data/` default. It does
not restore an external PostgreSQL database.

> **Restore replaces local state.** Stop the app, scheduler and every
> process writing to this directory before restoring. Confirm the
> destination and retain a separate validated copy. Run only one restore
> for a directory at a time.

Files are extracted into a private staging directory beside the target
before the old data is moved. Restored SQLite files undergo an integrity
check in staging. If extraction or validation fails, the current directory
is unchanged. On success, the command reports the previous data directory
it retained. If the replacement rename fails, it attempts to put the
previous directory back. Keep the retained path until application-level
validation succeeds. Archives with unsafe or duplicate paths, links, or special file entries
are refused, and the restore target must not be a symlink or mount point.

## Scheduling offsite backups

The tarball output composes cleanly with cron and any copy tool. For example, a
nightly snapshot copied offsite:

```cron
0 3 * * *  cd /path/to/odysseus && ./scripts/odysseus-backup snapshot --out "/mnt/nas/odysseus-$(date +\%F).tar.gz"
```

Swap the `--out` target for `scp`, `rclone`, `s3cmd`, or similar to push the
snapshot to remote storage.

## Docker vs native installs

The tool reads `data/` and writes `backups/` relative to the repository root, so
where you run it matters:

- **Native installs** — run it from the repo root as shown above. `data/` and
  `backups/` are both in the repo directory.
- **Docker** — `docker-compose.yml` bind-mounts the host's `./data` to
  `/app/data`, so the live data is also present on the host. **Run the tool on
  the host** from the repo root; the snapshot reads the bind-mounted `./data` and
  writes to `./backups` on the host. Running it *inside* the container is not
  recommended, because `backups/` is not a mounted volume and the tarball would
  be lost when the container is recreated.

> **ChromaDB caveat (Docker only).** In the Docker setup, ChromaDB stores its
> vectors in a separate Compose-managed volume (declared as `chromadb-data`),
> **not** under `./data`. `odysseus-backup` therefore does not capture the Docker
> ChromaDB store. Back it up separately if you need it. Compose prefixes the
> volume with the project name, so find the real name first
> (`docker volume ls | grep chromadb`), then archive it — for example:
>
> ```bash
> docker run --rm -v <project>_chromadb-data:/data -v "$PWD":/backup \
>   alpine tar czf /backup/chromadb.tar.gz -C /data .
> ```
>
> On native installs ChromaDB lives at `data/chroma/` and is included in the
> snapshot normally.
>
> **Upgrading from a pre-#6166 install?** The old Compose files mounted
> `chromadb-data` at the wrong path (`/chroma/chroma`), so the volume was
> always empty while live data accumulated in the container's writable layer
> under `/data`. If you have a running pre-#6166 ChromaDB container, follow
> [docs/deployment/migrations/chromadb-volume-migration.md](https://github.com/isyuricunha/mnerys/blob/main/docs/deployment/migrations/chromadb-volume-migration.md)
> to rescue that data before recreating or deleting existing containers. The
> migration guide provides step-by-step instructions for recovery, backup
> verification, volume seeding, rollback, and re-indexing.
