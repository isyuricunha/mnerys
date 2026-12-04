"""Versioned owner checklist; it records review choices, never authority."""

from dataclasses import dataclass
from typing import Literal

OnboardingStep = Literal["identity", "language", "provider", "memory", "tools", "telegram"]
OnboardingAction = Literal["resume", "review", "skip", "restart", "finish"]
Status = Literal["not_started", "in_progress", "skipped", "completed"]
STEPS = ("identity", "language", "provider", "memory", "tools", "telegram")
_STATUSES = ("not_started", "in_progress", "skipped", "completed")


class OnboardingConflict(ValueError):
    """An action cannot be applied to this checklist revision."""


@dataclass(frozen=True)
class OnboardingProgress:
    status: Status = "not_started"
    reviewed: tuple[OnboardingStep, ...] = ()
    revision: int = 0

    @classmethod
    def from_storage(cls, value) -> "OnboardingProgress":
        if value is None:
            return cls()
        if not isinstance(value, dict):
            raise ValueError("Invalid onboarding record")
        revision, status, reviewed = (value.get(key) for key in ("revision", "status", "reviewed"))
        if (
            type(revision) is not int or revision < 1 or status not in _STATUSES[1:]
            or not isinstance(reviewed, list) or len(reviewed) > len(STEPS)
            or any(step not in STEPS for step in reviewed) or len(set(reviewed)) != len(reviewed)
            or (status == "completed" and len(reviewed) != len(STEPS))
        ):
            raise ValueError("Invalid onboarding record")
        return cls(status, tuple(step for step in STEPS if step in reviewed), revision)

    def to_storage(self) -> dict:
        return {"status": self.status, "reviewed": list(self.reviewed), "revision": self.revision}

    def transition(self, *, action: OnboardingAction, step: OnboardingStep | None, revision: int):
        if revision != self.revision:
            raise OnboardingConflict("Onboarding changed; reload before trying again")
        status, reviewed = self.status, self.reviewed
        if action == "restart":
            status, reviewed = "in_progress", ()
        elif action == "resume":
            if status != "completed":
                status = "in_progress"
        elif action == "skip":
            if status != "completed":
                status = "skipped"
        elif action == "review":
            if status != "in_progress" or step not in STEPS:
                raise OnboardingConflict("Resume the checklist before reviewing a step")
            reviewed = tuple(item for item in STEPS if item == step or item in reviewed)
        elif action == "finish":
            if status != "in_progress" or reviewed != STEPS:
                raise OnboardingConflict("Review every checklist step before finishing")
            status = "completed"
        else:
            raise ValueError("Unsupported onboarding action")
        if (status, reviewed) == (self.status, self.reviewed):
            return self
        return type(self)(status, reviewed, self.revision + 1)
