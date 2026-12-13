"""Account selection without credentials, network calls or process-wide state."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Iterable


class Mode(StrEnum):
    FOLLOW_HOST = "follow-host"
    INDEPENDENT = "independent"
    MANUAL = "manual"


class Blocked(Exception):
    """A new request cannot be dispatched safely."""


@dataclass(frozen=True)
class Profile:
    owner: str
    slot: str
    signed_in: bool
    web_limit_reached: bool = False


@dataclass(frozen=True)
class Router:
    mode: Mode = Mode.FOLLOW_HOST
    pinned_owner: str = ""

    def select(self, profiles: Iterable[Profile], *, host: str = "", manual: str = "") -> Profile:
        """Resolve a fresh snapshot for each new task. Never select by slot or quota."""
        if self.mode == Mode.FOLLOW_HOST:
            wanted = host
        elif self.mode == Mode.INDEPENDENT:
            wanted = self.pinned_owner
        elif self.mode == Mode.MANUAL:
            wanted = manual
        else:
            raise Blocked("Unknown routing mode.")
        if not isinstance(wanted, str) or not wanted.strip():
            raise Blocked(f"No account specified for {self.mode}.")
        matches = [p for p in profiles if p.owner == wanted]
        if len(matches) != 1:
            raise Blocked("A unique matching AGX profile is required.")
        profile = matches[0]
        if not profile.signed_in:
            raise Blocked("Matching AGX profile is signed out.")
        if not profile.slot.isascii() or not profile.slot.isdecimal():
            raise Blocked("Invalid Gemini Web account slot.")
        if profile.web_limit_reached:
            raise Blocked("Gemini Web limit reached for this profile.")
        return profile
