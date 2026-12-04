# PostgreSQL 17 support — primary Mnerys database

**Status:** PostgreSQL 17 is a supported *optional backend for the primary SQLAlchemy database*, validated against disposable PostgreSQL 17 instances. The maintainer's **private native preview now runs on PostgreSQL 17**, following an offline migration with full row-integrity comparison, health/readiness verification, and a verified restore rehearsal. **SQLite remains the product default** and is not deprecated.

## Scope and limitations

| Component | State |
| --- | --- |
| Main SQLAlchemy tables (sessions, documents, tasks, model endpoints and other mapped records) | PostgreSQL 17 supported for clean databases |
| Startup migrations | PostgreSQL has a dedicated path; existing incomplete schemas fail closed until a reviewed migration |
| Default installation | SQLite, unchanged |
| SQLite → PostgreSQL main-database data transfer | Explicit transactional migration tool; no automatic live cutover |
| Local email/scheduling auxiliary storage | Still SQLite; **not** moved by `DATABASE_URL` |
| Local auth/settings files, encrypted secrets key, uploads, vector/search state | Remain local; preserve `DATA_DIR` |
| Chat transcript search | SQLite FTS5 is SQLite-only; PostgreSQL uses the existing SQLAlchemy text-search fallback |
| Native preview deploy automation | SQLite backup or PostgreSQL 17 custom archive via an explicitly configured private backup helper; code rollback remains schema-aware |

A PostgreSQL connection does **not** magically replace local file storage or migrate email scheduling. No backend switching occurs automatically.

## New installation

Create a **dedicated database and least-privilege role** in your PostgreSQL 17 server. Keep credentials and the endpoint in private environment configuration, **never in Git, documentation, screenshots or shared logs**.

Use SQLAlchemy's `postgresql+psycopg2://` connection URL in the **private** `DATABASE_URL` setting. A generic illustration, not a real endpoint:

```dotenv
DATABASE_URL=postgresql+psycopg2://<DB_USER>:<DB_PASSWORD>@db.example.com/<DB_NAME>
```

The `psycopg2-binary` driver is already installed from `requirements.txt`. Use encrypted network transport, proper authentication and narrowly scoped database privileges appropriate to your environment. Provisioning PostgreSQL remains external to the Mnerys application; the app runs natively and does not require Docker.

On startup, SQLAlchemy creates missing tables. Mnerys then inspects the PostgreSQL schema and refuses to start if mapped columns are missing. This is deliberate: **`create_all()` does not upgrade existing tables**, and arbitrary automatic DDL changes can corrupt an established installation. PostgreSQL startup does not run the legacy SQLite migrations.

## Migrating an existing SQLite main database

**Do not point a live Mnerys instance at PostgreSQL and assume data will follow.** Migrate during a planned, approved maintenance operation, after validating backups and recovery.

The repo contains `scripts/migrate_sqlite_to_postgres.py`, which works on a **consistent snapshot** of the SQLite main database and copies only mapped SQLAlchemy tables into a **completely empty PostgreSQL 17 database**.

- The tool imports the canonical mappings without initializing the configured application engine. It reads a copy produced by the [SQLite Online Backup API](https://www.sqlite.org/backup.html) and checks the source schema without running application startup migrations.
- The migration copies encrypted ORM fields as stored, without decrypting or re-encrypting them. It rejects legacy plaintext in those fields. Keep the existing key material and verify the migrated application can still open its credentials; the migration does not validate decryption.
- Data and DDL are inserted in a single PostgreSQL transaction. After every table is copied, logical row counts and contents are compared; a failed copy rolls the destination transaction back. The tool restarts owned auto-increment sequences beyond the copied IDs in the same transaction so the first new write cannot reuse an imported ID. If the copied IDs exhaust a sequence, the migration refuses to commit.
- It rejects missing/extra source columns, nonempty targets, other PostgreSQL major versions, and `--apply` without an explicit **sole writer stopped** acknowledgment.
- It does not configure the application, change the live database, restart `systemd`, delete SQLite, change auth files or migrate auxiliary SQLite/Chroma stores.
- Ensure the original private `DATA_DIR`, including encryption key material, remains in place. Never check in or publish that key.

Use the **same private data directory** for the command and the deployment. The target URL is provided only via `MNERYS_MIGRATION_DATABASE_URL` in the **process environment**; do not supply it as a command-line argument. Avoid echoing or persisting it in shell history or shared logs.

```bash
# DB credentials/target URL and data directory are set through private host configuration.
# Inspect source schema and target; no PostgreSQL writes.
python3 -m scripts.migrate_sqlite_to_postgres \
  --sqlite "<PRIVATE_DATA_DIR>/app.db" --check

# Only after stopping the sole application writer, confirming a verified
# backup and approving the maintenance/cutover plan:
python3 -m scripts.migrate_sqlite_to_postgres \
  --sqlite "<PRIVATE_DATA_DIR>/app.db" --apply --writer-stopped
```

The source and destination may contain private user conversations, settings and tokens. **Do not expose migration dumps, query results, connection URLs or logs in any public artifact.**

**For any future cutover:** verify a PostgreSQL 17 custom-format backup using the server's own PG17 tools, test restoration in an isolated database, freeze live writes and scheduled jobs, then verify application-level workflows and ownership after copying. The native preview runner supports PostgreSQL backups only when an executable private backup helper is explicitly configured and verified. It does not perform SQLite-to-PostgreSQL cutover automatically; each cutover requires its own guarded maintenance operation. The maintainer preview's successful cutover **does not** imply that all authenticated chat/agent workflows or auxiliary data stores have been migrated and end-to-end certified.

## Test coverage

The optional integration tests in `tests/test_postgresql_support.py` and
`tests/test_sqlite_postgres_migration.py` use separate disposable PostgreSQL 17
databases. The first verifies fresh schema creation, repeat initialization,
constraints, and session/message CRUD using `MNERYS_TEST_POSTGRES_URL`.
The second uses `MNERYS_TEST_PG_MIGRATION_URL`, a dedicated empty loopback
database and owner named `mnerys_test_migration`, to verify the migration
preflight, transactional copy, the first automatically numbered insert,
and rollback when that generator cannot advance. Neither test initializes the other's
target or relaxes the empty-target rule. CI provisions both databases with
temporary credentials in a local PostgreSQL service, then destroys it.

Run the unit portion locally (PostgreSQL integration is skipped if no disposable URL is supplied):

```bash
python3 -m pytest -q tests/test_postgresql_support.py tests/test_sqlite_postgres_migration.py
```

A separate local test starts Mnerys on fresh SQLite data, creates a synthetic
account and chat token, and stops the sole writer before running the documented
migration command. It starts the native app on PostgreSQL 17 with the same
private data directory and verifies the saved conversation and onboarding
through both Web authentication and the Gateway chat credential. The migrated
session still refuses a stale revision; an accepted PostgreSQL edit leaves
the original SQLite file and its conversation unchanged. Returning to the
original database in the drill does not copy new PostgreSQL writes back.

The original PostgreSQL 17 integration tests used a temporary database. The maintainer preview's live cutover was validated separately: a consistent SQLite backup was preserved, mapped rows matched the PostgreSQL database, a PostgreSQL 17 archive was created and successfully restored to an isolated test database, and the live application passed health, login, authentication and trusted readiness checks. This does not replace full authenticated chat/agent end-to-end testing.

## Rehearse restoring the current Gateway database

The PostgreSQL CI job provisions two empty databases with separate
non-superuser roles for `tests/test_mnerys_pg17_restore_drill.py`. It uses
PostgreSQL 17's [custom archive](https://www.postgresql.org/docs/17/app-pgdump.html)
and a [single-transaction restore](https://www.postgresql.org/docs/17/app-pgrestore.html)
with no source owner or ACL changes. The input archive is generated from a
synthetic fixture in the same run; this drill does not accept external dumps,
existing databases or a production connection. It refuses a nonempty target.

Verify application state as well as table counts: the exact owner, session
incarnation, model settings and saved answer must survive; interrupted work
must not restart; a previous reminder receipt must not repeat and a moved
pending reminder must deliver only once at the new time. Also verify a
restored foreign-key constraint. This drill does not back up auth/settings
files, uploads, local SQLite stores, vector indexes or global PostgreSQL roles.

## Rehearse restoring PostgreSQL and local application data together

A PostgreSQL archive and a local data-directory archive are separate
artifacts. Stop the application and all writers before collecting both.
A consistent PostgreSQL archive by itself does not synchronize account
configuration, onboarding progress, or other files with the database.
Restore the matching pair into a new data directory and a separate empty
database before considering a cutover. Keep the source unchanged while
checking the restored copy.

The native app drill in `tests/test_mnerys_pg17_native_recovery.py` uses
its own disposable source and target roles and databases. It captures
the stopped app's data directory with `odysseus-backup` and the main
database with PostgreSQL 17's `pg_dump`. It restores files with
`odysseus-backup` and SQL in one `pg_restore` transaction. Then the
actual app proves that the original login, an existing chat-scoped
token, setup checklist and exact saved Web response still work. An edit
to the restored SQL state and one to the restored file state are both
checked against the unchanged source. This is a synthetic local
rehearsal. It does not verify uploads, vector services, global roles,
Docker application images or a production cutover.

## Official technical references

- [SQLAlchemy PostgreSQL dialect](https://docs.sqlalchemy.org/en/20/dialects/postgresql.html)
- [SQLAlchemy schema reflection](https://docs.sqlalchemy.org/en/20/core/reflection.html)
- [PostgreSQL 17 ALTER TABLE](https://www.postgresql.org/docs/17/sql-altertable.html)
- [Alembic migration design](https://alembic.sqlalchemy.org/en/latest/batch.html)

Long term, move handwritten schema migrations to a versioned, reviewable migration framework with PostgreSQL/SQLite dialect-specific operations. Do not replace safe migration plans with automatic schema guesses.
