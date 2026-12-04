---
layout: default
---

# Backup & Restore

Odysseus keeps all of your state in the `data/` directory — the SQLite database
(`app.db`), the Fernet encryption key (`data/.app_key`), the vault, memory, RAG
indexes, personal documents, and uploads. The `scripts/odysseus-backup` tool
snapshots that directory into a single gzip tarball and restores it later.

Snapshots are safe to take while the app is running: SQLite databases are copied
through SQLite's own `.backup` API rather than a raw file copy, so an in-flight
write can't corrupt the snapshot.

> **A snapshot contains your secrets.** The tarball includes the Fernet
> encryption key (`data/.app_key`), the vault, sessions, and any stored
> provider/API tokens — so treat it like a password. Store backups somewhere
> private, never commit them to Git, and prefer an encrypted destination when
> copying them offsite.

## Quick start

Run the tool from the repository root:

```bash
# Create a snapshot → backups/odysseus-backup-<YYYYMMDD-HHMMSS>.tar.gz
./scripts/odysseus-backup snapshot

# List existing snapshots (most recent first)
./scripts/odysseus-backup list

# Check a tarball's integrity without extracting it
./scripts/odysseus-backup verify backups/odysseus-backup-20260101-120000.tar.gz

# Restore (destructive — see the warning below)
./scripts/odysseus-backup restore backups/odysseus-backup-20260101-120000.tar.gz --yes --writer-stopped
```

The script depends only on the Python standard library, so any `python3` on your
`PATH` will run it — you don't need the app's virtualenv active.

Every command prints a JSON result. Add `--pretty` for indented output.

## Commands

### `snapshot`

Writes a private `tar.gz` of the configured application data directory
to `backups/<timestamp>.tar.gz`. A failed snapshot leaves the previous
archive untouched. SQLite databases are copied with SQLite's backup API
and checked for integrity; active journal files are not included in those
copies. Ordinary files and different stores are not captured at one instant.
Stop all writers first if you need a coordinated snapshot across them.

| Flag | Effect |
| --- | --- |
| `--out PATH` | Write to a specific path instead of the default `backups/` location. Must be **outside** `data/`. |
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

Lists the tarballs in `backups/`, most recent first, with size and modification
time.

### `verify PATH`

Checks the compressed archive and its member paths without extracting them.
This is not a restore rehearsal. Test restoration and application reads in
an isolated directory before relying on the backup.
The native SQLite acceptance test restores into a separate directory, starts
Mnerys there, and verifies that the same account and CLI can read saved
onboarding state. It does not validate optional external stores.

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
