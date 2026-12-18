"""Single canonical server-side data scope enforcement for admin queries (R-08).

All admin list, detail, dashboard, and export queries MUST route scope filtering
through this module so request parameters can only narrow an account's bound scope
and never widen it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeVar

from sqlalchemy import ColumnElement, Select, and_, false, true

from app.models import AdminUser, Coach

SelectT = TypeVar("SelectT", bound=Select[Any])


@dataclass(frozen=True)
class EffectiveScope:
    """Resolved server-side scope after intersecting account bindings with request filters."""

    branch: str | None
    team: str | None
    empty: bool = False


def _clean_filter(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def resolve_scope(
    admin: AdminUser,
    *,
    req_branch: str | None = None,
    req_team: str | None = None,
) -> EffectiveScope:
    """Intersect an admin account's bound scope with optional request filter parameters (R-08).

    - admin: unrestricted; adopts requested branch/team filters directly.
    - branch_head: bound to scope_branch; conflicting req_branch yields empty=True.
      May narrow further with req_team.
    - team_lead: bound to scope_branch and scope_team; conflicting req_branch or
      req_team yields empty=True.
    - Any unknown role or malformed binding fails closed (empty=True).
    """
    clean_branch = _clean_filter(req_branch)
    clean_team = _clean_filter(req_team)

    if admin.role == "admin":
        return EffectiveScope(branch=clean_branch, team=clean_team, empty=False)

    if admin.role == "branch_head":
        bound_branch = _clean_filter(admin.scope_branch)
        if bound_branch is None:
            return EffectiveScope(branch=None, team=None, empty=True)
        if clean_branch is not None and clean_branch != bound_branch:
            return EffectiveScope(branch=bound_branch, team=clean_team, empty=True)
        return EffectiveScope(branch=bound_branch, team=clean_team, empty=False)

    if admin.role == "team_lead":
        bound_branch = _clean_filter(admin.scope_branch)
        bound_team = _clean_filter(admin.scope_team)
        if bound_branch is None or bound_team is None:
            return EffectiveScope(branch=None, team=None, empty=True)
        if clean_branch is not None and clean_branch != bound_branch:
            return EffectiveScope(branch=bound_branch, team=bound_team, empty=True)
        if clean_team is not None and clean_team != bound_team:
            return EffectiveScope(branch=bound_branch, team=bound_team, empty=True)
        return EffectiveScope(branch=bound_branch, team=bound_team, empty=False)

    return EffectiveScope(branch=None, team=None, empty=True)


def coach_scope_clause(
    admin: AdminUser,
    *,
    req_branch: str | None = None,
    req_team: str | None = None,
    branch_col: Any = Coach.branch,
    team_col: Any = Coach.team,
) -> ColumnElement[bool]:
    """Build a SQLAlchemy boolean WHERE clause enforcing R-08 scope."""
    scope = resolve_scope(admin, req_branch=req_branch, req_team=req_team)
    if scope.empty:
        return false()

    conditions: list[ColumnElement[bool]] = []
    if scope.branch is not None:
        conditions.append(branch_col == scope.branch)
    if scope.team is not None:
        conditions.append(team_col == scope.team)

    if not conditions:
        return true()
    if len(conditions) == 1:
        return conditions[0]
    return and_(*conditions)


def apply_coach_scope(
    stmt: SelectT,
    admin: AdminUser,
    *,
    req_branch: str | None = None,
    req_team: str | None = None,
    branch_col: Any = Coach.branch,
    team_col: Any = Coach.team,
) -> SelectT:
    """Apply canonical R-08 scope filtering to any SQLAlchemy Select touching Coach rows."""
    scope = resolve_scope(admin, req_branch=req_branch, req_team=req_team)
    if scope.empty:
        return stmt.where(false())

    conditions: list[ColumnElement[bool]] = []
    if scope.branch is not None:
        conditions.append(branch_col == scope.branch)
    if scope.team is not None:
        conditions.append(team_col == scope.team)

    if not conditions:
        return stmt
    return stmt.where(*conditions)


def is_in_scope(
    admin: AdminUser,
    *,
    branch: str | None,
    team: str | None,
) -> bool:
    """Check whether a single record with (branch, team) lies inside admin's bound scope."""
    if admin.role == "admin":
        return True
    if admin.role == "branch_head":
        bound_branch = _clean_filter(admin.scope_branch)
        return bound_branch is not None and branch == bound_branch
    if admin.role == "team_lead":
        bound_branch = _clean_filter(admin.scope_branch)
        bound_team = _clean_filter(admin.scope_team)
        return (
            bound_branch is not None
            and bound_team is not None
            and branch == bound_branch
            and team == bound_team
        )
    return False


def coach_in_scope(admin: AdminUser, coach: Coach) -> bool:
    """Check whether a Coach object lies within the admin account's bound scope."""
    return is_in_scope(admin, branch=coach.branch, team=coach.team)


def format_scope_label(
    admin: AdminUser,
    *,
    req_branch: str | None = None,
    req_team: str | None = None,
) -> str:
    """Format a human-readable Chinese scope description for exports and audit details."""
    scope = resolve_scope(admin, req_branch=req_branch, req_team=req_team)
    if scope.empty:
        return "空范围"
    if scope.branch is None and scope.team is None:
        return "全校"
    if scope.branch is not None and scope.team is not None:
        return f"{scope.branch} / {scope.team}"
    if scope.branch is not None:
        return scope.branch
    return f"全部 / {scope.team}"
