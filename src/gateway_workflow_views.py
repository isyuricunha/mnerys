"""Passive, owner-scoped views over the existing scheduler and receipt store."""

from datetime import timezone

from core.database import NotificationLog, ScheduledTask, TaskRun
from src.gateway_reminders import legacy_task_scope, visible_notification_scope


def _timestamp(value):
    if value is None:
        return None
    aware = value.replace(tzinfo=timezone.utc) if value.utcoffset() is None else value.astimezone(timezone.utc)
    return aware.isoformat().replace("+00:00", "Z")


class GatewayWorkflowViews:
    def __init__(self, sessions):
        self._sessions = sessions

    def workflows(self, owner, *, limit):
        """Report persisted state only; no schedule resumption or capability checks."""
        with self._sessions() as db:
            rows = db.query(
                ScheduledTask.id, ScheduledTask.name, ScheduledTask.status,
                ScheduledTask.schedule, ScheduledTask.trigger_type,
                ScheduledTask.next_run, ScheduledTask.last_run,
            ).filter(ScheduledTask.owner == owner, legacy_task_scope()).order_by(
                ScheduledTask.created_at.desc(), ScheduledTask.id.asc(),
            ).limit(limit + 1).all()
        return {
            "workflows": [
                {"id": identifier, "name": name, "status": status, "schedule": schedule,
                 "trigger_type": trigger, "next_run": _timestamp(next_run), "last_run": _timestamp(last_run)}
                for identifier, name, status, schedule, trigger, next_run, last_run in rows[:limit]
            ],
            "has_more": len(rows) > limit,
        }


    def runs(self, owner, workflow_id, *, limit):
        with self._sessions() as db:
            if db.query(ScheduledTask.id).filter(ScheduledTask.id == workflow_id, ScheduledTask.owner == owner, legacy_task_scope()).first() is None:
                return None
            # Match the live owner on the actual read as well as the existence check.
            rows = db.query(TaskRun.id, TaskRun.started_at, TaskRun.finished_at, TaskRun.status).join(
                ScheduledTask, ScheduledTask.id == TaskRun.task_id,
            ).filter(ScheduledTask.owner == owner, TaskRun.task_id == workflow_id, legacy_task_scope()).order_by(
                TaskRun.started_at.desc(), TaskRun.id.asc(),
            ).limit(limit + 1).all()
        return {
            "runs": [
                {"id": identifier, "status": status, "started_at": _timestamp(started_at),
                 "finished_at": _timestamp(finished_at)}
                for identifier, started_at, finished_at, status in rows[:limit]
            ],
            "has_more": len(rows) > limit,
        }


    def notifications(self, owner, *, limit, epoch=None):
        """Read durable notification summaries without consuming the browser queue."""
        with self._sessions() as db:
            rows = db.query(
                NotificationLog.id, NotificationLog.task_id, NotificationLog.task_name,
                NotificationLog.status, NotificationLog.timestamp,
            ).filter(NotificationLog.owner == owner, visible_notification_scope(owner, epoch)).order_by(
                NotificationLog.timestamp.desc(), NotificationLog.id.asc(),
            ).limit(limit + 1).all()
        return {
            "notifications": [
                {"id": identifier, "workflow_id": task, "name": name, "status": status, "timestamp": _timestamp(timestamp)}
                for identifier, task, name, status, timestamp in rows[:limit]
            ],
            "has_more": len(rows) > limit,
        }
