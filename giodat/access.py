"""Who may do what with a file: the one access policy every service checks through.

Invariant 8: a user who can't see a file gets 404 (its existence isn't revealed); a user who can see it
but lacks the right gets 403. Seeing = same tenant, and owner or shared with them.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .domain import FileRecord, Forbidden, NotFound, Role, User

if TYPE_CHECKING:  # for annotations only
    from .ports import Repo


def file_access(repo: Repo, user: User, file_id: str) -> tuple[Role, FileRecord]:
    """(the user's role, the file's latest version), or NotFound if they can't see it."""
    rec = repo.get(file_id)
    if rec is None or rec.deleted or rec.tenant_id != user.tenant_id:
        raise NotFound("file not found")
    if rec.owner_id == user.user_id:
        return Role.OWNER, rec
    role = repo.share_role(file_id, user.user_id)
    if role is None:
        raise NotFound("file not found")
    return Role(role), rec


def require_file(repo: Repo, user: User, file_id: str, *, write: bool = False, owner: bool = False,
                 owner_only: str = "only the owner can do this") -> tuple[Role, FileRecord]:
    """`file_access`, then 403 unless the role allows it: `owner` (owner only) or `write` (owner or editor)."""
    role, rec = file_access(repo, user, file_id)
    if owner and role != Role.OWNER:
        raise Forbidden(owner_only)
    if write and not role.can_write:
        raise Forbidden("you have view-only access to this file")
    return role, rec
