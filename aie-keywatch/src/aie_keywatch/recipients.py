"""Who should be told about a key: the owner of its project."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .aie import AieError, Owner


class OwnerDirectory(Protocol):
    def project_owner(self, project: str) -> Owner | None: ...
    def email_of(self, username: str) -> str | None: ...


@dataclass(frozen=True)
class Route:
    to: str | None  # where the mail goes; None = nobody could be found
    owner: str | None  # project owner's username, if known
    note: str  # why this address was chosen (shown in the mail when it is a fallback)


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


class Resolver:
    def __init__(self, directory: OwnerDirectory, fallback: str = "", redirect: str = "") -> None:
        self._dir, self._fallback, self._redirect = directory, fallback, redirect
        self._cache: dict[str, Route] = {}

    def route(self, project: str) -> Route:
        if project not in self._cache:
            self._cache[project] = self._resolve(project)
        return self._cache[project]

    def _resolve(self, project: str) -> Route:
        owner_name: str | None = None
        to: str | None = None
        note = ""
        try:
            owner = self._dir.project_owner(project)
            if owner is None:
                note = f"project {project} has no owner"
            elif owner.kind != "User":
                owner_name = owner.name
                note = (
                    f"project {project} is owned by {owner.kind.lower()} {owner.name}, not a user"
                )
            else:
                owner_name = owner.name
                to = self._dir.email_of(owner.name)
                if to is None:
                    note = f"owner {owner.name} has no email address"
        except AieError as e:
            note = f"owner lookup failed ({e})"
        if to is not None:
            note = ""  # the owner is being told directly
        elif self._fallback:
            to = self._fallback  # `note` keeps the reason, and goes into the mail
        if self._redirect:
            note = f"TEST MODE: redirected from {mask_email(to) if to else 'nobody'}"
            to = self._redirect
        return Route(to=to, owner=owner_name, note=note)
