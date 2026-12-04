"""Bounded exactly-once private Web reminders using the native task tables.

The only effect is a local receipt inserted in the same transaction that
finishes the task. No provider, tool dispatch, session, webhook or outbound
delivery is involved.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from math import isfinite
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from core.database import NotificationLog, ScheduledTask, TaskRun

logger = logging.getLogger(__name__)

REMINDER_KIND = "gateway_web_reminder"
_MISSED_RUN_GRACE = timedelta(hours=24)
_MAX_SCHEDULED_AHEAD = timedelta(days=366)
_BATCH = 16
_NOTICE_PREFIX = "gwr-"


class ReminderConflict(ValueError):
    """A key or terminal reminder cannot be used as requested."""


@dataclass(frozen=True)
class ReminderNotice:
    id: str
    owner: str
    account_epoch: float
    task_id: str
    task_name: str
    body: str
    timestamp: str


def _iso_utc(value: datetime) -> str:
    return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def _deterministic_id(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()


def active_account_epoch(users, owner: str) -> float | None:
    record = users.get(owner) if isinstance(users, Mapping) else None
    epoch = record.get("created") if isinstance(record, Mapping) else None
    if type(epoch) not in (int, float) or not isfinite(epoch) or epoch <= 0:
        return None
    return float(epoch)


def _notice_prefix(epoch: float) -> str:
    return _NOTICE_PREFIX + _deterministic_id("account-notices", str(float(epoch)))[:24] + "-"


def _receipt_id(epoch: float, task_id: str) -> str:
    return _notice_prefix(epoch) + _deterministic_id("web-reminder-receipt", task_id)[:32]


def visible_notification_scope(owner: str, epoch: float | None):
    """Legacy receipt rows plus only this lifetime's native reminders."""
    legacy = ~NotificationLog.id.startswith(_NOTICE_PREFIX)
    return or_(legacy, NotificationLog.id.startswith(_notice_prefix(epoch))) if epoch is not None else legacy


def legacy_task_scope():
    return or_(ScheduledTask.action.is_(None), ScheduledTask.action != REMINDER_KIND)


def _payload(epoch: float, message: str) -> str:
    return json.dumps({"account_created": epoch, "message": message}, separators=(",", ":"), sort_keys=True)


def _from_record(task: ScheduledTask) -> dict:
    data = json.loads(task.prompt or "")
    epoch, message = data["account_created"], data["message"]
    revision = data.get("schedule_revision", 0)
    original = data.get("original_scheduled_at") or _iso_utc(task.scheduled_date)
    # Older edits were moves; revisions before the lifecycle feature need
    # no migration and still replay exactly as those original moves.
    operation = data.get("schedule_operation", "move")
    if (
        type(epoch) not in (int, float) or not isinstance(message, str) or not 1 <= len(message) <= 500
        or type(revision) is not int or not 0 <= revision < (1 << 53) or not isinstance(original, str)
        or operation not in ("move", "pause", "resume")
    ):
        raise ValueError("Invalid reminder record")
    return {**data, "schedule_revision": revision, "original_scheduled_at": original,
            "schedule_operation": operation}


def _report(task: ScheduledTask, data: dict | None = None) -> dict:
    data = _from_record(task) if data is None else data
    return {
        "id": task.id, "name": task.name, "scheduled_at": _iso_utc(task.scheduled_date),
        "status": task.status, "destination": "web", "delivery": "in_app_only",
        "revision": data["schedule_revision"],
    }


class GatewayReminders:
    def __init__(self, sessions, active_account_epoch):
        self._sessions = sessions
        self._active_account_epoch = active_account_epoch

    def create(self, *, owner, epoch, key, name, message, scheduled_at, now) -> tuple[dict, bool]:
        epoch = float(epoch)
        prefix = _notice_prefix(epoch)
        fingerprint = "-" + _deterministic_id("mnerys-web-reminder-key-v1", key)[:32]
        identifier = prefix + _deterministic_id("mnerys-web-reminder-name-v1", owner)[:12] + fingerprint
        payload = _payload(epoch, message)
        try:
            with self._sessions.begin() as db:
                record = db.query(ScheduledTask).filter(
                    ScheduledTask.owner == owner, ScheduledTask.action == REMINDER_KIND,
                    ScheduledTask.id.startswith(prefix), ScheduledTask.id.endswith(fingerprint),
                ).first()
                if record is not None:
                    return self._replay(record, owner, epoch, name, message, scheduled_at), True
                if not now < scheduled_at <= now + _MAX_SCHEDULED_AHEAD:
                    raise ValueError("Choose a future instant within 366 days")
                record = ScheduledTask(
                    id=identifier, owner=owner, name=name, prompt=payload, task_type="action", action=REMINDER_KIND,
                    trigger_type="schedule", schedule="once", scheduled_date=scheduled_at,
                    # This native dispatcher owns the exact instant. Keep the
                    # legacy scheduler's due column unset, including on rollback.
                    next_run=None, status="active", output_target="notification",
                    notifications_enabled=False, email_results=False, run_count=0,
                )
                db.add(record)
                db.flush()
                return _report(record), False
        except IntegrityError:
            # A concurrently committed writer of the same key wins. A
            # different constraint failure has no matching row and propagates.
            with self._sessions() as db:
                record = db.get(ScheduledTask, identifier)
                if record is None:
                    raise
                return self._replay(record, owner, epoch, name, message, scheduled_at), True

    @staticmethod
    def _replay(record, owner, epoch, name, message, scheduled_at):
        if record.owner != owner or record.action != REMINDER_KIND or record.name != name:
            raise ReminderConflict("This reminder key was already used for a different request")
        data = _from_record(record)
        if (
            data["account_created"] != epoch or data["message"] != message
            or data["original_scheduled_at"] != _iso_utc(scheduled_at)
        ):
            raise ReminderConflict("This reminder key was already used for a different request")
        return _report(record, data)

    def list_for_owner(self, *, owner, epoch, limit, include_paused=False) -> dict:
        with self._sessions() as db:
            query = db.query(ScheduledTask).filter(
                ScheduledTask.owner == owner, ScheduledTask.action == REMINDER_KIND,
                ScheduledTask.id.startswith(_notice_prefix(epoch)),
            )
            if not include_paused:
                query = query.filter(ScheduledTask.status != "paused")
            rows = query.order_by(ScheduledTask.scheduled_date.desc(), ScheduledTask.id).limit(limit + 1).all()
            visible = rows[:limit]
            expected = {_receipt_id(epoch, row.id): row.id for row in visible if row.status == "completed"}
            recorded = {}
            if expected:
                receipts = db.query(NotificationLog.id, NotificationLog.task_id, NotificationLog.timestamp).filter(
                    NotificationLog.owner == owner, NotificationLog.status == "success",
                    NotificationLog.id.in_(tuple(expected)),
                )
                recorded = {
                    task_id: _iso_utc(timestamp) for identifier, task_id, timestamp in receipts
                    if task_id == expected[identifier] and timestamp is not None
                }
            summaries = []
            for row in visible:
                summary = _report(row)
                if row.id in recorded:
                    summary["receipt_recorded_at"] = recorded[row.id]
                summaries.append(summary)
            return {"reminders": summaries, "has_more": len(rows) > limit}

    def pause(self, identifier, *, owner, epoch, expected_revision) -> dict | None:
        """Hold a pending in-app notice until it is explicitly rearmed."""
        return self._change_schedule(identifier, owner=owner, epoch=epoch,
                                     expected_revision=expected_revision, operation="pause")

    def reschedule(self, identifier, *, owner, epoch, expected_revision, scheduled_at, now, resume=False) -> dict | None:
        """Move a pending notice or explicitly rearm a paused one."""
        return self._change_schedule(
            identifier, owner=owner, epoch=epoch, expected_revision=expected_revision,
            operation="resume" if resume else "move", scheduled_at=scheduled_at, now=now,
        )

    def _change_schedule(self, identifier, *, owner, epoch, expected_revision, operation, scheduled_at=None, now=None):
        if not identifier.startswith(_notice_prefix(epoch)):
            return None
        expected_status = "paused" if operation == "resume" else "active"
        next_status = "paused" if operation == "pause" else "active"

        def same_write(task, data):
            if data["schedule_revision"] != expected_revision + 1 or data["schedule_operation"] != operation:
                return False
            return task.status == "paused" if operation == "pause" else task.scheduled_date == scheduled_at

        with self._sessions.begin() as db:
            task = db.get(ScheduledTask, identifier)
            if task is None or task.owner != owner or task.action != REMINDER_KIND:
                return None
            data = _from_record(task)
            if data["account_created"] != epoch:
                return None
            if same_write(task, data):
                return _report(task, data)
            if task.status != expected_status or data["schedule_revision"] != expected_revision:
                raise ReminderConflict("The reminder or its schedule changed. Reload before trying again")
            if operation != "pause":
                if not now < scheduled_at <= now + _MAX_SCHEDULED_AHEAD:
                    raise ValueError("Choose a future instant within 366 days")
                if operation == "move" and task.scheduled_date == scheduled_at:
                    return _report(task, data)
            if expected_revision >= (1 << 53) - 1:
                raise ReminderConflict("This reminder can no longer change schedule")
            payload = json.dumps(
                {**data, "schedule_revision": expected_revision + 1, "schedule_operation": operation},
                separators=(",", ":"), sort_keys=True,
            )
            changed = db.execute(update(ScheduledTask).where(
                ScheduledTask.id == identifier, ScheduledTask.owner == owner,
                ScheduledTask.action == REMINDER_KIND, ScheduledTask.status == expected_status,
                ScheduledTask.scheduled_date == task.scheduled_date, ScheduledTask.prompt == task.prompt,
            ).values(scheduled_date=scheduled_at if operation != "pause" else task.scheduled_date,
                     status=next_status, prompt=payload, next_run=None)
             .execution_options(synchronize_session=False))
            db.expire(task)
            current = db.get(ScheduledTask, identifier)
            if current is None or current.owner != owner or current.action != REMINDER_KIND:
                return None
            current_data = _from_record(current)
            if current_data["account_created"] != epoch:
                return None
            if changed.rowcount != 1 and not same_write(current, current_data):
                raise ReminderConflict("The reminder changed or is no longer pending")
            return _report(current, current_data)

    def cancel(self, identifier, *, owner, epoch, expected_revision=None) -> dict | None:
        if not identifier.startswith(_notice_prefix(epoch)):
            return None
        with self._sessions.begin() as db:
            task = db.get(ScheduledTask, identifier)
            if task is None or task.owner != owner or task.action != REMINDER_KIND:
                return None
            data = _from_record(task)
            if data["account_created"] != epoch:
                return None
            if expected_revision is not None and data["schedule_revision"] != expected_revision:
                raise ReminderConflict("The reminder changed or is no longer pending")
            if task.status == "cancelled":
                return _report(task, data)
            changed = db.execute(update(ScheduledTask).where(
                ScheduledTask.id == identifier, ScheduledTask.owner == owner,
                ScheduledTask.action == REMINDER_KIND, ScheduledTask.status.in_(("active", "paused")),
                ScheduledTask.prompt == task.prompt,
            ).values(status="cancelled", next_run=None).execution_options(synchronize_session=False))
            db.expire(task)
            current = db.get(ScheduledTask, identifier)
            if current is None or current.owner != owner or current.action != REMINDER_KIND:
                return None
            current_data = _from_record(current)
            if current_data["account_created"] != epoch:
                return None
            if changed.rowcount != 1 and (
                current.status != "cancelled"
                or (expected_revision is not None and current_data["schedule_revision"] != expected_revision)
            ):
                raise ReminderConflict("The reminder changed or is no longer pending")
            return _report(current, current_data)

    def owns(self, identifier: str) -> bool:
        with self._sessions() as db:
            return db.query(ScheduledTask.id).filter(
                ScheduledTask.id == identifier, ScheduledTask.action == REMINDER_KIND,
            ).first() is not None

    def notice_is_current(self, owner: str, epoch: float) -> bool:
        return self._active_account_epoch(owner) == epoch


    def next_due(self) -> datetime | None:
        with self._sessions() as db:
            row = db.query(ScheduledTask.scheduled_date).filter(
                ScheduledTask.action == REMINDER_KIND, ScheduledTask.status == "active",
                ScheduledTask.scheduled_date.isnot(None),
            ).order_by(ScheduledTask.scheduled_date).first()
            return row[0] if row is not None else None

    def dispatch(self, now: datetime) -> list[ReminderNotice]:
        with self._sessions() as db:
            identifiers = [row[0] for row in db.query(ScheduledTask.id).filter(
                ScheduledTask.action == REMINDER_KIND, ScheduledTask.status == "active",
                ScheduledTask.scheduled_date <= now,
            ).order_by(ScheduledTask.scheduled_date, ScheduledTask.id).limit(_BATCH).all()]
        notices = []
        for identifier in identifiers:
            try:
                notice = self._dispatch_one(identifier, now)
            except SQLAlchemyError as exc:
                if not notices:
                    raise
                # Earlier transactions cannot be replayed: return their
                # committed receipts without confirming the failed write.
                logger.warning("Private Web reminder batch stopped after %d committed notices (%s)",
                               len(notices), type(exc).__name__)
                break
            if notice is not None:
                notices.append(notice)
        return notices

    def _dispatch_one(self, identifier: str, now: datetime) -> ReminderNotice | None:
        with self._sessions.begin() as db:
            task = db.get(ScheduledTask, identifier)
            if (task is None or task.action != REMINDER_KIND or task.status != "active"
                    or task.scheduled_date is None or task.scheduled_date > now):
                return None
            status = "success"
            try:
                data = _from_record(task)
                epoch, message = data["account_created"], data["message"]
            except (ValueError, TypeError, KeyError):
                status = "denied"
            else:
                if (not task.owner or task.owner.lower().startswith("sft_")
                        or not self.notice_is_current(task.owner, epoch)):
                    status = "denied"
                elif now - task.scheduled_date > _MISSED_RUN_GRACE:
                    status = "expired"

            result = db.execute(update(ScheduledTask).where(
                ScheduledTask.id == identifier, ScheduledTask.owner == task.owner,
                ScheduledTask.action == REMINDER_KIND, ScheduledTask.status == "active",
                ScheduledTask.scheduled_date == task.scheduled_date, ScheduledTask.prompt == task.prompt,
            ).values(
                status="completed" if status == "success" else status,
                next_run=None, last_run=now, run_count=1,
            ).execution_options(synchronize_session=False))
            if result.rowcount != 1:
                return None
            db.add(TaskRun(
                id=_deterministic_id("web-reminder-run", identifier), task_id=identifier,
                started_at=now, finished_at=now, status=status,
            ))
            if status != "success":
                return None
            receipt = _receipt_id(epoch, identifier)
            db.add(NotificationLog(
                id=receipt, owner=task.owner, task_name=task.name, task_id=identifier,
                status="success", body=message, timestamp=now,
            ))
            notice = ReminderNotice(receipt, task.owner, epoch, identifier, task.name, message, _iso_utc(now))
        # Only return a live notice after the transaction committed.
        return notice
