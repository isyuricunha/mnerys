"""Passive, owner-scoped views over the existing scheduler and receipt store."""

from datetime import timezone

from sqlalchemy import func, select

from core.database import NotificationLog, ScheduledTask, TaskRun, TaskRunLease
from src.database_schema import TaskRunUnconfirmedOutcome
from src.gateway_reminders import legacy_task_scope, visible_notification_scope
from src.task_run_leases import ACTIVE_STATUSES, db_epoch, live_pending_stop


def _timestamp(value):
    if value is None:
        return None
    aware = value.replace(tzinfo=timezone.utc) if value.utcoffset() is None else value.astimezone(timezone.utc)
    return aware.isoformat().replace("+00:00", "Z")


def _next_scheduled_run(status, deadline):
    # Inactive workflows can retain a deadline for recovery. Do not present
    # it as a future run. Active deferred event tasks can have a real deadline.
    return _timestamp(deadline) if status == "active" else None


class GatewayWorkflowViews:
    def __init__(self, sessions):
        self._sessions = sessions

    def workflows(self, owner, status_filter=None, *, limit):
        """Report persisted state only; no schedule resumption or capability checks."""
        with self._sessions() as db:
            query = db.query(
                ScheduledTask.id, ScheduledTask.name, ScheduledTask.status,
                ScheduledTask.schedule, ScheduledTask.trigger_type,
                ScheduledTask.next_run, ScheduledTask.last_run,
            ).filter(ScheduledTask.owner == owner, legacy_task_scope())
            if status_filter is not None:
                query = query.filter(func.lower(ScheduledTask.status) == status_filter)
            rows = query.order_by(ScheduledTask.created_at.desc(), ScheduledTask.id.asc()).limit(limit + 1).all()
        result = {
            "workflows": [
                {"id": identifier, "name": name, "status": status if status_filter is None else status.lower(),
                 "schedule": schedule,
                 "trigger_type": trigger, "next_run": _next_scheduled_run(status, next_run),
                 "last_run": _timestamp(last_run)}
                for identifier, name, status, schedule, trigger, next_run, last_run in rows[:limit]
            ],
            "has_more": len(rows) > limit,
        }
        if status_filter is not None:
            result["status_filter"] = status_filter
        return result

    def runs(self, owner, workflow_id, *, limit):
        with self._sessions() as db:
            # One owner-scoped read gives the current schedule even with
            # no saved runs. Do not infer scheduling from run statuses.
            rows = db.query(
                ScheduledTask.status, ScheduledTask.next_run, TaskRun.id,
                TaskRun.started_at, TaskRun.finished_at, TaskRun.status,
                live_pending_stop(db, TaskRun.id),
                select(TaskRunUnconfirmedOutcome.run_id).where(
                    TaskRunUnconfirmedOutcome.run_id == TaskRun.id,
                ).correlate(TaskRun).exists(),
                select(TaskRunLease.run_id).where(
                    TaskRunLease.run_id == TaskRun.id,
                    TaskRunLease.expires_epoch <= db_epoch(db),
                ).correlate(TaskRun).exists(),
            ).select_from(ScheduledTask).outerjoin(TaskRun, TaskRun.task_id == ScheduledTask.id).filter(
                ScheduledTask.owner == owner, ScheduledTask.id == workflow_id, legacy_task_scope(),
            ).order_by(TaskRun.started_at.desc(), TaskRun.id.asc()).limit(limit + 1).all()
        if not rows:
            return None
        task_status, next_run = rows[0][:2]
        status = task_status if task_status in ("active", "paused", "completed") else None
        return {
            "schedule_state": {"status": status, "next_run": _next_scheduled_run(status, next_run)},
            "runs": [
                {"id": identifier, "status": run_status,
                 # The scheduler reuses this column for queue admission until it
                 # claims the receipt and replaces it with the actual start.
                 "started_at": None if run_status == "queued" else _timestamp(started_at),
                 **({"queued_at": _timestamp(started_at)} if run_status == "queued" else {}),
                 "finished_at": _timestamp(finished_at),
                 **({"worker_outcome_unconfirmed": True} if unconfirmed and run_status == "aborted" else {}),
                 **({"worker_lease_expired": True} if expired and run_status in ACTIVE_STATUSES else {}),
                 **({"stop_requested": True} if pending and not expired and run_status in ACTIVE_STATUSES else {})}
                for _, _, identifier, started_at, finished_at, run_status, pending, unconfirmed, expired in rows[:limit]
                if identifier is not None
            ],
            "has_more": len(rows) > limit,
        }

    def notifications(self, owner, *, limit, epoch=None):
        """Read durable notification summaries without consuming the browser queue."""
        with self._sessions() as db:
            return read_notification_history(db, owner, limit=limit, epoch=epoch)


def read_notification_history(db, owner, *, limit, epoch, include_body=False):
    """One ordered, owner-scoped history; only Web's existing view reads body text."""
    columns = (
        NotificationLog.id, NotificationLog.task_id, NotificationLog.task_name,
        NotificationLog.status, NotificationLog.timestamp,
    )
    if include_body:
        columns += (NotificationLog.body,)
    rows = db.query(*columns).filter(
        NotificationLog.owner == owner, visible_notification_scope(owner, epoch),
    ).order_by(NotificationLog.timestamp.desc(), NotificationLog.id.asc()).limit(limit + 1).all()
    entries = []
    for identifier, task, name, status, timestamp, *detail in rows[:limit]:
        entry = {"id": identifier, "workflow_id": task, "name": name, "status": status,
                 "timestamp": _timestamp(timestamp)}
        if include_body:
            entry["body"] = detail[0]
        entries.append(entry)
    return {"notifications": entries, "has_more": len(rows) > limit}
