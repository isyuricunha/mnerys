"""Private DB-clock ownership of queued and running task receipts.

The lease is not permission to execute again. An expired running receipt
has an unknown outcome and must never be retried as the same occurrence.
"""

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import BigInteger, case, cast, extract, func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from src.database_schema import ScheduledTask, TaskRun, TaskRunControl, TaskRunLease, TaskRunUnconfirmedOutcome

logger = logging.getLogger(__name__)

LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 30
ACTIVE_STATUSES = ("queued", "running")


def db_epoch(db):
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        return cast(func.floor(extract("epoch", func.clock_timestamp())), BigInteger)
    if dialect == "sqlite":
        return cast(func.strftime("%s", "now"), BigInteger)
    raise RuntimeError("Unsupported scheduler database")


def add_lease(db, run_id: str, holder: str, scheduled_for: datetime | None) -> None:
    db.add(TaskRunLease(
        run_id=run_id, holder=holder, scheduled_for=scheduled_for,
        expires_epoch=db_epoch(db) + LEASE_SECONDS,
    ))


def add_control(db, run_id: str, holder: str) -> None:
    """Old workers have no control row and cannot accept remote stops."""
    db.add(TaskRunControl(run_id=run_id, holder=holder))


async def wait_heartbeat(delay: float) -> None:
    await asyncio.sleep(delay)


def pending_stop(run_id, holder):
    return select(TaskRunControl.run_id).where(
        TaskRunControl.run_id == run_id, TaskRunControl.holder == holder,
        TaskRunControl.stop_requested_epoch.isnot(None),
    ).exists()


def live_pending_stop(db, run_id):
    """Display only whether a live worker has an exact pending request."""
    return select(TaskRunControl.run_id).join(
        TaskRunLease,
        (TaskRunLease.run_id == TaskRunControl.run_id) & (TaskRunLease.holder == TaskRunControl.holder),
    ).where(
        TaskRunControl.run_id == run_id, TaskRunControl.stop_requested_epoch.isnot(None),
        TaskRunLease.expires_epoch > db_epoch(db),
    ).correlate(TaskRun).exists()


def request_stop(session_factory, task_id: str, run_id: str, *, owner: str) -> bool:
    """Record intent only for the exact still-live browser-owned receipt."""
    if not owner:
        return False
    try:
        with session_factory.begin() as db:
            admitted = select(TaskRunLease.run_id).join(
                TaskRun, TaskRun.id == TaskRunLease.run_id,
            ).join(ScheduledTask, ScheduledTask.id == TaskRun.task_id).where(
                TaskRunLease.run_id == TaskRunControl.run_id, TaskRunLease.holder == TaskRunControl.holder,
                TaskRunLease.expires_epoch > db_epoch(db), TaskRun.id == run_id, TaskRun.task_id == task_id,
                TaskRun.status.in_(ACTIVE_STATUSES), ScheduledTask.owner == owner,
            ).exists()
            accepted = db.query(TaskRunControl).filter(
                TaskRunControl.run_id == run_id, admitted,
            ).update({
                TaskRunControl.stop_requested_epoch: func.coalesce(
                    TaskRunControl.stop_requested_epoch, db_epoch(db),
                ),
            }, synchronize_session=False)
        return accepted == 1
    except SQLAlchemyError as exc:
        logger.warning("Scheduled receipt stop request unavailable (%s)", type(exc).__name__)
        return False


def tracked_runs():
    """Tasks with an owned receipt, including expiry pending reconciliation."""
    return select(TaskRun.task_id).join(TaskRunLease, TaskRunLease.run_id == TaskRun.id).where(
        TaskRun.status.in_(ACTIVE_STATUSES),
    )


def live_runs(db):
    return tracked_runs().where(TaskRunLease.expires_epoch > db_epoch(db))


def lease_live(db, run_id: str, holder: str):
    return select(TaskRunLease.run_id).where(
        TaskRunLease.run_id == run_id, TaskRunLease.holder == holder,
        TaskRunLease.expires_epoch > db_epoch(db),
    ).exists()


def fence(db, run_id: str, holder: str, *, statuses=ACTIVE_STATUSES) -> bool:
    """Renew and lock the lease in the caller's short transaction.

    Never resurrect an expired lease. Recovery must acquire the same
    lease row before it can change a leased receipt.
    """
    with db.no_autoflush:
        run_is_current = select(TaskRun.id).where(
            TaskRun.id == run_id, TaskRun.status.in_(statuses),
        ).exists()
        count = db.query(TaskRunLease).filter(
            TaskRunLease.run_id == run_id, TaskRunLease.holder == holder,
            TaskRunLease.expires_epoch > db_epoch(db), run_is_current,
        ).update({TaskRunLease.expires_epoch: db_epoch(db) + LEASE_SECONDS}, synchronize_session=False)
    return count == 1


def lease_tick(session_factory, run_id: str, holder: str) -> tuple[bool | None, bool]:
    try:
        with session_factory() as db:
            renewed = fence(db, run_id, holder)
            requested = renewed and db.query(pending_stop(run_id, holder)).scalar() is True
            db.commit()
            return renewed, requested
    except SQLAlchemyError as exc:
        logger.warning("Scheduled receipt lease renewal unavailable (%s)", type(exc).__name__)
        return None, False


def renew(session_factory, run_id: str, holder: str) -> bool | None:
    renewed, _ = lease_tick(session_factory, run_id, holder)
    return renewed


def drop_terminal_lease(session_factory, run_id: str, holder: str) -> None:
    try:
        with session_factory() as db:
            active = select(TaskRun.id).where(
                TaskRun.id == run_id, TaskRun.status.in_(ACTIVE_STATUSES),
            ).exists()
            db.query(TaskRunLease).filter(
                TaskRunLease.run_id == run_id, TaskRunLease.holder == holder, ~active,
            ).delete(synchronize_session=False)
            db.query(TaskRunControl).filter(
                TaskRunControl.run_id == run_id, TaskRunControl.holder == holder, ~active,
            ).delete(synchronize_session=False)
            db.commit()
    except SQLAlchemyError as exc:
        logger.warning("Scheduled receipt lease cleanup unavailable (%s)", type(exc).__name__)


def prune_terminal_leases(db) -> None:
    """Clean up after a process exited between a terminal commit and release."""
    active = select(TaskRun.id).where(
        TaskRun.id == TaskRunLease.run_id, TaskRun.status.in_(ACTIVE_STATUSES),
    ).exists()
    expired = db.query(TaskRunLease).filter(
        TaskRunLease.expires_epoch <= db_epoch(db), ~active,
    )
    if expired.with_entities(TaskRunLease.run_id).first() is not None:
        expired.delete(synchronize_session=False)
    has_lease = select(TaskRunLease.run_id).where(
        TaskRunLease.run_id == TaskRunControl.run_id, TaskRunLease.holder == TaskRunControl.holder,
    ).exists()
    orphaned_controls = db.query(TaskRunControl).filter(~has_lease)
    if orphaned_controls.with_entities(TaskRunControl.run_id).first() is not None:
        orphaned_controls.delete(synchronize_session=False)


def recover(session_factory, utcnow, *, include_legacy: bool = False) -> bool:
    """Abort only an expired or legacy unowned receipt, never a live run."""
    try:
        with session_factory() as db:
            expired = TaskRunLease.expires_epoch <= db_epoch(db)
            if include_legacy:
                expired = or_(expired, TaskRunLease.run_id.is_(None))
            candidates = db.query(TaskRun.id, TaskRun.task_id, TaskRun.status,
                                  TaskRunLease.holder, TaskRunLease.scheduled_for).outerjoin(
                TaskRunLease, TaskRunLease.run_id == TaskRun.id,
            ).filter(TaskRun.status.in_(ACTIVE_STATUSES), expired)
            if include_legacy:
                # Startup still reconciles the full set, including rows
                # that predate leases and have no DB-clock expiry.
                candidates = candidates.order_by(TaskRun.started_at, TaskRun.id)
            else:
                # A running receipt can have unknown effects. Reconcile it
                # before the abandoned queue so a backlog does not delay
                # pausing that occurrence for review. Within each class,
                # use lease expiry, not the submitting worker's wall clock.
                candidates = candidates.order_by(
                    case((TaskRun.status == "running", 0), else_=1),
                    TaskRunLease.expires_epoch, TaskRun.id,
                ).limit(100)
            stale = candidates.all()
            # Use an independent short write transaction per receipt. A
            # worker's renewal after this scan wins the same conditional
            # update/delete, rather than being overwritten by stale data.
            db.rollback()
            for run_id, task_id, status, holder, due_at in stale:
                receipt = db.query(TaskRun).filter(TaskRun.id == run_id, TaskRun.status == status)
                if holder is not None:
                    deleted = db.query(TaskRunLease).filter(
                        TaskRunLease.run_id == run_id, TaskRunLease.holder == holder,
                        TaskRunLease.expires_epoch <= db_epoch(db),
                    ).delete(synchronize_session=False)
                    if deleted != 1:
                        db.rollback()
                        continue
                    db.query(TaskRunControl).filter(
                        TaskRunControl.run_id == run_id, TaskRunControl.holder == holder,
                    ).delete(synchronize_session=False)
                else:
                    lease_exists = select(TaskRunLease.run_id).where(TaskRunLease.run_id == run_id).exists()
                    receipt = receipt.filter(~lease_exists)

                task_query = db.query(ScheduledTask).filter(
                    ScheduledTask.id == task_id, ScheduledTask.status == "active",
                    ~ScheduledTask.id.in_(live_runs(db)),
                )
                if holder is not None:
                    # A manual run does not own a scheduled instant.
                    task_query = task_query.filter(
                        ScheduledTask.next_run == due_at if due_at is not None else False,
                    )
                task = task_query.first()
                now = utcnow()
                pause_once = (
                    status == "running" and task is not None and task.schedule == "once"
                    and (task.trigger_type or "schedule") == "schedule"
                )
                why = (
                    f"Server restarted while task was {status}" if holder is None
                    else f"Worker ownership expired while task was {status}"
                )
                outcome_unconfirmed = status == "running" and (holder is not None or pause_once)
                if outcome_unconfirmed:
                    why += "; delivery may have occurred. Check before rerunning."
                if receipt.update({
                    TaskRun.status: "aborted", TaskRun.error: why, TaskRun.finished_at: now,
                }, synchronize_session=False) != 1:
                    db.rollback()
                    continue
                if outcome_unconfirmed:
                    # Commit the marker with the terminal receipt, never from
                    # the preceding scan or by interpreting the error text.
                    db.add(TaskRunUnconfirmedOutcome(run_id=run_id))
                if task is not None:
                    # Preserve an edit that raced with reconciliation.
                    unchanged = task_query.filter(
                        ScheduledTask.next_run == task.next_run,
                        ScheduledTask.schedule == task.schedule,
                        ScheduledTask.trigger_type == task.trigger_type,
                    )
                    if pause_once or (holder is not None and status == "running"):
                        # Unknown effects require review. Do not silently
                        # resume the next automatic occurrence either.
                        unchanged.update({
                            ScheduledTask.status: "paused", ScheduledTask.next_run: None,
                        }, synchronize_session=False)
                    elif holder is not None and status == "queued":
                        unchanged.update({
                            ScheduledTask.next_run: now + timedelta(seconds=60),
                        }, synchronize_session=False)
                db.commit()
            prune_terminal_leases(db)
            db.commit()
            return True
    except Exception as exc:
        logger.warning("Could not recover stale task receipts (%s)", type(exc).__name__)
        return False
